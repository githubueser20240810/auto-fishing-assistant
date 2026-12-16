# -*- coding: utf-8 -*-
"""阶段 C 的 Win32 输入与安全检查（只发送“当前鼠标位置”的左键，不移动鼠标）。

本模块是生产代码里唯一允许调用 SendInput 的地方。它不会：
- 调用 SetCursorPos / mouse_event / keybd_event / pyautogui；
- 使用 MOUSEEVENTF_MOVE 或 MOUSEEVENTF_ABSOLUTE；
- 自动寻找按钮坐标。

点击前必须同时满足：
1. 目标 HWND 仍有效且 PID 与开始捕获时一致；
2. 目标未最小化；
3. 目标窗口当前在前台（前台窗口的顶层根 == 目标 HWND）；
4. 当前鼠标位置位于目标窗口矩形内；
5. 鼠标位置最上层的窗口（WindowFromPoint 的顶层根）就是目标窗口。
第 5 条防止鼠标位置被其它置顶窗口/通知/辅助工具挡住时，点击实际落到别的窗口。
这样既保证点击落在游戏而不是辅助工具/桌面，也满足“点击当时鼠标位置、不移动鼠标”。
"""
from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes
from dataclasses import asdict, dataclass

import win_capture as wc

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_INTEGRITY_LEVEL = 25
INTEGRITY_LABELS = {
    0x0000: "Untrusted",
    0x1000: "Low",
    0x2000: "Medium",
    0x2100: "MediumPlus",
    0x3000: "High",
    0x4000: "System",
    0x5000: "Protected",
}

GA_ROOT = 2
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
INPUT_MOUSE = 0

user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
]
advapi32.GetTokenInformation.restype = wintypes.BOOL
advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
    _fields_ = [("Label", _SID_AND_ATTRIBUTES)]


def _integrity_label(rid: int) -> str:
    return INTEGRITY_LABELS.get(rid, f"0x{rid:04X}")


def _integrity_from_handle(process_handle, pid: int | None = None) -> IntegrityInfo:
    token = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(process_handle, TOKEN_QUERY, ctypes.byref(token)):
            code = ctypes.get_last_error()
            return IntegrityInfo(None, "未知", f"OpenProcessToken失败：Win32错误 {code}", pid)
        size = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(size))
        if size.value == 0:
            code = ctypes.get_last_error()
            return IntegrityInfo(None, "未知", f"GetTokenInformation大小失败：Win32错误 {code}", pid)
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, TOKEN_INTEGRITY_LEVEL, buf, size.value, ctypes.byref(size)):
            code = ctypes.get_last_error()
            return IntegrityInfo(None, "未知", f"GetTokenInformation失败：Win32错误 {code}", pid)
        tml = ctypes.cast(buf, ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
        count_ptr = advapi32.GetSidSubAuthorityCount(tml.Label.Sid)
        if not count_ptr:
            return IntegrityInfo(None, "未知", "GetSidSubAuthorityCount失败", pid)
        count = int(count_ptr.contents.value)
        if count <= 0:
            return IntegrityInfo(None, "未知", "完整性SID没有子权限", pid)
        rid_ptr = advapi32.GetSidSubAuthority(tml.Label.Sid, count - 1)
        if not rid_ptr:
            return IntegrityInfo(None, "未知", "GetSidSubAuthority失败", pid)
        rid = int(rid_ptr.contents.value)
        return IntegrityInfo(rid, _integrity_label(rid), "", pid)
    except Exception as exc:  # noqa: BLE001
        return IntegrityInfo(None, "未知", f"读取完整性级别异常：{type(exc).__name__}: {exc}", pid)
    finally:
        if token:
            kernel32.CloseHandle(token)


def get_current_integrity() -> IntegrityInfo:
    """读取本进程完整性级别（Low/Medium/High...）；失败时 rid=None。"""
    try:
        h = kernel32.GetCurrentProcess()
        return _integrity_from_handle(h, os.getpid())
    except Exception as exc:  # noqa: BLE001
        return IntegrityInfo(None, "未知", f"读取本进程权限异常：{type(exc).__name__}: {exc}", os.getpid())


def get_process_integrity(pid: int) -> IntegrityInfo:
    """读取目标进程完整性级别；目标更高/受保护时可能因访问被拒而返回 rid=None。"""
    try:
        pid = int(pid)
    except Exception:
        return IntegrityInfo(None, "未知", f"无效 PID：{pid!r}", None)
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        code = ctypes.get_last_error()
        return IntegrityInfo(None, "未知", f"OpenProcess失败：Win32错误 {code}", pid)
    try:
        return _integrity_from_handle(h, pid)
    finally:
        kernel32.CloseHandle(h)


def evaluate_uipi(own: IntegrityInfo, target: IntegrityInfo) -> tuple[bool, str]:
    """判断目标权限是否高于本程序，从而可能被 UIPI 静默拦截。

    微软文档：SendInput 被 UIPI 阻止时，GetLastError 与返回值都不报告失败；
    因此必须提前比较完整性级别，而不是相信 SendInput 返回成功。
    """
    own_label = own.label if own.known else f"未知（{own.error}）"
    target_label = target.label if target.known else f"未知（{target.error}）"
    prefix = f"本程序权限={own_label}，游戏权限={target_label}"
    if not own.known:
        return False, prefix + "；无法确认本程序权限，无法做 UIPI 预判"
    if not target.known:
        # 目标权限读不到：最常见是目标更高/受保护（Low/Medium 读 High 可能被拒）。
        # 本程序已提升到 High 以上时，继续尝试；否则按风险处理。
        if own.rid is not None and own.rid >= 0x3000:
            return False, prefix + "；无法读取游戏权限，但本程序已是管理员/高权限，继续尝试"
        return True, (
            prefix + "；无法读取游戏权限（可能游戏权限更高或受保护）。"
            "Windows UIPI 可能静默丢弃 SendInput；请以管理员身份运行本程序"
        )
    if own.rid is not None and target.rid is not None and target.rid > own.rid:
        return True, (
            prefix + "；游戏权限高于本程序，Windows UIPI 会静默丢弃 SendInput"
            "（函数仍可能返回成功）。请以管理员身份运行本程序"
        )
    return False, prefix + "；权限不低于游戏，UIPI 不会拦截"


@dataclass
class IntegrityInfo:
    rid: int | None
    label: str
    error: str = ""
    pid: int | None = None

    @property
    def known(self) -> bool:
        return self.rid is not None


@dataclass
class PreflightResult:
    ok: bool
    reason: str
    target_alive: bool
    target_minimized: bool
    foreground_ok: bool
    cursor_in_target: bool
    cursor: tuple[int, int] | None
    foreground_hwnd: int | None
    target_rect: tuple[int, int, int, int] | None
    cursor_window_hwnd: int | None = None
    cursor_over_target: bool = False
    uipi_risk: bool = False
    self_integrity: str | None = None
    target_integrity: str | None = None
    integrity_note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ClickResult:
    success: bool
    error: str
    cursor_before: tuple[int, int] | None
    cursor_after: tuple[int, int] | None
    duration_ms: float
    down_sent: bool
    up_sent: bool
    cursor_moved: bool

    def to_dict(self) -> dict:
        return asdict(self)


def get_cursor_pos() -> tuple[int, int] | None:
    pt = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        return None
    return int(pt.x), int(pt.y)


def get_foreground_root() -> int | None:
    fg = user32.GetForegroundWindow()
    if not fg:
        return None
    root = user32.GetAncestor(fg, GA_ROOT)
    return int(root or fg)


def get_window_at_cursor_root() -> int | None:
    """鼠标位置最上层可见窗口的顶层根；用于确认点击不会落到别的窗口。"""
    cursor = get_cursor_pos()
    if cursor is None:
        return None
    pt = wintypes.POINT(cursor[0], cursor[1])
    hwnd = user32.WindowFromPoint(pt)
    if not hwnd:
        return None
    root = user32.GetAncestor(hwnd, GA_ROOT)
    return int(root or hwnd)


def cursor_in_rect(cursor: tuple[int, int] | None, rect: tuple[int, int, int, int] | None) -> bool:
    if cursor is None or rect is None:
        return False
    x, y = cursor
    left, top, right, bottom = rect
    return left <= x < right and top <= y < bottom


def preflight_click(target) -> PreflightResult:
    """只读检查是否适合点击；不做任何输入。"""
    if target is None:
        return PreflightResult(False, "没有捕获目标", False, True, False, False, None, None, None)
    try:
        target_hwnd = int(target.hwnd)
        target_pid = int(target.pid)
    except Exception as exc:  # noqa: BLE001
        return PreflightResult(
            False, f"目标窗口信息无效：{type(exc).__name__}: {exc}", False, True, False, False, None, None, None,
        )
    try:
        alive_ok, alive_msg = wc.check_target_alive(target_hwnd, target_pid)
    except Exception as exc:  # noqa: BLE001
        alive_ok, alive_msg = False, f"目标存活检查异常：{type(exc).__name__}: {exc}"
    try:
        minimized = wc.is_minimized(target_hwnd)
    except Exception:
        minimized = True
    foreground_hwnd = get_foreground_root()
    foreground_ok = foreground_hwnd == target_hwnd
    cursor = get_cursor_pos()
    try:
        rect = wc.get_window_rect(target_hwnd)
    except Exception:
        rect = None
    cursor_in = cursor_in_rect(cursor, rect)
    cursor_window_hwnd = get_window_at_cursor_root()
    cursor_over_target = cursor_window_hwnd == target_hwnd

    own_integrity = get_current_integrity()
    target_integrity = get_process_integrity(target_pid)
    uipi_risk, integrity_note = evaluate_uipi(own_integrity, target_integrity)

    reasons: list[str] = []
    if not alive_ok:
        reasons.append(alive_msg or "目标窗口无效")
    if minimized:
        reasons.append("目标窗口已最小化")
    if not foreground_ok:
        reasons.append("游戏不在前台")
    if not cursor_in:
        reasons.append("鼠标不在游戏窗口内")
    elif not cursor_over_target:
        reasons.append("鼠标位置最上层窗口不是游戏（可能被其他窗口遮挡）")
    if uipi_risk:
        reasons.append("权限不匹配（" + integrity_note + "）")
    return PreflightResult(
        ok=not reasons,
        reason="；".join(reasons) if reasons else "前置检查通过",
        target_alive=bool(alive_ok),
        target_minimized=bool(minimized),
        foreground_ok=bool(foreground_ok),
        cursor_in_target=bool(cursor_in),
        cursor=cursor,
        foreground_hwnd=foreground_hwnd,
        target_rect=rect,
        cursor_window_hwnd=cursor_window_hwnd,
        cursor_over_target=bool(cursor_over_target),
        uipi_risk=bool(uipi_risk),
        self_integrity=f"{own_integrity.label}" + (f"（{own_integrity.error}）" if own_integrity.error else ""),
        target_integrity=f"{target_integrity.label}" + (f"（{target_integrity.error}）" if target_integrity.error else ""),
        integrity_note=integrity_note,
    )


def _error_text(code: int) -> str:
    if not code:
        return "未知 Win32 错误"
    try:
        return f"Win32错误 {code}: {ctypes.FormatError(code)}"
    except Exception:
        return f"Win32错误 {code}"


def _send_mouse_flag(flag: int) -> tuple[bool, int]:
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.mi = MOUSEINPUT(0, 0, 0, flag, 0, 0)
    ctypes.set_last_error(0)
    sent = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
    if sent != 1:
        return False, ctypes.get_last_error()
    return True, 0


def send_left_click(hold_s: float = 0.10) -> ClickResult:
    """在当前鼠标位置发送一次左键按下+抬起；不设置任何移动标志。

    hold_s 是按下与抬起之间的保持时间。真人一次点击通常约 80–150 ms；
    默认 100 ms，可通过界面调整（20–500 ms）。

    注意：UIPI。若目标窗口权限高于本进程，Windows 会静默丢弃这些输入，
    SendInput 仍可能返回成功；因此发送前必须由 preflight_click 比较完整性级别。
    """
    before = get_cursor_pos()
    t0 = time.perf_counter()
    down_ok, down_err = _send_mouse_flag(MOUSEEVENTF_LEFTDOWN)
    if not down_ok:
        after = get_cursor_pos()
        return ClickResult(
            success=False,
            error=f"左键按下未被系统接受：{_error_text(down_err)}",
            cursor_before=before,
            cursor_after=after,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            down_sent=False,
            up_sent=False,
            cursor_moved=(before != after),
        )
    time.sleep(max(0.0, float(hold_s)))
    up_ok, up_err = _send_mouse_flag(MOUSEEVENTF_LEFTUP)
    if not up_ok:
        # 避免左键卡在按下状态：短暂等待后再尝试释放一次。
        time.sleep(0.02)
        up_ok2, up_err2 = _send_mouse_flag(MOUSEEVENTF_LEFTUP)
        if up_ok2:
            up_ok, up_err = True, 0
        else:
            up_err = up_err2 or up_err
    after = get_cursor_pos()
    return ClickResult(
        success=bool(up_ok),
        error="" if up_ok else f"左键抬起未被系统接受：{_error_text(up_err)}（已重试释放）",
        cursor_before=before,
        cursor_after=after,
        duration_ms=(time.perf_counter() - t0) * 1000.0,
        down_sent=True,
        up_sent=bool(up_ok),
        cursor_moved=(before != after),
    )


class WinClickBackend:
    """真实 Win32 后端；测试可注入 FakeBackend 替代。"""

    def __init__(self, hold_s: float = 0.10):
        self.hold_s = float(hold_s)

    def preflight(self, target) -> PreflightResult:
        return preflight_click(target)

    def click_left(self, target) -> ClickResult:
        # 发送前再检查一次，缩小“检查后切窗口/光标移出”的窗口期。
        pre = preflight_click(target)
        if not pre.ok:
            return ClickResult(
                success=False,
                error=f"点击前复核失败：{pre.reason}",
                cursor_before=pre.cursor,
                cursor_after=pre.cursor,
                duration_ms=0.0,
                down_sent=False,
                up_sent=False,
                cursor_moved=False,
            )
        return send_left_click(self.hold_s)
