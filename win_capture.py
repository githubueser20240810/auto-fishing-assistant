# -*- coding: utf-8 -*-
"""Win32 窗口诊断与按 HWND 精确绑定的 WGC 捕获会话（只读，无任何输入模拟）。

设计约束（来自交接文档与本次审计）：
- 只允许通过 window_hwnd 精确指定目标，绝不使用 window_name 子串查找。
- 帧回调里只做“立即复制 + 记录”，绝不把库拥有的帧缓冲留到回调之后。
- FPS / 帧间隔 / 首帧延迟全部来自真实回调帧，不用固定定时器伪装。
- 本模块不导入 pyautogui、不调用 SendInput / mouse_event / keybd_event。
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Optional

import cv2
import numpy as np
from windows_capture import WindowsCapture

# ---------------------------------------------------------------------------
# Win32 基础声明
# ---------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
except OSError:  # pragma: no cover
    dwmapi = None

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CHILD = 0x40000000
WS_EX_TOOLWINDOW = 0x00000080
GW_OWNER = 4
GA_ROOT = 2
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)

user32.EnumWindows.argtypes = [EnumWindowsProc, ctypes.c_void_p]
user32.EnumWindows.restype = ctypes.c_int
user32.IsWindow.argtypes = [ctypes.c_void_p]
user32.IsWindow.restype = ctypes.c_int
user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
user32.IsWindowVisible.restype = ctypes.c_int
user32.IsIconic.argtypes = [ctypes.c_void_p]
user32.IsIconic.restype = ctypes.c_int
user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_long * 4)]
user32.GetWindowRect.restype = ctypes.c_int
user32.GetClientRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_long * 4)]
user32.GetClientRect.restype = ctypes.c_int
user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
user32.GetAncestor.restype = ctypes.c_void_p
try:
    user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _HAS_GETLONGPTR = True
except AttributeError:  # pragma: no cover
    _HAS_GETLONGPTR = False
try:
    user32.GetDpiForWindow.argtypes = [ctypes.c_void_p]
    user32.GetDpiForWindow.restype = ctypes.c_uint
    _HAS_GETDPI = True
except AttributeError:  # pragma: no cover
    _HAS_GETDPI = False

kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
kernel32.OpenProcess.restype = ctypes.c_void_p
kernel32.QueryFullProcessImageNameW.argtypes = [
    ctypes.c_void_p,
    ctypes.c_ulong,
    ctypes.c_wchar_p,
    ctypes.POINTER(ctypes.c_ulong),
]
kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CloseHandle.restype = ctypes.c_int

if dwmapi is not None:
    dwmapi.DwmGetWindowAttribute.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
    ]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long


# ---------------------------------------------------------------------------
# 窗口信息
# ---------------------------------------------------------------------------
@dataclass
class WindowInfo:
    hwnd: int
    title: str
    pid: int
    process_name: str
    class_name: str
    rect: tuple[int, int, int, int]  # 物理像素（进程已声明 Per-Monitor DPI 感知）
    client_size: tuple[int, int]
    dpi: int
    style: int
    ex_style: int
    visible: bool
    minimized: bool
    cloaked: bool
    extended_rect: Optional[tuple[int, int, int, int]]
    is_own_process: bool
    is_likely_helper: bool = False

    @property
    def width(self) -> int:
        return self.rect[2] - self.rect[0]

    @property
    def height(self) -> int:
        return self.rect[3] - self.rect[1]

    @property
    def size_text(self) -> str:
        return f"{self.width}×{self.height}"

    def identity_line(self) -> str:
        return (
            f"标题={self.title!r} | HWND=0x{self.hwnd:08X} ({self.hwnd}) | PID={self.pid} | "
            f"进程={self.process_name or '未知'} | 类名={self.class_name or '未知'}"
        )

    def detail_text(self) -> str:
        flags = [
            "可见" if self.visible else "不可见",
            "最小化" if self.minimized else "未最小化",
        ]
        if self.cloaked:
            flags.append("已隐藏/Cloaked")
        if self.is_likely_helper:
            flags.append("疑似辅助工具窗口")
        ext = ""
        if self.extended_rect:
            l, t, r, b = self.extended_rect
            ext = f" | DWM 外框=({l},{t},{r},{b}) {r-l}×{b-t}"
        return (
            f"标题：{self.title}\n"
            f"HWND：0x{self.hwnd:08X}（十进制 {self.hwnd}）   PID：{self.pid}   进程：{self.process_name or '未知'}\n"
            f"类名：{self.class_name or '未知'}   DPI：{self.dpi}   IsWindow=有效   "
            f"IsWindowVisible={self.visible}   IsIconic={self.minimized}\n"
            f"状态：{' / '.join(flags)}   "
            f"窗口矩形：({self.rect[0]},{self.rect[1]}) - ({self.rect[2]},{self.rect[3]})，{self.size_text}"
            f"   客户区：{self.client_size[0]}×{self.client_size[1]}{ext}"
        )

    def combo_label(self) -> str:
        flags = []
        if self.is_likely_helper:
            flags.append("疑似辅助窗口，勿选")
        if self.minimized:
            flags.append("最小化")
        suffix = "  [" + " / ".join(flags) + "]" if flags else ""
        title = self.title if len(self.title) <= 34 else self.title[:32] + "…"
        return (
            f"0x{self.hwnd:08X}  |  {title}  |  PID {self.pid}  |  "
            f"{self.process_name or '进程未知'}  |  {self.size_text}{suffix}"
        )


# ---------------------------------------------------------------------------
# 窗口查询
# ---------------------------------------------------------------------------
def _get_text(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _get_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _get_pid(hwnd: int) -> int:
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def get_process_name(pid: int) -> str:
    """尽力查询进程可执行文件名；失败返回空字符串（不抛出）。"""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_ulong(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name
    except Exception:
        pass
    finally:
        kernel32.CloseHandle(handle)
    return ""


def _get_rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = (ctypes.c_long * 4)()
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
    return 0, 0, 0, 0


def _get_client_size(hwnd: int) -> tuple[int, int]:
    rect = (ctypes.c_long * 4)()
    if user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return int(rect[2] - rect[0]), int(rect[3] - rect[1])
    return 0, 0


def _get_long(hwnd: int, index: int) -> int:
    if _HAS_GETLONGPTR:
        return int(user32.GetWindowLongPtrW(hwnd, index)) & 0xFFFFFFFFFFFFFFFF
    return int(user32.GetWindowLongW(hwnd, index)) & 0xFFFFFFFF


def _dwm_extended_rect(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    if dwmapi is None:
        return None
    rect = (ctypes.c_long * 4)()
    try:
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
        )
    except Exception:
        return None
    if hr != 0:
        return None
    return int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])


def _is_cloaked(hwnd: int) -> bool:
    if dwmapi is None:
        return False
    value = ctypes.c_ulong(0)
    try:
        hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        return False
    return hr == 0 and value.value != 0


def _dpi(hwnd: int) -> int:
    if _HAS_GETDPI:
        try:
            return int(user32.GetDpiForWindow(hwnd))
        except Exception:
            pass
    return 96


def _is_helper_title(title: str, process_name: str, class_name: str) -> bool:
    """识别“看起来是辅助工具而不是游戏”的窗口，避免再次选中旧版递归窗口。"""
    lower_title = title.lower()
    helper_words = ("自动钓鱼", "钓鱼助手", "捕获验证", "fishing capture", "capture verifier")
    if not any(word in lower_title for word in helper_words):
        return False
    return process_name.lower() in {"python.exe", "pythonw.exe"} or class_name == "TkTopLevel"


def describe_window(hwnd: int) -> Optional[WindowInfo]:
    """读取一个 HWND 的完整诊断信息；句柄无效时返回 None。"""
    if not hwnd or not user32.IsWindow(hwnd):
        return None
    title = _get_text(hwnd).replace("\r", " ").replace("\n", " ").strip()
    pid = _get_pid(hwnd)
    process_name = get_process_name(pid) if pid else ""
    class_name = _get_class(hwnd)
    style = _get_long(hwnd, GWL_STYLE)
    ex_style = _get_long(hwnd, GWL_EXSTYLE)
    rect = _get_rect(hwnd)
    client_size = _get_client_size(hwnd)
    return WindowInfo(
        hwnd=int(hwnd),
        title=title,
        pid=pid,
        process_name=process_name,
        class_name=class_name,
        rect=rect,
        client_size=client_size,
        dpi=_dpi(hwnd),
        style=style,
        ex_style=ex_style,
        visible=bool(user32.IsWindowVisible(hwnd)),
        minimized=bool(user32.IsIconic(hwnd)),
        cloaked=_is_cloaked(hwnd),
        extended_rect=_dwm_extended_rect(hwnd),
        is_own_process=(pid == os.getpid()),
        is_likely_helper=_is_helper_title(title, process_name, class_name),
    )


def is_listable(info: WindowInfo) -> bool:
    """只保留可能作为 WGC 目标的顶层窗口；不做任何标题匹配。"""
    if not info.title or info.pid == 0:
        return False
    if info.hwnd == 0:
        return False
    if info.is_own_process:
        return False
    if info.style & WS_CHILD or info.ex_style & WS_EX_TOOLWINDOW:
        return False
    if not info.visible or info.cloaked:
        return False
    return True


def _sort_key(info: WindowInfo):
    title = info.title.strip()
    exact_game = title in {"星布谷地", "Petit Planet"}
    game_like = ("星布谷地" in title or "Petit Planet" in title) and not info.is_likely_helper
    return (
        info.is_likely_helper,          # 疑似旧辅助工具放到最后
        0 if exact_game else 1,         # 标题恰为“星布谷地”的窗口最先（含最小化时，便于识别目标）
        info.minimized,                 # 同为候选时，未最小化的优先
        0 if game_like else 1,
        title.lower(),
        info.hwnd,
    )


def list_windows(include_helpers: bool = True) -> list[WindowInfo]:
    """枚举可见、带标题、非本进程的顶层窗口；每个窗口独立保留 HWND，不按标题去重。"""
    found: list[WindowInfo] = []

    @EnumWindowsProc
    def _callback(hwnd, _lparam):
        try:
            if user32.IsWindowVisible(hwnd):
                title = _get_text(hwnd).strip()
                if title:
                    info = describe_window(int(hwnd))
                    if info is not None and is_listable(info):
                        if include_helpers or not info.is_likely_helper:
                            found.append(info)
        except Exception:
            # 单个窗口查询失败不能让整个枚举失败；诊断日志由调用方记录。
            pass
        return 1

    if not user32.EnumWindows(_callback, None):
        err = ctypes.get_last_error()
        raise OSError(f"EnumWindows 失败（Win32 错误 {err}）")
    found.sort(key=_sort_key)
    return found


def find_exact_game_windows(windows: list[WindowInfo]) -> list[WindowInfo]:
    """只用于初始选中提示：标题严格等于已知游戏名。真正的捕获只传 HWND。"""
    return [
        w
        for w in windows
        if w.title.strip() in {"星布谷地", "Petit Planet"} and not w.is_likely_helper
    ]


def check_target_alive(hwnd: int, expected_pid: int) -> tuple[bool, str]:
    """确认捕获过程中目标句柄仍指向同一个进程，防止 HWND 被复用。"""
    if not user32.IsWindow(hwnd):
        return False, "目标窗口句柄已失效（游戏可能已关闭）"
    pid = _get_pid(hwnd)
    if pid != expected_pid:
        return False, f"目标 HWND 已指向其他进程（原 PID {expected_pid}，现 PID {pid}）"
    return True, ""


def is_minimized(hwnd: int) -> bool:
    return bool(user32.IsIconic(hwnd))


def is_window_visible(hwnd: int) -> bool:
    return bool(user32.IsWindowVisible(hwnd))


def current_window_title(hwnd: int) -> str:
    return _get_text(hwnd).strip()


def get_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """公开的窗口外框查询（物理像素）；供 UI 居中与诊断使用。"""
    return _get_rect(hwnd)


def get_own_root_hwnd(widget) -> int:
    """取 Tk 控件所属顶层窗口句柄，以便在 UI 层再次排除自身。"""
    try:
        hwnd = int(widget.winfo_id())
        root = user32.GetAncestor(hwnd, GA_ROOT)
        return int(root or hwnd)
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# 捕获会话
# ---------------------------------------------------------------------------
@dataclass
class FramePacket:
    seq: int
    rgb: np.ndarray
    width: int
    height: int
    arrival_perf: float
    arrival_wall: float
    timespan_s: Optional[float]


class CaptureSession:
    """一次按 HWND 绑定的 WGC 会话。

    window_name 永远不传入；构造函数只接收 window_hwnd=self.target.hwnd。
    所有跨线程状态都由 self._lock 保护，回调里不做 Tk 操作。
    """

    def __init__(self, target: WindowInfo):
        self.target = target
        self._capture = None
        self._control = None
        self._lock = threading.Lock()
        self._latest: Optional[FramePacket] = None
        self._seq = 0
        self._timestamps: deque[float] = deque(maxlen=1200)
        self._deltas: deque[float] = deque(maxlen=120)
        self._first_frame_perf: Optional[float] = None
        self._last_frame_perf: Optional[float] = None
        self._first_frame_wall: Optional[float] = None
        self._last_frame_wall: Optional[float] = None
        self._start_perf: Optional[float] = None
        self._start_wall: Optional[float] = None
        self._stopped_perf: Optional[float] = None
        self._last_timespan_s: Optional[float] = None
        self._stop_done = False
        self.running = False
        self.closed = False
        self.error: Optional[str] = None
        self.error_traceback: Optional[str] = None
        # 供 UI 在“启动调用返回后”立即核对：实际传入库的 HWND 必须与选择项完全一致。
        self.requested_hwnd = int(target.hwnd)

    # -- 启动 ---------------------------------------------------------------
    def start(self) -> None:
        if self.running or self._capture is not None:
            raise RuntimeError("该捕获会话已经启动过，请创建新会话")
        self._start_perf = time.perf_counter()
        self._start_wall = time.time()
        try:
            # 关键：只传 window_hwnd，绝不传 window_name。
            # 边框/光标使用系统默认（None），不调用可选 session2/session3 配置，
            # 以减少真实环境首次验证的不确定性；旧版实际能出帧时也用的默认值。
            capture = WindowsCapture(
                window_hwnd=self.target.hwnd,
                cursor_capture=None,
                draw_border=None,
            )
            self._capture = capture

            @capture.event
            def on_frame_arrived(frame, capture_control):
                self._on_frame(frame, capture_control)

            @capture.event
            def on_closed():
                self._on_closed()

            control = capture.start_free_threaded()
            self._control = control
            self.running = True
        except Exception:
            self.running = False
            self._control = None
            self._capture = None
            raise

    # -- 回调（捕获线程）------------------------------------------------------
    def _on_frame(self, frame, capture_control) -> None:
        try:
            if self._stop_done:
                return
            buf = frame.frame_buffer
            if not isinstance(buf, np.ndarray) or buf.ndim != 3 or buf.shape[2] < 3:
                raise ValueError(f"帧缓冲形状异常：{getattr(buf, 'shape', None)!r}")
            height, width = int(buf.shape[0]), int(buf.shape[1])
            if height != int(frame.height) or width != int(frame.width):
                raise ValueError(
                    f"帧尺寸不一致：buffer={buf.shape[1]}×{buf.shape[0]} "
                    f"frame={frame.width}×{frame.height}"
                )
            # 库拥有这帧内存；回调返回后即失效，所以这里必须复制。
            # windows-capture 的帧格式为 BGRA8。cv2.cvtColor 会生成新的 RGB 数组，
            # 实测 2560×1600 约 4 ms；相比 NumPy 花式索引（约 18 ms）显著降低回调阻塞。
            if buf.shape[2] == 4:
                rgb = cv2.cvtColor(buf, cv2.COLOR_BGRA2RGB)
            else:
                rgb = np.ascontiguousarray(buf[:, :, [2, 1, 0]], dtype=np.uint8)
            now = time.perf_counter()
            now_wall = time.time()
            try:
                timespan_s = float(frame.timespan) / 10_000_000.0
            except Exception:
                timespan_s = None
            with self._lock:
                if self._stop_done:
                    return
                if self._last_frame_perf is not None:
                    delta = now - self._last_frame_perf
                    if 0.0 < delta < 10.0:
                        self._deltas.append(delta)
                self._timestamps.append(now)
                if self._first_frame_perf is None:
                    self._first_frame_perf = now
                    self._first_frame_wall = now_wall
                self._last_frame_perf = now
                self._last_frame_wall = now_wall
                self._last_timespan_s = timespan_s
                self._seq += 1
                self._latest = FramePacket(
                    seq=self._seq,
                    rgb=rgb,
                    width=width,
                    height=height,
                    arrival_perf=now,
                    arrival_wall=now_wall,
                    timespan_s=timespan_s,
                )
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                if self.error is None:
                    self.error = f"{type(exc).__name__}: {exc}"
                    self.error_traceback = traceback.format_exc()
            try:
                capture_control.stop()
            except Exception:
                pass

    def _on_closed(self) -> None:
        self.closed = True

    # -- 停止 ---------------------------------------------------------------
    def stop(self) -> Optional[str]:
        """停止并等待捕获线程结束；返回停止阶段异常文本（如有）。"""
        with self._lock:
            if self._stop_done:
                return None
            self._stop_done = True
            self.running = False
        control = self._control
        self._control = None
        result: Optional[str] = None
        if control is not None:
            try:
                # 库的 CaptureControl.stop() 会发退出消息并 join 捕获线程，
                # 期间释放 GIL；不要在这里持有 self._lock。
                control.stop()
            except Exception as exc:  # noqa: BLE001
                result = f"{type(exc).__name__}: {exc}"
        self._capture = None
        self._stopped_perf = time.perf_counter()
        return result

    # -- 快照 ---------------------------------------------------------------
    def latest(self) -> Optional[FramePacket]:
        with self._lock:
            return self._latest

    def snapshot(self) -> dict:
        now = time.perf_counter()
        with self._lock:
            while self._timestamps and now - self._timestamps[0] > 1.5:
                self._timestamps.popleft()
            n = len(self._timestamps)
            fps = 0.0
            if n >= 2:
                span = self._timestamps[-1] - self._timestamps[0]
                if span > 0.02:
                    fps = (n - 1) / span
            if self._last_frame_perf is None or now - self._last_frame_perf > 1.0:
                fps = 0.0
            interval_ms = None
            if self._deltas:
                interval_ms = median(self._deltas) * 1000.0
            first_latency_ms = None
            if self._first_frame_perf is not None and self._start_perf is not None:
                first_latency_ms = (self._first_frame_perf - self._start_perf) * 1000.0
            last_frame_age = None
            if self._last_frame_perf is not None:
                last_frame_age = now - self._last_frame_perf
            since_start = None
            if self._start_perf is not None:
                since_start = now - self._start_perf
            return {
                "frames": self._seq,
                "fps": fps,
                "interval_ms": interval_ms,
                "first_latency_ms": first_latency_ms,
                "last_frame_age_s": last_frame_age,
                "since_start_s": since_start,
                "width": self._latest.width if self._latest else None,
                "height": self._latest.height if self._latest else None,
                "latest_seq": self._latest.seq if self._latest else 0,
                "last_frame_wall": self._last_frame_wall,
                "first_frame_wall": self._first_frame_wall,
                "last_timespan_s": self._last_timespan_s,
                "closed": self.closed,
                "error": self.error,
                "running": self.running,
                "requested_hwnd": self.requested_hwnd,
            }

    def stop_time(self) -> Optional[float]:
        return self._stopped_perf
