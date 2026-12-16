# -*- coding: utf-8 -*-
"""V8.0 正式版：黄色鱼钩识别 + 自动收杆（自动点击默认关闭）。

已验证的机制（用户实测确认）：
- 只要看到黄色鱼钩出现，原地单击一次鼠标左键就一定收杆；不存在“点太早导致
  钓不上来”；
- 抛竿后鼠标停在原位且隐形，不需要移动到水面/黄色图标；原地点击即可。

真实验收（2026-12-15）：
- 管理员（High）启动、游戏（High）前台条件下，32 次鱼钩 / 32 次自动点击 /
  32 次收杆成功；0 跳过、0 失败、0 取消；点击后图标 145–201 ms 消失；
- 此前同一版本逻辑还完成 3 次实点全部收杆；干跑 3 次正常；
- 失败根因是 UIPI：普通权限程序的 SendInput 会被高权限游戏静默丢弃，函数却仍
  可能返回成功。V8.0 保留并默认使用管理员启动；检测到权限不匹配时拒绝自动点击。

正式版默认（已实测）：
- 连续 2 帧确认（约 20–40 ms）后立即点击（延迟 0 ms）；左键按住 100 ms；
- 不移动鼠标，只点击当前鼠标位置；
- 每次鱼钩最多点击一次；点击后等待图标稳定消失 0.45 s 再重新布防；
- 自动点击默认关闭；每次开始捕获后需用户勾选“允许自动点击”并确认；
- 游戏前台、鼠标位于游戏窗口内、鼠标下最上层窗口是游戏、本程序权限不低于
  游戏、目标存活且未最小化，发送前再次复核；
- 点击失败自动关闭自动点击；取消勾选/停止/关闭/识别异常/等待期图标消失均
  不会点击；
- 完整检测 CSV、点击事件 CSV、命中帧 JPEG、首帧 JPEG、手动 PNG；停止时输
  出识别汇总、点击汇总与收杆参考统计。

自动点击默认关闭是安全设计，请每次开始捕获后显式启用。
"""
from __future__ import annotations

import csv
import ctypes
import json
import os
import platform
import sys
import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path
from statistics import median

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageTk
import tkinter as tk
from tkinter import messagebox, ttk

from click_controller import ClickController, ClickSnapshot
from fishing_state import CONFIRM_BITE, WAIT_FOR_BITE, WAIT_FOR_CLEAR, WAIT_TIMING
from hook_detector import DEFAULT_HIT_THRESHOLD, DetectionResult, HookDetector
from recognition_runner import RecognitionEvent, RecognitionRunner, RecognitionSnapshot
import win_capture as wc
import win_input

APP_TITLE = "自动钓鱼助手 V8.0 · 自动收杆"
APP_BANNER = "自动钓鱼助手 · 黄色鱼钩自动收杆"
APP_SUBTITLE = "V8.0 正式版 · 请用主 BAT 以管理员身份启动（UAC 选“是”）· 看到黄色鱼钩原地单击一次（默认延迟 0 ms / 按住 100 ms）· 自动点击默认关闭 · UIPI 权限保护。"
GAME_TITLES = {"星布谷地", "Petit Planet"}
RECOGNITION_TARGET_INTERVAL_MS = 20.0
CONFIRM_FRAMES = 2
CLEAR_HOLD_S = 0.45
MAX_CONFIRM_GAP_S = 0.25
DEFAULT_CLICK_DELAY_MS = 0
DEFAULT_CLICK_HOLD_MS = 100
MIN_CLICK_DELAY_MS = 0
MAX_CLICK_DELAY_MS = 1000
MIN_CLICK_HOLD_MS = 20
MAX_CLICK_HOLD_MS = 500
AUTO_SAVE_HIT_FRAMES = True

BG = "#f3f5f8"
PANEL_BG = "#ffffff"
TEXT = "#172033"
MUTED = "#667085"
BORDER = "#dce2ea"
BLUE = "#2563eb"
BLUE_DARK = "#1d4ed8"
RED = "#b42318"
ORANGE = "#b54708"
GREEN = "#0e7a3d"
LOG_BG = "#0f172a"
LOG_FG = "#d7e2f0"


def enable_dpi_awareness() -> str:
    """在创建 Tk 之前声明 DPI 感知，保证 Win32 窗口坐标为物理像素。"""
    try:
        fn = ctypes.windll.user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = ctypes.c_int
        if fn(ctypes.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
            return "PerMonitorV2"
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return "PerMonitor"
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
        return "System"
    except Exception:
        return "Unaware"


class RunLog:
    """线程不安全的简单日志文件：只在 Tk 主线程调用。"""

    def __init__(self, path: Path):
        self.path = path
        self._fp = open(path, "a", encoding="utf-8", buffering=1)

    def write(self, text: str = "") -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        lines = str(text).splitlines() or [""]
        for line in lines:
            self._fp.write(f"[{stamp}] {line}\n")
        self._fp.flush()

    def close(self) -> None:
        try:
            self._fp.flush()
            self._fp.close()
        except Exception:
            pass


def prepare_output_dirs() -> Path:
    """日志和证据写到脚本旁；若不可写则退到文档目录 / LOCALAPPDATA。"""
    candidates = [
        Path(__file__).resolve().parent,
        Path.home() / "Documents" / "AutoFishingV8_0",
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AutoFishingV8_0",
    ]
    for base in candidates:
        try:
            (base / "logs").mkdir(parents=True, exist_ok=True)
            (base / "evidence").mkdir(parents=True, exist_ok=True)
            probe = base / "logs" / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return base
        except Exception:
            continue
    raise RuntimeError("无法创建 logs / evidence 输出目录")


def version_of(package: str) -> str:
    try:
        from importlib.metadata import version

        return version(package)
    except Exception:
        return "未知"


class FishingApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.scale = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
        self.closing = False
        self.session: wc.CaptureSession | None = None
        self.recognition: RecognitionRunner | None = None
        self.active_target: wc.WindowInfo | None = None
        self.windows: list[wc.WindowInfo] = []
        self.selected_hwnd: int | None = None
        self.last_packet: wc.FramePacket | None = None
        self.packet_target: wc.WindowInfo | None = None
        self._last_snapshot: dict = {}
        self._recog_snapshot: RecognitionSnapshot | None = None
        self._recog_csv_path: Path | None = None
        self._click_csv_fp = None
        self._click_csv_path: Path | None = None
        self._hit_save_count = 0
        self._recog_max_score = 0.0
        self._last_overlay: RecognitionSnapshot | None = None
        self._click_backend = None  # 仅测试注入；生产使用 WinClickBackend
        self._last_click_ui_enabled: bool | None = None
        self._click_snapshot_last: ClickSnapshot | None = None
        self._active_click_delay_ms = DEFAULT_CLICK_DELAY_MS
        self._active_click_hold_ms = DEFAULT_CLICK_HOLD_MS
        self._last_click_clear_wall: float | None = None
        self._click_clear_samples: list[float] = []
        self._uipi_risk = False
        self._uipi_note = ""
        self._self_integrity = win_input.get_current_integrity()
        self._target_integrity = None
        self._template_path = Path(__file__).resolve().parent / "assets" / "hook_template.png"
        if not self._template_path.is_file():
            raise FileNotFoundError(f"缺少模板文件：{self._template_path}")
        self.detector = HookDetector(self._template_path, hit_threshold=DEFAULT_HIT_THRESHOLD)
        self._preview_target_hwnd: int | None = None
        self._preview_times: deque[float] = deque(maxlen=240)
        self._last_seq = 0
        self._first_frame_logged = False
        self._stream_logged = False
        self._no_frame_logged = False
        self._stale_logged = False
        self._minimize_logged = False
        self._last_target_check = 0.0
        self._tick_id = None
        self.photo = None
        self._own_hwnd = 0
        self._dpi_mode = _DPI_MODE

        self.base_dir = prepare_output_dirs()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log = RunLog(self.base_dir / "logs" / f"fishing_{stamp}.log")
        self.evidence_dir = self.base_dir / "evidence"

        root.title(APP_TITLE)
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build_ui()
        # 必须在窗口映射之后取自身顶层 HWND；映射前 Tk 顶层包装窗口可能尚未定型。
        self.root.update_idletasks()
        self._own_hwnd = wc.get_own_root_hwnd(root)
        root.report_callback_exception = self._on_tk_exception

        self._write_environment_log()
        self._ui_log("info", f"程序已启动。{APP_TITLE}")
        self._ui_log(
            "info",
            "自动点击默认关闭（先干跑）：状态机照常运行并记录“本应点击”，但不发送输入。"
            f"模板 {self._template_path.name}（{self.detector.template_size[0]}×{self.detector.template_size[1]}），"
            f"命中阈值 {self.detector.hit_threshold:.2f}；确认 {CONFIRM_FRAMES} 帧，清空保持 {CLEAR_HOLD_S:.2f} s；"
            f"默认点击时机：延迟 {DEFAULT_CLICK_DELAY_MS} ms（看到鱼钩即点）、按住 {DEFAULT_CLICK_HOLD_MS} ms。",
        )
        self._ui_log(
            "info",
            f"本程序完整性级别：{self._self_integrity.label}"
            + (f"（{self._self_integrity.error}）" if self._self_integrity.error else "")
            + "。主 BAT“启动自动钓鱼V8.0.bat”会自动请求管理员权限（UAC 选“是”）；"
            "否则 Windows UIPI 会静默丢弃 SendInput（函数仍可能返回成功）。",
        )
        self.refresh_windows(initial=True)
        self.root.after(33, self._tick)
        # 等窗口真正映射后再用外框尺寸精确定位，避免 Tk 首次映射覆盖几何位置。
        self.root.after(150, self._center_on_workarea)

    # ------------------------------------------------------------------ UI
    def px(self, n: float) -> int:
        return max(1, int(round(n * self.scale)))

    def _build_ui(self) -> None:
        root = self.root
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        width = min(self.px(1000), max(640, sw - 80))
        height = min(self.px(950), max(600, sh - 100))
        # 初次映射就用近似的居中位置（任务栏/标题栏留出余量）；映射后 _center_on_workarea 再精确校正。
        x0 = max(0, (sw - width - self.px(30)) // 2)
        y0 = max(0, (sh - height - self.px(130)) // 2)
        root.geometry(f"{width}x{height}+{x0}+{y0}")
        root.minsize(min(self.px(900), width), min(self.px(740), height))

        outer = tk.Frame(root, bg=BG, padx=self.px(16), pady=self.px(10))
        outer.pack(fill="both", expand=True)

        header = tk.Frame(outer, bg=BG)
        header.pack(fill="x")
        tk.Label(
            header, text=APP_BANNER, font=("Microsoft YaHei UI", 17, "bold"), fg=TEXT, bg=BG
        ).pack(anchor="w")
        tk.Label(
            header, text=APP_SUBTITLE, font=("Microsoft YaHei UI", 9), fg=MUTED, bg=BG
        ).pack(anchor="w", pady=(self.px(2), self.px(8)))

        # -- 目标选择面板 ---------------------------------------------------
        panel = tk.Frame(
            outer, bg=PANEL_BG, padx=self.px(12), pady=self.px(9),
            highlightbackground=BORDER, highlightthickness=1,
        )
        panel.pack(fill="x", pady=(0, self.px(8)))
        tk.Label(
            panel, text="1. 选择游戏窗口（捕获只按 HWND 绑定，不按标题查找）",
            font=("Microsoft YaHei UI", 10, "bold"), bg=PANEL_BG, fg="#344054",
        ).pack(anchor="w")

        line = tk.Frame(panel, bg=PANEL_BG)
        line.pack(fill="x", pady=(self.px(5), self.px(4)))
        self.window_var = tk.StringVar()
        self.window_combo = ttk.Combobox(
            line, textvariable=self.window_var, state="readonly", width=80,
            font=("Microsoft YaHei UI", 9),
        )
        self.window_combo.pack(side="left", fill="x", expand=True, ipady=self.px(2))
        self.window_combo.bind("<<ComboboxSelected>>", self._on_combo_selected)
        self.refresh_btn = tk.Button(
            line, text="刷新窗口列表", command=self.refresh_windows,
            font=("Microsoft YaHei UI", 9), padx=self.px(9), pady=self.px(4),
            bg="#eef2f7", fg="#344054", activebackground="#e2e8f0", relief="flat",
            cursor="hand2",
        )
        self.refresh_btn.pack(side="left", padx=(self.px(7), 0))

        self.detail_var = tk.StringVar(value="尚未选择目标窗口。")
        self.detail_label = tk.Label(
            panel, textvariable=self.detail_var, bg=PANEL_BG, fg="#344054",
            font=("Microsoft YaHei UI", 9), justify="left", anchor="w",
            wraplength=self.px(900),
        )
        self.detail_label.pack(fill="x", anchor="w", pady=(self.px(2), self.px(5)))

        buttons = tk.Frame(panel, bg=PANEL_BG)
        buttons.pack(fill="x")
        self.start_btn = tk.Button(
            buttons, text="开始捕获", command=self.start_capture,
            bg=BLUE, fg="white", activebackground=BLUE_DARK, activeforeground="white",
            disabledforeground="#8fa3c8", relief="flat",
            font=("Microsoft YaHei UI", 10, "bold"), padx=self.px(15), pady=self.px(6),
            cursor="hand2", state="disabled",
        )
        self.start_btn.pack(side="left")
        self.stop_btn = tk.Button(
            buttons, text="停止", command=self.stop_by_user,
            bg="#e4e7ec", fg="#344054", activebackground="#d0d5dd", relief="flat",
            disabledforeground="#98a2b3", font=("Microsoft YaHei UI", 9),
            padx=self.px(13), pady=self.px(6), cursor="hand2", state="disabled",
        )
        self.stop_btn.pack(side="left", padx=self.px(7))
        self.save_btn = tk.Button(
            buttons, text="保存当前帧 PNG", command=self.save_current_frame,
            bg="#e4e7ec", fg="#344054", activebackground="#d0d5dd", relief="flat",
            disabledforeground="#98a2b3", font=("Microsoft YaHei UI", 9),
            padx=self.px(13), pady=self.px(6), cursor="hand2", state="disabled",
        )
        self.save_btn.pack(side="left")
        self.status_var = tk.StringVar(value="请选择目标窗口。")
        self.status_label = tk.Label(
            panel, textvariable=self.status_var, bg=PANEL_BG, fg=MUTED,
            font=("Microsoft YaHei UI", 9, "bold"), justify="left", anchor="w",
            wraplength=self.px(920),
        )
        self.status_label.pack(fill="x", anchor="w", pady=(self.px(6), 0))

        # -- 识别观察面板 ---------------------------------------------------
        recog_panel = tk.Frame(
            outer, bg=PANEL_BG, padx=self.px(12), pady=self.px(8),
            highlightbackground=BORDER, highlightthickness=1,
        )
        recog_panel.pack(fill="x", pady=(0, self.px(8)))
        recog_head = tk.Frame(recog_panel, bg=PANEL_BG)
        recog_head.pack(fill="x")
        tk.Label(
            recog_head, text="2. 识别与单次点击（自动点击默认关闭）",
            font=("Microsoft YaHei UI", 10, "bold"), bg=PANEL_BG, fg="#344054",
        ).pack(side="left")
        tk.Label(
            recog_head,
            text=f"模板：{self._template_path.name}（{self.detector.template_size[0]}×{self.detector.template_size[1]}）"
                 f" · 阈值 {self.detector.hit_threshold:.2f} · 确认 {CONFIRM_FRAMES} 帧 · 清空 {CLEAR_HOLD_S:.2f}s",
            bg=PANEL_BG, fg=MUTED, font=("Microsoft YaHei UI", 8),
        ).pack(side="right")
        self.recog_status_var = tk.StringVar(value="识别：未运行")
        self.recog_status_label = tk.Label(
            recog_panel, textvariable=self.recog_status_var, bg=PANEL_BG, fg=MUTED,
            font=("Microsoft YaHei UI", 9, "bold"), justify="left", anchor="w",
            wraplength=self.px(920),
        )
        self.recog_status_label.pack(fill="x", anchor="w", pady=(self.px(4), 0))
        self.recog_timing_var = tk.StringVar(
            value="识别循环 — ms  |  单帧识别 — ms  |  已识别 0 帧  |  命中 0 次"
        )
        tk.Label(
            recog_panel, textvariable=self.recog_timing_var, bg=PANEL_BG, fg="#475467",
            font=("Consolas", 8), justify="left", anchor="w",
        ).pack(fill="x", anchor="w", pady=(self.px(2), 0))

        timing_row = tk.Frame(recog_panel, bg=PANEL_BG)
        timing_row.pack(fill="x", pady=(self.px(5), 0))
        tk.Label(
            timing_row, text="点击时机：鱼钩出现后等待", bg=PANEL_BG, fg="#344054",
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left")
        self.delay_var = tk.StringVar(value=str(DEFAULT_CLICK_DELAY_MS))
        self.delay_spin = tk.Spinbox(
            timing_row, from_=MIN_CLICK_DELAY_MS, to=MAX_CLICK_DELAY_MS, increment=50,
            textvariable=self.delay_var, width=5, justify="center",
            font=("Consolas", 9), relief="solid", bd=1, state="disabled",
        )
        self.delay_spin.pack(side="left", padx=(self.px(4), self.px(3)))
        tk.Label(timing_row, text="ms 再点，左键按住", bg=PANEL_BG, fg="#344054",
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.hold_var = tk.StringVar(value=str(DEFAULT_CLICK_HOLD_MS))
        self.hold_spin = tk.Spinbox(
            timing_row, from_=MIN_CLICK_HOLD_MS, to=MAX_CLICK_HOLD_MS, increment=10,
            textvariable=self.hold_var, width=5, justify="center",
            font=("Consolas", 9), relief="solid", bd=1, state="disabled",
        )
        self.hold_spin.pack(side="left", padx=(self.px(4), self.px(3)))
        tk.Label(
            timing_row,
            text=f"ms（默认 {DEFAULT_CLICK_DELAY_MS}/{DEFAULT_CLICK_HOLD_MS}；看到黄色鱼钩即可单击；开始捕获前可调，运行中锁定）",
            bg=PANEL_BG, fg=MUTED, font=("Microsoft YaHei UI", 8),
        ).pack(side="left")

        click_row = tk.Frame(recog_panel, bg=PANEL_BG)
        click_row.pack(fill="x", pady=(self.px(5), 0))
        self.click_var = tk.BooleanVar(value=False)
        self.click_check = tk.Checkbutton(
            click_row,
            text="允许自动点击（默认关闭；勾选后仍需确认；仅游戏前台 + 鼠标在游戏窗口内 + 权限不低于游戏时点击）",
            variable=self.click_var, command=self._on_click_toggle,
            bg=PANEL_BG, activebackground=PANEL_BG, selectcolor="#ffffff",
            fg=ORANGE, activeforeground=ORANGE, highlightthickness=0, bd=0,
            font=("Microsoft YaHei UI", 9, "bold"), anchor="w", cursor="hand2",
            state="disabled",
        )
        self.click_check.pack(side="left")
        self.click_state_var = tk.StringVar(value="点击状态：未运行")
        self.click_state_label = tk.Label(
            click_row, textvariable=self.click_state_var, bg=PANEL_BG, fg=MUTED,
            font=("Microsoft YaHei UI", 9, "bold"), anchor="e", justify="right",
        )
        self.click_state_label.pack(side="right")
        self.click_stats_var = tk.StringVar(
            value="触发 0 次 | 实际点击 0 次 | 跳过 0 次 | 失败 0 次 | 取消 0 次 | 干跑 0 次 | 最近点击 —"
        )
        tk.Label(
            recog_panel, textvariable=self.click_stats_var, bg=PANEL_BG, fg="#475467",
            font=("Consolas", 8), justify="left", anchor="w",
        ).pack(fill="x", anchor="w", pady=(self.px(2), 0))

        # -- 预览面板 -------------------------------------------------------
        preview_panel = tk.Frame(outer, bg="#111827", padx=self.px(8), pady=self.px(7))
        preview_panel.pack(fill="both", expand=True)
        top = tk.Frame(preview_panel, bg="#111827")
        top.pack(fill="x", pady=(0, self.px(4)))
        tk.Label(
            top, text="3. 实时预览（命中黄色鱼钩时画出目标框；自动点击状态见上）",
            bg="#111827", fg="white", font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")
        self.preview_info_var = tk.StringVar(value="等待开始")
        tk.Label(
            top, textvariable=self.preview_info_var, bg="#111827", fg="#cbd5e1",
            font=("Consolas", 9),
        ).pack(side="right")
        self.preview = tk.Label(
            preview_panel,
            text="选择《星布谷地》窗口并点击「开始捕获」。\n"
                 "看到黄色鱼钩后原地单击；默认自动点击关闭（干跑）；主 BAT 会自动请求管理员权限。",
            bg="#0b1220", fg="#cbd5e1", font=("Microsoft YaHei UI", 11),
            justify="center", anchor="center",
        )
        self.preview.pack(fill="both", expand=True)
        tk.Label(
            preview_panel,
            text="命中时画框。看到黄色鱼钩后原地单击（默认延迟 0ms/按住 100ms）；不移动鼠标。请用自动请求管理员权限的主 BAT 启动。",
            bg="#111827", fg="#fbbf24", font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", pady=(self.px(4), 0))

        # -- 日志面板 -------------------------------------------------------
        log_panel = tk.Frame(outer, bg=BG)
        log_panel.pack(fill="x", pady=(self.px(7), 0))
        log_head = tk.Frame(log_panel, bg=BG)
        log_head.pack(fill="x")
        tk.Label(
            log_head, text="4. 运行日志（完整日志同时写入文件）",
            bg=BG, fg="#344054", font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")
        tk.Label(
            log_head, text=f"logs\\{self.log.path.name}", bg=BG, fg=MUTED,
            font=("Consolas", 8),
        ).pack(side="right")
        log_box = tk.Frame(log_panel, bg="#0f172a")
        log_box.pack(fill="x", pady=(self.px(3), 0))
        self.log_text = tk.Text(
            log_box, height=4, bg=LOG_BG, fg=LOG_FG, insertbackground=LOG_FG,
            relief="flat", font=("Consolas", 8), wrap="word", state="disabled",
            padx=self.px(6), pady=self.px(4),
        )
        scroll = ttk.Scrollbar(log_box, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.log_text.tag_configure("err", foreground="#ff9b9b")
        self.log_text.tag_configure("warn", foreground="#f6c46a")
        self.log_text.tag_configure("good", foreground="#7ee2a8")
        self.log_text.tag_configure("info", foreground=LOG_FG)

        tk.Label(
            outer,
            text="V8.0 正式版：管理员模式下已通过 32/32 自动收杆；点击默认关闭；每次鱼钩最多一次；不移动鼠标；"
                 "UIPI/非前台/鼠标不在游戏内或被遮挡/停止/失败均不点击。",
            bg=BG, fg=ORANGE, font=("Microsoft YaHei UI", 8), justify="left",
        ).pack(anchor="w", pady=(self.px(5), 0))
        tk.Label(
            outer,
            text="操作提示：看到黄色鱼钩后原地单击即可，不需要移动鼠标；保持游戏前台。"
                 "请用主 BAT“启动自动钓鱼V8.0.bat”启动（自动请求管理员权限，UAC 选“是”）。",
            bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 8), justify="left",
        ).pack(anchor="w", pady=(self.px(2), 0))

    def _center_on_workarea(self) -> None:
        """把整个窗口（含标题栏）放到任务栏上方的工作区中央，避免默认位置贴住任务栏。"""
        try:
            self.root.update_idletasks()
            hwnd = wc.get_own_root_hwnd(self.root)
            left, top, right, bottom = wc.get_window_rect(hwnd)
            outer_w, outer_h = right - left, bottom - top
            if outer_w <= 0 or outer_h <= 0:
                return
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            # 任务栏与窗口边框的保守余量；只负责初始摆放，之后用户可自由拖动。
            margin_bottom = self.px(70)
            x = max(0, (sw - outer_w) // 2)
            y = max(0, (sh - margin_bottom - outer_h) // 2)
            self.log.write(
                f"初始窗口：hwnd=0x{hwnd:08X}, 外框=({left},{top},{right},{bottom}) {outer_w}×{outer_h}, "
                f"屏幕={sw}×{sh}, 移到 +{x}+{y}"
            )
            self.root.geometry(f"+{x}+{y}")
        except Exception:
            self.log.write("窗口居中失败（不影响捕获）：\n" + traceback.format_exc())

    # --------------------------------------------------------------- logging
    def _write_environment_log(self) -> None:
        info = [
            f"应用：{APP_TITLE}",
            "验收背景：管理员 High / 游戏 High 下已通过 32/32 自动收杆稳定性测试（2026-12-15），"
            "此前另有 3/3 实点成功、3/3 干跑正常；默认延迟 0 ms、按住 100 ms、不移动鼠标。",
            f"时间：{datetime.now().isoformat(timespec='seconds')}",
            f"平台：{platform.platform()}",
            f"Python：{sys.version.split()[0]} ({sys.executable})",
            f"windows-capture：{version_of('windows-capture')}；numpy：{version_of('numpy')}；Pillow：{version_of('Pillow')}",
            f"DPI 感知：{self._dpi_mode}；Tk 缩放：{self.scale:.3f}；屏幕：{self.root.winfo_screenwidth()}×{self.root.winfo_screenheight()}",
            f"本程序 PID：{os.getpid()}；自身顶层 HWND：0x{self._own_hwnd:08X}；日志：{self.log.path}",
            "捕获绑定策略：WindowsCapture(window_hwnd=选中 HWND)，window_name 恒为 None。",
            f"识别/点击模式：V8.0 正式版（自动点击默认关闭；点击时机可调）；模板：{self._template_path}（{self.detector.template_size[0]}×{self.detector.template_size[1]}）；"
            f"命中阈值：{self.detector.hit_threshold:.2f}；识别循环目标：{RECOGNITION_TARGET_INTERVAL_MS:.0f} ms；"
            f"确认帧：{CONFIRM_FRAMES}；清空保持：{CLEAR_HOLD_S:.2f} s；确认最大间隔：{MAX_CONFIRM_GAP_S:.2f} s。",
            f"点击时机：默认延迟 {DEFAULT_CLICK_DELAY_MS} ms（看到黄色鱼钩即点）、按住 {DEFAULT_CLICK_HOLD_MS} ms；"
            f"可在界面调整（延迟 {MIN_CLICK_DELAY_MS}–{MAX_CLICK_DELAY_MS} ms，按住 {MIN_CLICK_HOLD_MS}–{MAX_CLICK_HOLD_MS} ms）。",
            f"本程序完整性级别：{self._self_integrity.label}"
            + (f"（{self._self_integrity.error}）" if self._self_integrity.error else "")
            + "；若游戏以管理员运行，必须用管理员身份运行本程序；Windows UIPI 会在目标权限更高时静默丢弃 SendInput，"
              "且函数返回值/GetLastError 不报告该失败。",
            "检测算法：半分辨率黄色圆盘预筛 → 候选 ROI 灰度模板多尺度确认。",
            "点击策略：默认关闭；勾选后仍需确认；仅目标窗口前台且鼠标位于目标窗口内时，在发送前再次检查；"
            "用 SendInput 在当前鼠标位置发送左键按下/抬起（无 MOVE/ABSOLUTE 标志、不调用 SetCursorPos）；"
            "每次鱼钩事件最多一次；等待点击时机期间图标消失则取消；图标稳定消失 0.45 s 后重新布防；点击失败自动关闭自动点击。"
            "点击前还会比较本程序与游戏的完整性级别；若游戏权限更高（如游戏以管理员运行），拒绝点击并提示以管理员身份运行。",
            f"opencv：{version_of('opencv-python')}（实际导入版本 {getattr(__import__('cv2'), '__version__', '未知')}）",
        ]
        for line in info:
            self.log.write(line)

    def _ui_log(self, level: str, message: str) -> None:
        """写文件并显示在日志区；level: info / warn / err / good。"""
        text = str(message)
        self.log.write(text)
        try:
            stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            self.log_text.configure(state="normal")
            for line in text.splitlines() or [""]:
                self.log_text.insert("end", f"{stamp}  {line}\n", level)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except tk.TclError:
            pass

    def _set_status(self, text: str, kind: str = "info") -> None:
        colors = {"info": MUTED, "warn": ORANGE, "error": RED, "good": GREEN}
        self.status_var.set(text)
        self.status_label.configure(fg=colors.get(kind, MUTED))

    def _log_window_full(self, prefix: str, info: wc.WindowInfo) -> None:
        one_line = info.detail_text().replace("\n", " | ")
        self.log.write(f"{prefix}：{one_line} | style=0x{info.style:X} exstyle=0x{info.ex_style:X}")

    # ---------------------------------------------------------- target lists
    def refresh_windows(self, initial: bool = False, *_args) -> None:
        if self.session is not None:
            return
        self.log.write("=" * 100)
        self.log.write("刷新窗口列表")
        try:
            windows = wc.list_windows()
        except Exception as exc:  # noqa: BLE001
            tb = traceback.format_exc()
            self.log.write(tb)
            self._ui_log("err", f"枚举窗口失败：{exc}")
            if not initial:
                messagebox.showerror("刷新失败", f"枚举窗口失败：\n{exc}\n\n请把日志文件发回。")
            self.windows = []
            self.window_combo["values"] = []
            self._apply_selection(None)
            return

        self.windows = windows
        labels = [w.combo_label() for w in windows]
        self.window_combo["values"] = labels
        self.log.write(f"共枚举到 {len(windows)} 个可列出的可见顶层窗口（本程序自身已排除；每个 HWND 独立列出，不按标题去重）：")
        for index, info in enumerate(windows):
            self.log.write(f"[列表项 {index}] {info.detail_text().replace(chr(10), ' | ')}")

        if not windows:
            self._ui_log("warn", "没有找到带标题的可见顶层窗口。请先打开游戏并恢复窗口。")
            self._apply_selection(None)
            return

        # 保留已选中的 HWND；否则只在标题严格等于已知游戏名且唯一时自动选中。
        preserved = None
        if self.selected_hwnd is not None:
            preserved = next((i for i, w in enumerate(windows) if w.hwnd == self.selected_hwnd), None)
        chosen_index = preserved
        auto_note = ""
        if chosen_index is None:
            exact = wc.find_exact_game_windows(windows)
            if len(exact) == 1:
                chosen_index = next(i for i, w in enumerate(windows) if w.hwnd == exact[0].hwnd)
                auto_note = f"已按标题自动预选唯一精确匹配的“{exact[0].title}”窗口；捕获仍只按 HWND。"
            elif len(exact) > 1:
                auto_note = f"发现 {len(exact)} 个标题精确为“星布谷地/Petit Planet”的窗口，请按 HWND/PID 手动选择。"
            else:
                auto_note = "未自动选中：请手动选择游戏窗口；带“疑似辅助窗口，勿选”的项目不要选。"

        if chosen_index is None:
            self._ui_log("warn", f"刷新完成，共 {len(windows)} 个窗口。{auto_note}")
            self._apply_selection(None)
        else:
            info = windows[chosen_index]
            self.window_combo.current(chosen_index)
            self.window_var.set(labels[chosen_index])
            self._apply_selection(info, force_log=True)
            if auto_note:
                self._ui_log("info", auto_note)

    def _on_combo_selected(self, _event=None) -> None:
        index = self.window_combo.current()
        if 0 <= index < len(self.windows):
            self._apply_selection(self.windows[index], force_log=True)

    def _apply_selection(self, info: wc.WindowInfo | None, force_log: bool = False) -> None:
        old_hwnd = self.selected_hwnd
        self.selected_hwnd = info.hwnd if info else None

        if info is None:
            self.window_var.set("")
            try:
                self.window_combo.set("")
            except tk.TclError:
                pass
            self.detail_var.set("尚未选择目标窗口。请从上方列表选择一个标题为《星布谷地》的窗口，再点击开始捕获。")
            self._set_status("请选择目标窗口（只按 HWND 绑定；不要选旧辅助工具窗口）。", "warn")
            if old_hwnd is not None or self.last_packet is not None:
                self._clear_preview("尚未选择目标窗口。\n请先选择游戏窗口。", clear_packet=True)
        else:
            self._log_window_full("选中目标", info)
            self._ui_log(
                "info",
                f"已选中：{info.title!r} | HWND=0x{info.hwnd:08X} | PID={info.pid} | "
                f"进程={info.process_name or '未知'} | 类名={info.class_name or '未知'} | "
                f"矩形={info.rect} | 最小化={info.minimized} | 疑似辅助={info.is_likely_helper}",
            )
            self.detail_var.set(info.detail_text() + ("\n【本窗口被标记为疑似辅助工具，禁止作为捕获目标】" if info.is_likely_helper else ""))
            if info.hwnd != old_hwnd:
                self._clear_preview(
                    "已选择目标，尚未开始捕获。\n点击「开始捕获」，并确认预览是游戏画面。",
                    clear_packet=True,
                )
            if info.is_own_process:
                self._set_status("不能捕获本程序自己的窗口。请选择游戏窗口。", "error")
            elif info.is_likely_helper:
                self._set_status(
                    "这是疑似辅助工具窗口（旧版/本程序不区分），不是游戏。已禁止开始；请选择标题为《星布谷地》的窗口。",
                    "error",
                )
            elif info.title.strip() not in GAME_TITLES:
                self._set_status(
                    f"警告：目标标题不是已知游戏名（{info.title!r}）。开始时会再次要求确认，请核对 HWND/PID 是否选错。",
                    "warn",
                )
            elif info.minimized:
                self._set_status("已选中游戏窗口，但它当前已最小化。请先恢复游戏窗口，再点「开始捕获」。", "warn")
            else:
                self._set_status(
                    "目标已选中（尚未开始捕获）。请核对标题、HWND、PID，再点击「开始捕获」。",
                    "info",
                )

        self._refresh_buttons()

    def _selected_info(self) -> wc.WindowInfo | None:
        if self.selected_hwnd is None:
            return None
        return next((w for w in self.windows if w.hwnd == self.selected_hwnd), None)

    def _refresh_buttons(self) -> None:
        running = self.session is not None
        selected = self._selected_info()
        blocked = selected is None or selected.is_likely_helper or selected.is_own_process
        self.start_btn.configure(state="disabled" if (running or blocked) else "normal")
        self.stop_btn.configure(state="normal" if running else "disabled")
        self.save_btn.configure(state="normal" if self.last_packet is not None else "disabled")
        combo_state = "disabled" if running else "readonly"
        self.window_combo.configure(state=combo_state)
        self.refresh_btn.configure(state="disabled" if running else "normal",
                                  cursor="arrow" if running else "hand2")
        self.click_check.configure(state="normal" if running else "disabled",
                                   cursor="hand2" if running else "arrow")
        spin_state = "disabled" if running else "normal"
        self.delay_spin.configure(state=spin_state)
        self.hold_spin.configure(state=spin_state)

    # ------------------------------------------------------------- preview
    def _clear_preview(self, text: str, clear_packet: bool = True) -> None:
        self.photo = None
        if clear_packet:
            self.last_packet = None
            self.packet_target = None
            self._last_snapshot = {}
            self._preview_target_hwnd = None
            self._preview_times.clear()
            self._last_seq = 0
            self._recog_snapshot = None
            self._last_overlay = None
            self._last_click_clear_wall = None
            self._reset_recognition_ui("识别：未运行")
            self._reset_click_ui()
        try:
            self.preview.configure(image="", text=text)
        except tk.TclError:
            pass

    def _reset_recognition_ui(self, text: str = "识别：未运行") -> None:
        self.recog_status_var.set(text)
        self.recog_status_label.configure(fg=MUTED)
        self.recog_timing_var.set("识别循环 — ms  |  单帧识别 — ms  |  已识别 0 帧  |  命中 0 次")

    def _read_int_setting(self, var, default: int, lo: int, hi: int) -> int:
        try:
            value = int(str(var.get()).strip())
        except Exception:
            value = default
        value = max(lo, min(hi, value))
        var.set(str(value))
        return value

    def _compute_uipi(self, target) -> tuple[bool, str, object, object]:
        own = win_input.get_current_integrity()
        tgt = win_input.get_process_integrity(target.pid) if target is not None else win_input.IntegrityInfo(None, "未知", "无目标", None)
        risk, note = win_input.evaluate_uipi(own, tgt)
        return risk, note, own, tgt

    def _refresh_uipi_for_target(self, target, log_prefix: str = "权限检查") -> bool:
        risk, note, own, tgt = self._compute_uipi(target)
        self._uipi_risk = bool(risk)
        self._uipi_note = note
        self._self_integrity = own
        self._target_integrity = tgt
        self.log.write(f"{log_prefix}：{note}")
        self.log.write(
            f"完整性级别：本程序={own.label}"
            + (f"（{own.error}）" if own.error else "")
            + f"；目标进程 PID={getattr(target, 'pid', None)} 权限={tgt.label}"
            + (f"（{tgt.error}）" if tgt.error else "")
        )
        return bool(risk)

    def _relaunch_as_admin(self) -> None:
        """在用户确认后以管理员身份启动本程序（会退出当前实例）。"""
        try:
            if self.session is not None:
                self._finish_capture("准备以管理员身份重新启动", error=False)
            script = Path(__file__).resolve()
            params = f'"{script}"'
            rc = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", sys.executable, params, str(script.parent), 1
            )
        except Exception:
            self.log.write("请求以管理员身份重新启动异常：\n" + traceback.format_exc())
            rc = 0
        if rc and int(rc) > 32:
            self._ui_log("info", "已请求以管理员身份重新启动；UAC 确认后新窗口会打开。")
            try:
                self.root.after(300, self.close)
            except tk.TclError:
                self.close()
        else:
            self.log.write(f"请求以管理员身份重新启动失败：ShellExecuteW={rc}")
            self._ui_log("err", "无法自动以管理员身份重新启动。请关闭程序，双击“启动自动钓鱼V8.0.bat”（会自动请求管理员权限）。")
            messagebox.showwarning(
                "无法自动提升权限",
                "无法以管理员身份重新启动。\n\n请关闭本程序，双击“启动自动钓鱼V8.0.bat”（会自动请求管理员权限）；"
                "或右键该 BAT 选择“以管理员身份运行”。",
            )

    def _reset_click_ui(self, text: str = "点击状态：未运行") -> None:
        self.click_state_var.set(text)
        self.click_state_label.configure(fg=MUTED)
        self.click_stats_var.set("触发 0 次 | 实际点击 0 次 | 跳过 0 次 | 失败 0 次 | 取消 0 次 | 干跑 0 次 | 最近点击 —")
        self.click_var.set(False)
        self._last_click_ui_enabled = None
        self._last_click_clear_wall = None
        try:
            self.click_check.configure(state="disabled", cursor="arrow")
        except tk.TclError:
            pass

    def _preview_fps(self) -> float:
        now = time.perf_counter()
        while self._preview_times and now - self._preview_times[0] > 1.5:
            self._preview_times.popleft()
        n = len(self._preview_times)
        if n < 2:
            return 0.0
        span = self._preview_times[-1] - self._preview_times[0]
        if span <= 0.02:
            return 0.0
        if now - self._preview_times[-1] > 1.0:
            return 0.0
        return (n - 1) / span

    def _render_packet(self, packet: wc.FramePacket) -> None:
        now = time.perf_counter()
        self._preview_times.append(now)
        box_w = max(self.px(320), self.preview.winfo_width() - 4)
        box_h = max(self.px(180), self.preview.winfo_height() - 4)
        # 用 OpenCV 直接缩到预览尺寸，避免先创建 2560×1600 的 PIL 图再缩略图
        # （PIL fromarray + thumbnail 合计约 34 ms；cv2.resize 明显更快）。
        scale = min(box_w / float(packet.width), box_h / float(packet.height), 1.0)
        out_w = max(1, int(round(packet.width * scale)))
        out_h = max(1, int(round(packet.height * scale)))
        if out_w != packet.width or out_h != packet.height:
            small = cv2.resize(packet.rgb, (out_w, out_h), interpolation=cv2.INTER_AREA)
        else:
            small = packet.rgb
        image = Image.fromarray(np.ascontiguousarray(small), "RGB")
        snap = self._recog_snapshot
        self._last_overlay = None
        if (
            snap is not None
            and snap.hit
            and snap.bbox is not None
            and snap.last_detect_wall is not None
            and (time.time() - snap.last_detect_wall) < 1.5
        ):
            # 识别结果坐标是原始帧坐标；预览是缩放后的图，按比例映射。
            sx = image.width / float(packet.width)
            sy = image.height / float(packet.height)
            bx, by, bw, bh = snap.bbox
            x0 = max(0, min(image.width - 1, int(round(bx * sx))))
            y0 = max(0, min(image.height - 1, int(round(by * sy))))
            x1 = max(x0 + 1, min(image.width, int(round((bx + bw) * sx))))
            y1 = max(y0 + 1, min(image.height, int(round((by + bh) * sy))))
            draw = ImageDraw.Draw(image)
            draw.rectangle((x0, y0, x1, y1), outline=(0, 255, 110), width=3)
            draw.text((x0 + 4, max(0, y0 - 14)), f"HOOK {snap.score:.2f}", fill=(0, 255, 110))
            self._last_overlay = snap
        self.photo = ImageTk.PhotoImage(image)
        self.preview.configure(image=self.photo, text="")
        self.last_packet = packet
        if self.active_target is not None:
            self.packet_target = self.active_target
        self._preview_target_hwnd = self.active_target.hwnd if self.active_target else None

    # ------------------------------------------------------------- capture
    def start_capture(self) -> None:
        if self.session is not None:
            return
        selected = self._selected_info()
        if selected is None:
            self._ui_log("warn", "未选择目标窗口，已忽略开始请求。")
            return

        self.log.write("=" * 100)
        self._ui_log("info", f"开始捕获请求：HWND=0x{selected.hwnd:08X}（开始前重新读取窗口信息）")
        info = wc.describe_window(selected.hwnd)
        if info is None:
            self._set_status("目标窗口句柄已失效；请刷新窗口列表后重新选择。", "error")
            self._ui_log("err", f"启动前检查失败：HWND=0x{selected.hwnd:08X} 已不是有效窗口。")
            messagebox.showerror("目标已失效", "所选窗口已经关闭或句柄失效。请点击「刷新窗口列表」后重新选择。")
            return

        self._log_window_full("启动前目标校验", info)
        self.log.write(
            f"启动前布尔检查：IsWindow=True, IsWindowVisible={info.visible}, IsIconic={info.minimized}, "
            f"is_own_process={info.is_own_process}, is_likely_helper={info.is_likely_helper}, "
            f"self_hwnd_match={info.hwnd == self._own_hwnd}, own_root_hwnd=0x{self._own_hwnd:08X}"
        )

        if info.hwnd == self._own_hwnd or info.is_own_process or info.pid == os.getpid():
            self._ui_log("err", "安全拦截：目标是本程序自身，已拒绝启动。")
            self._set_status("拒绝启动：目标是本程序自己的窗口。请选择游戏窗口。", "error")
            return
        if info.is_likely_helper:
            self._ui_log("err", "安全拦截：目标是疑似辅助工具窗口，已拒绝启动。")
            self._set_status("拒绝启动：疑似辅助工具窗口，不是游戏。请选择标题为《星布谷地》的窗口。", "error")
            messagebox.showerror(
                "请选择游戏窗口",
                "所选窗口被识别为辅助工具窗口（标题含钓鱼/验证器，进程为 Python/Tk），"
                "不是《星布谷地》游戏。\n\n请重新刷新，并选择标题为“星布谷地”的游戏窗口。",
            )
            return
        if not info.visible:
            self._ui_log("err", "拒绝启动：目标窗口不可见（IsWindowVisible=False）。")
            self._set_status("拒绝启动：目标窗口当前不可见。请恢复游戏后刷新重试。", "error")
            return
        if info.minimized:
            self._ui_log("warn", "拒绝启动：目标窗口处于最小化状态（IsIconic=True）。")
            self._set_status("目标窗口最小化，无法可靠捕获。请先恢复游戏窗口，再点开始。", "warn")
            messagebox.showwarning(
                "请先恢复游戏窗口",
                "目标窗口当前处于最小化状态。\n\n"
                "请点击任务栏上的《星布谷地》恢复窗口（建议窗口/无边框模式，不要最小化），"
                "然后再次点击「开始捕获」。",
            )
            return
        if info.title.strip() not in GAME_TITLES:
            self._ui_log("warn", f"目标标题不在已知游戏名列表：{info.title!r}；将请求人工确认。")
            ok = messagebox.askyesno(
                "确认目标窗口",
                f"所选窗口标题为：\n{info.title}\n\n"
                f"HWND：0x{info.hwnd:08X}    PID：{info.pid}    进程：{info.process_name or '未知'}\n\n"
                "这不是已知的游戏标题。请确认它不是选错的窗口（例如桌面、浏览器、旧辅助工具）。\n"
                "仍要测试捕获这个窗口吗？",
            )
            if not ok:
                self._ui_log("info", "用户取消了非已知标题目标的捕获。")
                self._set_status("已取消。请选择正确的游戏窗口。", "info")
                return

        # -- 真正启动 -------------------------------------------------------
        target = info
        self.active_target = target
        self._clear_preview("正在启动 WGC，等待首帧…\n尚未确认画面正确。", clear_packet=True)
        self._reset_session_flags()
        session = wc.CaptureSession(target)
        self.session = session
        self._refresh_buttons()
        self.preview_info_var.set("WGC 启动中…")
        self._set_status(
            f"正在用 HWND 0x{target.hwnd:08X} 启动 WGC 会话…（window_name 不传入）",
            "info",
        )
        self.log.write(
            "实际调用参数：WindowsCapture(window_hwnd=0x%08X, cursor_capture=None, draw_border=None)；"
            "window_name=None（没有传入任何标题）。边框/光标使用系统默认值。" % target.hwnd
        )
        self.log.write(
            f"目标快照：title={target.title!r}, hwnd=0x{target.hwnd:08X}, pid={target.pid}, "
            f"process={target.process_name!r}, class={target.class_name!r}, rect={target.rect}, "
            f"dpi={target.dpi}, requested_hwnd=0x{session.requested_hwnd:08X}"
        )
        self.log.write(f"启动时间：{datetime.now().isoformat(timespec='milliseconds')}")

        try:
            session.start()
        except Exception as exc:  # noqa: BLE001
            tb = traceback.format_exc()
            self.log.write("WGC 启动异常（完整 traceback）：\n" + tb)
            self.session = None
            self.active_target = None
            self._ui_log("err", f"WGC 启动失败：{type(exc).__name__}: {exc}")
            self._set_status(f"启动失败：{exc}。详见日志。", "error")
            self.preview_info_var.set("未启动")
            self._clear_preview("启动失败。\n请查看下方日志和 logs 文件夹中的最新日志。", clear_packet=True)
            self._refresh_buttons()
            messagebox.showerror(
                "启动捕获失败",
                f"WGC 启动失败：\n{exc}\n\n"
                "请依次确认：\n"
                "1. 目标窗口未最小化，游戏使用窗口或“无边框窗口”模式，未使用独占全屏；\n"
                "2. 没有选错旧的辅助工具窗口，标题/HWND 与游戏一致；\n"
                "3. 若游戏以管理员身份运行，本程序也以相同权限运行；\n"
                "4. 若仍失败，请保留本窗口，并把 logs 文件夹中最新的日志完整发回。",
            )
            return

        # 启动后核对：start_free_threaded 实际绑定的必须还是同一个 HWND。
        if session.requested_hwnd != target.hwnd or session.target.hwnd != target.hwnd:
            self.log.write("严重：实际传入捕获的 HWND 与选择项不一致，立即停止。")
            self._finish_capture("内部校验失败：请求 HWND 与目标 HWND 不一致", error=True)
            return
        after = wc.describe_window(target.hwnd)
        if after is None or after.pid != target.pid:
            self.log.write("严重：启动后目标窗口已失效或 PID 改变，立即停止。")
            self._finish_capture("启动后目标窗口失效或 PID 改变", error=True)
            return
        self._log_window_full("启动后目标校验", after)
        if self._refresh_uipi_for_target(after, "启动前权限检查"):
            self._ui_log(
                "warn",
                f"权限不足：{self._uipi_note}。自动点击会被 Windows 静默拦截，本版将禁止启用实际点击；"
                "请停止后双击“启动自动钓鱼V8.0.bat”（会自动请求管理员权限）。",
            )
            self._set_status(
                "警告：游戏权限高于本程序，Windows UIPI 会静默拦截自动点击；请以管理员身份运行本程序。",
                "warn",
            )
        self.log.write(
            f"WGC 会话已创建：start_free_threaded 已返回；实际绑定 HWND=0x{session.requested_hwnd:08X}；"
            f"请求时间 {session.snapshot().get('since_start_s') or 0.0:.3f}s。此刻尚未收到任何帧，不能视为捕获成功。"
        )
        self._ui_log("info", "WGC 会话已创建，等待首帧。注意：会话创建成功不等于捕获到游戏画面。")
        self.preview_info_var.set("等待首帧…")
        self._set_status(
            "WGC 会话已启动，等待首帧…（尚未确认画面正确，请勿据此判断成功）",
            "info",
        )

        # 启动识别/点击线程。自动点击默认关闭，先干跑（状态机与前置检查照常运行）。
        runner = None
        try:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self._recog_csv_path = self.evidence_dir / f"recognition_{stamp}.csv"
            self._open_click_csv()
            delay_ms = self._read_int_setting(
                self.delay_var, DEFAULT_CLICK_DELAY_MS, MIN_CLICK_DELAY_MS, MAX_CLICK_DELAY_MS
            )
            hold_ms = self._read_int_setting(
                self.hold_var, DEFAULT_CLICK_HOLD_MS, MIN_CLICK_HOLD_MS, MAX_CLICK_HOLD_MS
            )
            self._active_click_delay_ms = delay_ms
            self._active_click_hold_ms = hold_ms
            click_backend = (
                self._click_backend
                if self._click_backend is not None
                else win_input.WinClickBackend(hold_s=hold_ms / 1000.0)
            )
            click_controller = ClickController(
                target,
                backend=click_backend,
                confirm_frames=CONFIRM_FRAMES,
                clear_hold_s=CLEAR_HOLD_S,
                max_confirm_gap_s=MAX_CONFIRM_GAP_S,
                click_delay_s=delay_ms / 1000.0,
            )
            runner = RecognitionRunner(
                session,
                self.detector,
                target_interval_ms=RECOGNITION_TARGET_INTERVAL_MS,
                click_controller=click_controller,
                csv_path=self._recog_csv_path,
            )
            self.recognition = runner
            runner.start()
            self._recog_snapshot = None
            self._hit_save_count = 0
            self._recog_max_score = 0.0
            self._reset_recognition_ui("识别：等待首帧识别…")
            self._reset_click_ui("点击状态：关闭（干跑）；等待鱼钩")
            self.click_check.configure(state="normal", cursor="hand2")
            self.log.write(
                f"识别/点击启动：模板={self._template_path.name}（{self.detector.template_size[0]}×{self.detector.template_size[1]}），"
                f"命中阈值={self.detector.hit_threshold:.2f}，识别循环目标={RECOGNITION_TARGET_INTERVAL_MS:.0f} ms；"
                f"确认帧={CONFIRM_FRAMES}，清空保持={CLEAR_HOLD_S:.2f}s，确认最大间隔={MAX_CONFIRM_GAP_S:.2f}s；"
                f"点击延迟={delay_ms} ms（从首次命中起），按住={hold_ms} ms；"
                f"自动点击默认关闭（先干跑）；自动保存命中帧={AUTO_SAVE_HIT_FRAMES}（JPEG）。"
            )
            self.log.write(f"完整识别 CSV（识别线程写）：{self._recog_csv_path}")
            self.log.write(f"点击事件 CSV（界面写）：{self._click_csv_path}")
            self._ui_log(
                "info",
                f"自动点击默认关闭（干跑）：状态机照常判断并在日志里记录“本应点击”，但不会发送任何输入。"
                f"当前点击时机：鱼钩出现后等待 {delay_ms} ms、按住 {hold_ms} ms。"
                "确认识别/干跑正常后，再勾选“允许自动点击”并确认；仅游戏前台且鼠标在游戏窗口内才会实际点击。",
            )
        except Exception as exc:  # noqa: BLE001
            self.log.write("识别/点击线程启动失败：\n" + traceback.format_exc())
            self._ui_log("err", f"识别/点击线程启动失败：{type(exc).__name__}: {exc}")
            if self.recognition is None:
                self._close_click_csv()
            self._finish_capture("识别/点击线程启动失败", error=True)
            return
        self._refresh_buttons()

    def _reset_session_flags(self) -> None:
        self._last_seq = 0
        self._first_frame_logged = False
        self._stream_logged = False
        self._no_frame_logged = False
        self._stale_logged = False
        self._minimize_logged = False
        self._last_target_check = 0.0
        self.last_packet = None
        self.packet_target = None
        self._last_snapshot = {}
        self._preview_target_hwnd = None
        self._preview_times.clear()
        self._recog_snapshot = None
        self._hit_save_count = 0
        self._recog_max_score = 0.0
        self._last_overlay = None
        self._click_snapshot_last = None
        self._last_click_clear_wall = None
        self._click_clear_samples.clear()

    def stop_by_user(self) -> None:
        if self.session is None:
            return
        # 第一时间禁用自动点击；随后 _finish_capture 会停止线程与捕获。
        self._disable_auto_click_immediately()
        self._finish_capture("用户点击停止", error=False)

    # ------------------------------------------------------- evidence IO
    def _open_click_csv(self) -> None:
        self._close_click_csv()
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = self.evidence_dir / f"click_events_{stamp}.csv"
        fp = open(path, "w", encoding="utf-8", newline="")
        writer = csv.writer(fp)
        writer.writerow([
            "saved_at", "event", "state", "enabled", "bite_index", "score",
            "bbox_x", "bbox_y", "bbox_w", "bbox_h",
            "confirm_frames", "confirm_needed", "confirm_ms", "click_delay_ms", "latency_ms",
            "click_duration_ms", "cursor_x", "cursor_y", "cursor_after_x", "cursor_after_y",
            "foreground_hwnd", "cursor_window_hwnd", "cursor_over_target", "target_hwnd",
            "preflight_ok", "preflight_reason",
            "cursor_moved", "input_sent", "auto_disabled", "reason",
        ])
        fp.flush()
        self._click_csv_fp = fp
        self._click_csv_path = path

    def _close_click_csv(self) -> None:
        fp = self._click_csv_fp
        self._click_csv_fp = None
        if fp is not None:
            try:
                fp.flush()
                fp.close()
            except Exception:
                self.log.write("关闭点击事件 CSV 失败：\n" + traceback.format_exc())

    def _write_click_csv(self, ev: RecognitionEvent) -> None:
        fp = self._click_csv_fp
        if fp is None:
            return
        d = ev.details or {}
        box = d.get("bbox") or ("", "", "", "")
        cursor = d.get("cursor") or ("", "")
        cursor_after = d.get("cursor_after") or ("", "")
        try:
            when = datetime.fromtimestamp(ev.wall_time).isoformat(timespec="milliseconds")
            csv.writer(fp).writerow([
                when,
                ev.kind,
                d.get("state", "CLICK_ONCE"),
                int(bool(d.get("enabled"))),
                d.get("bite_index", ""),
                d.get("score", ""),
                box[0], box[1], box[2], box[3],
                d.get("confirm_frames", ""),
                d.get("confirm_needed", ""),
                d.get("confirm_ms", ""),
                d.get("click_delay_ms", ""),
                d.get("latency_ms", d.get("confirm_ms", "")),
                d.get("click_duration_ms", ""),
                cursor[0], cursor[1],
                cursor_after[0], cursor_after[1],
                d.get("foreground_hwnd", ""),
                d.get("cursor_window_hwnd", ""),
                "" if "cursor_over_target" not in d else int(bool(d.get("cursor_over_target"))),
                d.get("target_hwnd", ""),
                "" if "preflight_ok" not in d else int(bool(d.get("preflight_ok"))),
                d.get("preflight_reason", ""),
                "" if "cursor_moved" not in d else int(bool(d.get("cursor_moved"))),
                "" if "input_sent" not in d else int(bool(d.get("input_sent"))),
                "" if "auto_disabled" not in d else int(bool(d.get("auto_disabled"))),
                d.get("reason", ""),
            ])
            fp.flush()
        except Exception:
            self.log.write("写点击事件 CSV 失败：\n" + traceback.format_exc())

    def _recognition_meta(self, detection: DetectionResult | None, snapshot: RecognitionSnapshot | None) -> dict | None:
        if detection is not None:
            return {
                "template": self._template_path.name,
                "template_size": list(self.detector.template_size),
                "threshold": round(float(detection.threshold), 4),
                "hit": bool(detection.hit),
                "score": round(float(detection.score), 6),
                "bbox": list(detection.bbox) if detection.bbox else None,
                "scale": None if detection.scale is None else round(float(detection.scale), 4),
                "candidates": int(detection.candidates),
                "used_candidates": int(detection.used_candidates),
                "single_detect_ms": round(float(detection.elapsed_ms), 2),
            }
        if snapshot is not None:
            return {
                "template": self._template_path.name,
                "template_size": list(self.detector.template_size),
                "threshold": round(float(snapshot.threshold), 4),
                "hit": bool(snapshot.hit),
                "score": round(float(snapshot.score), 6),
                "bbox": list(snapshot.bbox) if snapshot.bbox else None,
                "scale": None if snapshot.scale is None else round(float(snapshot.scale), 4),
                "candidates": int(snapshot.candidates),
                "detection_frame_seq": int(snapshot.frame_seq),
                "single_detect_ms": round(float(snapshot.detect_ms), 2),
                "loop_ms": round(float(snapshot.loop_ms), 2),
            }
        return None

    def _process_recognition_events(
        self, events: list[RecognitionEvent], capture_snapshot: dict | None = None
    ) -> str | None:
        """处理识别/点击事件；返回错误文本（如有）。命中帧在这里自动保存（JPEG，~30 ms）。"""
        error: str | None = None
        for ev in events:
            d = ev.details or {}
            if ev.kind == "error":
                tb = ev.error or "未知识别异常"
                self.log.write("识别线程异常（完整 traceback）：\n" + tb)
                self._ui_log("err", "识别线程异常，已停止捕获。详情见日志。")
                error = tb.strip().splitlines()[-1] if tb.strip() else "识别线程异常"
            elif ev.kind == "hit":
                result = ev.result
                if result is None:
                    continue
                self._last_click_clear_wall = None
                box = result.bbox
                self._recog_max_score = max(self._recog_max_score, float(result.score))
                self._ui_log(
                    "good",
                    f"识别：命中黄色鱼钩图标！score={result.score:.3f}，位置={box}，"
                    f"缩放={result.scale if result.scale is not None else float('nan'):.2f}，"
                    f"候选={result.candidates}，单帧={result.elapsed_ms:.1f} ms。",
                )
                if AUTO_SAVE_HIT_FRAMES and ev.packet is not None:
                    snap = capture_snapshot
                    if snap is None and self.session is not None:
                        snap = self.session.snapshot()
                    if snap is None:
                        snap = self._last_snapshot
                    path = self._save_packet(
                        ev.packet, "hit_frame", snap or {}, detection=result, image_format="jpeg"
                    )
                    if path is not None:
                        self._hit_save_count += 1
                        self._ui_log("info", f"命中帧已自动保存（JPG）：{path}")
                    else:
                        self._ui_log("warn", "命中帧自动保存失败（识别结果仍然有效，详见日志）。")
            elif ev.kind == "clear":
                score = ev.result.score if ev.result is not None else 0.0
                self._ui_log("info", f"识别：黄色鱼钩提示消失 / 未命中（当前帧 score={score:.3f}）。")
                if self._last_click_clear_wall is not None:
                    delta_ms = max(0.0, (ev.wall_time - self._last_click_clear_wall) * 1000.0)
                    self._click_clear_samples.append(delta_ms)
                    self._ui_log(
                        "info",
                        f"点击后图标消失用时：{delta_ms:.0f} ms（若期间未手动补点，可作为点击是否生效的参考）。",
                    )
                    self._last_click_clear_wall = None

            # ---------------- 点击状态机事件 ----------------
            elif ev.kind == "would_click":
                self._write_click_csv(ev)
                idx = d.get("bite_index", "?")
                ready = bool(d.get("preflight_ok"))
                pre_text = "前台/鼠标位置检查通过" if ready else f"实际启用时会跳过：{d.get('preflight_reason', '前置检查未通过')}"
                self._ui_log(
                    "info",
                    f"干跑：第 {idx} 次鱼钩满足单次点击条件（确认 {d.get('confirm_frames')} 帧，"
                    f"从首次命中到触发 {float(d.get('confirm_ms', 0.0)):.1f} ms，"
                    f"配置延迟 {d.get('click_delay_ms', self._active_click_delay_ms)} ms，"
                    f"score={float(d.get('score', 0.0)):.3f}）；"
                    f"{pre_text}。自动点击关闭，未发送任何输入。",
                )
            elif ev.kind == "click_abort":
                self._write_click_csv(ev)
                self._ui_log(
                    "warn",
                    f"本次不点击：{d.get('reason', '等待点击时机期间图标消失/中断')}。"
                    f"（配置延迟 {d.get('click_delay_ms', self._active_click_delay_ms)} ms；未发送输入；"
                    "等下一次鱼钩重新确认。）",
                )
            elif ev.kind == "click":
                self._write_click_csv(ev)
                self._last_click_clear_wall = ev.wall_time
                cursor = d.get("cursor") or ("?", "?")
                after = d.get("cursor_after") or cursor
                moved = "光标前后一致" if not d.get("cursor_moved") else "注意：光标在点击期间发生变化"
                self._ui_log(
                    "good",
                    f"自动点击：已发送一次左键（当前鼠标位置 x={cursor[0]}, y={cursor[1]}；第 {d.get('bite_index', '?')} 次；"
                    f"确认 {d.get('confirm_frames')} 帧 / 从首次命中到触发 {float(d.get('confirm_ms', 0.0)):.1f} ms；"
                    f"配置：延迟 {d.get('click_delay_ms', self._active_click_delay_ms)} ms、按住 {self._active_click_hold_ms} ms；"
                    f"实际按住/点击耗时 {float(d.get('click_duration_ms', 0.0)):.1f} ms；{moved}；"
                    f"光标点击后位置 x={after[0]}, y={after[1]}）。",
                )
            elif ev.kind == "click_skip":
                self._write_click_csv(ev)
                self._ui_log(
                    "warn",
                    f"跳过点击：{d.get('reason', '前置检查未通过')}。未发送输入；本鱼钩事件不再重试。",
                )
            elif ev.kind == "click_fail":
                self._write_click_csv(ev)
                self.click_var.set(False)
                self._last_click_ui_enabled = False
                self._ui_log(
                    "err",
                    f"自动点击失败：{d.get('reason', '未知错误')}。不会重试；自动点击已自动关闭，请排查后再启用。",
                )
            elif ev.kind == "rearmed":
                self._write_click_csv(ev)
                self._ui_log(
                    "info",
                    f"点击状态：图标稳定消失，已重新布防（自动点击：{'开启' if d.get('enabled') else '关闭/干跑'}）。",
                )
        return error

    def _poll_recognition(self, capture_snapshot: dict | None = None) -> str | None:
        runner = self.recognition
        if runner is None:
            return None
        events = runner.drain_events()
        error = self._process_recognition_events(events, capture_snapshot)
        snap = runner.latest()
        if snap is not None:
            self._recog_snapshot = snap
            self._recog_max_score = max(self._recog_max_score, snap.max_score)
            self._update_recognition_ui(snap)
        click_snap = runner.click_snapshot()
        if click_snap is not None:
            self._click_snapshot_last = click_snap
            self._update_click_ui(click_snap)
        if error is None and snap is not None and snap.error:
            error = snap.error
        return error

    def _update_click_ui(self, click_snap: ClickSnapshot) -> None:
        if bool(self.click_var.get()) != bool(click_snap.enabled):
            # 控制器拒绝启用、点击失败自动关闭、或用户已取消时保持 UI 与真实状态一致。
            self.click_var.set(bool(click_snap.enabled))
        self._last_click_ui_enabled = bool(click_snap.enabled)
        state_text = {
            WAIT_FOR_BITE: "已布防，等待鱼钩",
            CONFIRM_BITE: f"确认中 {click_snap.confirm_count}/{click_snap.confirm_needed}",
            WAIT_TIMING: f"已确认，等待点击时机（{self._active_click_delay_ms} ms）",
            WAIT_FOR_CLEAR: "等待图标消失",
        }.get(click_snap.state, click_snap.state)
        if self._uipi_risk:
            prefix = "点击状态：权限不足（需管理员）"
            color = ORANGE
        elif click_snap.enabled:
            prefix = "点击状态：已启用"
            color = GREEN if click_snap.state == WAIT_FOR_BITE else ORANGE
        else:
            prefix = "点击状态：关闭（干跑）"
            color = MUTED
        self.click_state_var.set(f"{prefix} · {state_text}")
        self.click_state_label.configure(fg=color)
        last = "—"
        if click_snap.last_click_wall is not None and click_snap.last_click_cursor is not None:
            when = datetime.fromtimestamp(click_snap.last_click_wall).strftime("%H:%M:%S")
            x, y = click_snap.last_click_cursor
            last = f"{when} @ ({x},{y})"
            if click_snap.last_latency_ms is not None:
                last += f" {click_snap.last_latency_ms:.0f}ms"
        if self._uipi_risk:
            perm = "权限不足（需管理员）"
        elif self._self_integrity is not None and self._target_integrity is not None:
            perm = f"权限 {self._self_integrity.label}/{self._target_integrity.label}"
        else:
            perm = "权限 —/—"
        self.click_stats_var.set(
            f"{perm} | 触发 {click_snap.bite_events} 次 | 实际点击 {click_snap.click_count} 次 | "
            f"跳过 {click_snap.skip_count} 次 | 失败 {click_snap.fail_count} 次 | "
            f"取消 {click_snap.abort_count} 次 | 干跑 {click_snap.would_click_count} 次 | 最近点击 {last}"
        )
        if click_snap.auto_disabled and not click_snap.enabled:
            # 失败事件已单独记录；这里只确保勾选框回到关闭状态。
            self.click_var.set(False)

    def _update_recognition_ui(self, snap: RecognitionSnapshot) -> None:
        if snap.error:
            self.recog_status_var.set(f"识别：异常 — {snap.error}")
            self.recog_status_label.configure(fg=RED)
        elif snap.last_detect_wall is None:
            self.recog_status_var.set("识别：等待首帧识别…")
            self.recog_status_label.configure(fg=MUTED)
        else:
            age = max(0.0, time.time() - snap.last_detect_wall)
            if age > 1.5:
                self.recog_status_var.set(
                    f"识别：超过 {age:.1f} 秒没有新的识别结果（请检查捕获是否停滞）"
                )
                self.recog_status_label.configure(fg=ORANGE)
            elif snap.hit:
                box = snap.bbox or (0, 0, 0, 0)
                self.recog_status_var.set(
                    f"识别：命中黄色鱼钩图标（score={snap.score:.3f}，位置 x={box[0]}, y={box[1]}, "
                    f"{box[2]}×{box[3]}，阈值 {snap.threshold:.2f}）"
                )
                self.recog_status_label.configure(fg=GREEN)
            else:
                self.recog_status_var.set(
                    f"识别：未命中（当前最高 score={snap.score:.3f}，阈值 {snap.threshold:.2f}）"
                )
                self.recog_status_label.configure(fg=MUTED)
        loop_text = f"{snap.loop_ms:.1f} ms" if snap.loop_ms > 0.01 else "—"
        detect_text = f"{snap.detect_ms:.1f} ms" if snap.detections else "—"
        self.recog_timing_var.set(
            f"识别循环 {loop_text}（目标 {snap.loop_interval_ms:.0f} ms）  |  单帧识别 {detect_text}  |  "
            f"已识别 {snap.detections} 帧  |  命中事件 {snap.hits} 次"
        )

    def _disable_auto_click_immediately(self) -> None:
        """停止/关闭时第一时间禁用自动点击；实际点击还会在发送前检查该标志。"""
        runner = self.recognition
        if runner is not None:
            try:
                runner.set_click_enabled(False)
            except Exception:
                self.log.write("停止前关闭自动点击异常：\n" + traceback.format_exc())
        try:
            self.click_var.set(False)
        except tk.TclError:
            pass
        self._last_click_ui_enabled = False

    def _on_click_toggle(self) -> None:
        want = bool(self.click_var.get())
        runner = self.recognition
        if runner is None:
            self.click_var.set(False)
            self._refresh_buttons()
            return
        if want:
            if self.active_target is not None and self._refresh_uipi_for_target(self.active_target, "启用前权限检查"):
                self.click_var.set(False)
                self._ui_log("warn", f"不能启用自动点击：{self._uipi_note}。")
                self._set_status(
                    "权限不足：游戏权限高于本程序，Windows UIPI 会静默拦截自动点击；请以管理员身份运行本程序。",
                    "warn",
                )
                msg = (
                    "检测到权限不匹配：\n\n"
                    f"{self._uipi_note}\n\n"
                    "Windows 的 UIPI 机制会在游戏权限更高时静默丢弃 SendInput（函数仍返回成功），"
                    "因此即使日志显示“已发送”，游戏也可能完全收不到。\n\n"
                    "请关闭本程序，双击“启动自动钓鱼V8.0.bat”（会自动请求管理员权限），或右键该 BAT 选择“以管理员身份运行”。"
                )
                if messagebox.askyesno(
                    "权限不足：需要以管理员身份运行",
                    msg + "\n\n是否现在以管理员身份重新启动本程序？",
                    icon="warning",
                ):
                    self._relaunch_as_admin()
                return
            ctrl = runner.click_snapshot()
            snap = runner.latest()
            if snap is not None and snap.hit:
                self.click_var.set(False)
                self._set_status("当前仍检测到黄色鱼钩；请等图标消失并重新布防后再启用自动点击。", "warn")
                self._ui_log("warn", "未能启用自动点击：当前画面仍检测到鱼钩或正在确认，请稍后再启用。")
                if ctrl is not None:
                    self._update_click_ui(ctrl)
                return
            ok = messagebox.askyesno(
                "启用自动点击（请确认）",
                "启用后，当连续 2 帧识别到黄色鱼钩、并等到设定的点击时机后，程序会在【当前鼠标位置】发送一次左键点击：\n\n"
                f"• 当前设置：看到黄色鱼钩后延迟 {self._active_click_delay_ms} ms、按住 {self._active_click_hold_ms} ms（开始捕获前可调；默认 0/100）；\n"
                "• 等待点击时机期间图标必须持续存在；图标消失/中断则本次不点击；\n"
                "• 不会移动鼠标，也不会寻找按钮坐标；\n"
                "• 只有当《星布谷地》在前台、鼠标位于游戏窗口内、且本程序权限不低于游戏时才会点击；\n"
                "• 若游戏以管理员身份运行，必须用管理员身份运行本程序；否则 Windows UIPI 会静默丢弃点击；\n"
                "• 每次鱼钩事件最多点击一次；图标稳定消失 0.45 秒后才重新布防；\n"
                "• 取消勾选/停止/捕获断流/识别异常时不会点击；点击失败会自动关闭自动点击；\n"
                "• 请把鼠标放在你想点击的游戏位置，并保持游戏在前台。\n\n"
                "确认启用自动点击？",
                icon="warning",
            )
            if not ok:
                self.click_var.set(False)
                self._ui_log("info", "用户取消了自动点击启用。")
                if ctrl is not None:
                    self._update_click_ui(ctrl)
                return
            ok2, msg = runner.set_click_enabled(True)
            if not ok2:
                self.click_var.set(False)
                self._last_click_ui_enabled = False
                self._ui_log("warn", f"未能启用自动点击：{msg}")
                self._set_status(f"未能启用自动点击：{msg}", "warn")
                messagebox.showwarning("无法启用自动点击", msg)
            else:
                self._last_click_ui_enabled = True
                self._ui_log(
                    "warn",
                    f"自动点击已启用！当前设置：等待 {self._active_click_delay_ms} ms、按住 {self._active_click_hold_ms} ms；"
                    "请保持游戏在前台、鼠标位于游戏窗口内；程序不会移动鼠标。",
                )
                self._set_status(
                    "自动点击已启用：仅游戏前台 + 鼠标在游戏窗口内才会点击；每次鱼钩最多一次。",
                    "warn",
                )
        else:
            runner.set_click_enabled(False)
            self._last_click_ui_enabled = False
            self._ui_log("info", "自动点击已关闭（暂停）：观察与干跑继续，后续不会再发送点击。")
            self._set_status("自动点击已关闭：观察与干跑继续，后续不会点击。", "info")
        ctrl = runner.click_snapshot()
        if ctrl is not None:
            self._update_click_ui(ctrl)
        self._refresh_buttons()

    def _finish_capture(self, reason: str, error: bool = False) -> None:
        session = self.session
        if session is None:
            return
        self._disable_auto_click_immediately()
        target = self.active_target
        self.log.write("-" * 100)
        self.log.write(f"停止捕获：{reason}")
        snap_before = session.snapshot()
        packet = session.latest()

        # 先停识别/点击线程并处理残留事件；命中帧与点击事件仍会记录。
        runner = self.recognition
        self.recognition = None
        recog_last: RecognitionSnapshot | None = None
        click_last: ClickSnapshot | None = None
        recog_error: str | None = None
        if runner is not None:
            try:
                # 先禁用自动点击，再停线程；若线程恰在发送点击，输入API自身会完成一次原子点击。
                try:
                    runner.set_click_enabled(False)
                except Exception:
                    pass
                events = runner.drain_events()
                if events:
                    recog_error = self._process_recognition_events(events, capture_snapshot=snap_before)
                stopped_ok = runner.stop(timeout=2.0)
                if not stopped_ok:
                    self.log.write("警告：识别线程在 2 秒内没有退出（daemon 线程）。")
                # 停止后可能还有最后一帧/最后一个点击事件在队列中。
                events = runner.drain_events()
                if events:
                    more_error = self._process_recognition_events(events, capture_snapshot=snap_before)
                    recog_error = recog_error or more_error
                recog_last = runner.latest()
                click_last = runner.click_snapshot()
                if click_last is not None:
                    self._click_snapshot_last = click_last
                if recog_error is None and recog_last is not None and recog_last.error:
                    recog_error = recog_last.error
            except Exception:
                self.log.write("停止识别线程异常：\n" + traceback.format_exc())
            finally:
                self._close_click_csv()
            if recog_last is not None:
                self._recog_snapshot = recog_last
                self._recog_max_score = max(self._recog_max_score, recog_last.max_score)
        else:
            self._close_click_csv()

        stop_error = session.stop()
        self.session = None
        if stop_error:
            self.log.write(f"CaptureControl.stop() 返回异常：{stop_error}")
        finished = datetime.now().isoformat(timespec="milliseconds")
        self.log.write(
            f"捕获结束时间：{finished}；共收到 {snap_before['frames']} 帧；"
            f"首帧延迟 {snap_before['first_latency_ms'] if snap_before['first_latency_ms'] is not None else '—'} ms；"
            f"停止前捕获回调 FPS={snap_before['fps']:.2f}；停止前帧间隔="
            f"{snap_before['interval_ms'] if snap_before['interval_ms'] is not None else '—'} ms"
        )
        self.log.write(f"停止原因详情：{reason}" + (f"；stop 异常：{stop_error}" if stop_error else ""))
        if target is not None:
            self._log_window_full("捕获结束时目标", target)

        if recog_last is not None:
            self.log.write(
                f"识别汇总：模板={self._template_path.name}，阈值={recog_last.threshold:.2f}，"
                f"已识别 {recog_last.detections} 帧，命中事件 {recog_last.hits} 次，"
                f"最高 score={recog_last.max_score:.4f}，"
                f"识别循环中位 {recog_last.loop_ms:.1f} ms（目标 {recog_last.loop_interval_ms:.0f} ms），"
                f"单帧识别中位 {recog_last.detect_ms:.1f} ms，命中帧自动保存 {self._hit_save_count} 张，"
                f"完整识别 CSV={self._recog_csv_path}。"
            )
        else:
            self.log.write("识别汇总：识别线程未产生结果。")
        if click_last is not None:
            self.log.write(
                f"点击汇总：自动点击最终={'开启' if click_last.enabled else '关闭'}；"
                f"确认帧={CONFIRM_FRAMES}，清空保持={CLEAR_HOLD_S:.2f}s，确认最大间隔={MAX_CONFIRM_GAP_S:.2f}s；"
                f"点击时机：延迟={self._active_click_delay_ms} ms（从首次命中起），按住={self._active_click_hold_ms} ms；"
                f"UIPI风险={'是' if self._uipi_risk else '否'}（{self._uipi_note}）；"
                f"触发 {click_last.bite_events} 次，实际点击 {click_last.click_count} 次，"
                f"跳过 {click_last.skip_count} 次，失败 {click_last.fail_count} 次，取消 {click_last.abort_count} 次，"
                f"干跑 {click_last.would_click_count} 次；点击事件 CSV={self._click_csv_path}。"
            )
        else:
            self.log.write("点击汇总：未产生点击状态。")
        if self._click_clear_samples:
            vals = sorted(self._click_clear_samples)
            ok_fast = sum(1 for x in vals if x <= 400.0)
            self.log.write(
                f"收杆参考（本轮）：点击后图标消失 {len(vals)} 次，min={min(vals):.0f} ms，"
                f"中位={median(vals):.0f} ms，max={max(vals):.0f} ms，≤400ms {ok_fast} 次。"
                "短时间消失通常表示点击生效；如期间手动补点则仅供参考。"
            )
        if recog_error:
            self.log.write(f"识别异常：{recog_error}")

        # 保留最后一帧和它所属的目标元数据，停止后仍可保存证据。
        self.last_packet = packet
        if packet is not None and target is not None:
            self.packet_target = target
        self._last_snapshot = dict(snap_before)
        self.active_target = None
        self._preview_target_hwnd = target.hwnd if (target and packet is not None) else None

        if packet is not None:
            self.preview_info_var.set(
                f"已停止 | 最后帧 {packet.width}×{packet.height} | 本次共 {snap_before['frames']} 帧"
            )
        else:
            self.preview_info_var.set("已停止 | 本次未收到帧")

        hit_events = recog_last.hits if recog_last is not None else 0
        self._reset_recognition_ui(f"识别：已停止（本次命中事件 {hit_events} 次）")
        if recog_last is not None:
            self.recog_timing_var.set(
                f"已停止 | 已识别 {recog_last.detections} 帧 | 命中事件 {hit_events} 次 | "
                f"最高 score {recog_last.max_score:.3f} | 单帧识别中位 {recog_last.detect_ms:.1f} ms"
            )

        self.click_var.set(False)
        self._last_click_ui_enabled = False
        if click_last is not None:
            self._update_click_ui(click_last)
        self.click_state_var.set("点击状态：已停止（自动点击关闭）")
        self.click_state_label.configure(fg=MUTED)
        try:
            self.click_check.configure(state="disabled", cursor="arrow")
        except tk.TclError:
            pass

        if error:
            self._set_status(f"捕获已停止：{reason}", "error")
            self._ui_log("err", f"捕获停止（异常/失效）：{reason}")
        elif packet is not None:
            self._set_status(f"已停止捕获（{reason}）。预览保留最后一帧，可点「保存当前帧 PNG」。", "info")
            self._ui_log("info", f"已停止捕获（{reason}）。")
        else:
            self._set_status(f"已停止捕获（{reason}）。本次没有收到任何帧。", "info")
            self._ui_log("warn", f"已停止捕获（{reason}）；本次没有收到任何帧，不能视为捕获成功。")

        self._refresh_buttons()

    # ------------------------------------------------------------ ticks
    def _on_first_frame(self, packet: wc.FramePacket, snap: dict) -> None:
        self._first_frame_logged = True
        self._no_frame_logged = False
        self._stale_logged = False
        latency = snap.get("first_latency_ms")
        latency_text = f"{latency:.1f} ms" if latency is not None else "未知"
        self.log.write(
            f"首帧到达：seq={packet.seq}, 尺寸={packet.width}×{packet.height}, "
            f"首帧延迟={latency_text}, 到达时间="
            f"{datetime.fromtimestamp(packet.arrival_wall).isoformat(timespec='milliseconds')}"
        )
        self._ui_log("info", f"收到首帧：{packet.width}×{packet.height}，首帧延迟 {latency_text}。")
        self._set_status(
            "已收到首帧：请人工确认预览区是《星布谷地》游戏画面（不是本工具、桌面或黑屏）；"
            "自动点击默认关闭（干跑），识别会在预览上画出黄色鱼钩目标框。",
            "warn",
        )
        path = self._save_packet(packet, "first_frame", snap, image_format="jpeg")
        if path is not None:
            self._ui_log("info", f"首帧 JPG 已自动保存：{path}")
        else:
            self._ui_log("warn", "首帧 JPG 自动保存失败；仍可稍后手动保存。")
        # 首帧到达后 last_packet 才有值，需要立即刷新按钮，让“保存当前帧”可用。
        self._refresh_buttons()

    def _save_packet(
        self,
        packet: wc.FramePacket,
        prefix: str,
        snap: dict,
        detection: DetectionResult | None = None,
        recog_snapshot: RecognitionSnapshot | None = None,
        image_format: str = "jpeg",
    ) -> Path | None:
        target = self.active_target or self.packet_target
        if target is None:
            return None
        fmt = "png" if str(image_format).lower() == "png" else "jpeg"
        try:
            self.evidence_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            ext = ".png" if fmt == "png" else ".jpg"
            image_path = self.evidence_dir / f"{prefix}_{stamp}_hwnd{target.hwnd:08X}{ext}"
            meta_path = image_path.with_suffix(".json")
            image = Image.fromarray(packet.rgb, "RGB")
            if fmt == "png":
                image.save(image_path)
            else:
                # JPEG 约 26 ms（PNG 默认压缩约 880 ms）；V8.0 的自动命中帧存证不能阻塞点击。
                image.save(image_path, format="JPEG", quality=92)
            meta = {
                "app": APP_TITLE,
                "mode": "stage_c_single_click_state_machine",
                "autoclick_note": "自动点击默认关闭；仅用户显式启用后，状态机在确认条件满足时发送一次左键。"
                                  "本 JSON 的 click 为保存时刻的快照；完整点击结果见 click_events_*.csv / 日志。",
                "saved_at": datetime.now().isoformat(timespec="milliseconds"),
                "save_reason": prefix,
                "image": {"format": fmt, "quality": 92 if fmt == "jpeg" else None},
                "human_verification": "PENDING: 必须由人确认图片内是游戏画面；识别结果不代替人工核对",
                "capture": {
                    "api": "Windows Graphics Capture (windows-capture)",
                    "binding": "window_hwnd",
                    "requested_hwnd": f"0x{target.hwnd:08X}",
                    "target_hwnd": f"0x{target.hwnd:08X}",
                    "window_name_passed": None,
                    "cursor_capture": None,
                    "draw_border": None,
                    "border_cursor_note": "None = 使用 windows-capture / 系统默认；未请求无边框或无光标",
                },
                "target": {
                    "title": target.title,
                    "hwnd": f"0x{target.hwnd:08X}",
                    "hwnd_decimal": target.hwnd,
                    "pid": target.pid,
                    "process_name": target.process_name,
                    "class_name": target.class_name,
                    "rect": list(target.rect),
                    "client_size": list(target.client_size),
                    "dpi": target.dpi,
                    "minimized_at_start": target.minimized,
                },
                "frame": {
                    "seq": packet.seq,
                    "width": packet.width,
                    "height": packet.height,
                    "arrival_wall": datetime.fromtimestamp(packet.arrival_wall).isoformat(timespec="milliseconds"),
                    "timespan_s": packet.timespan_s,
                },
                "capture_stats": snap,
            }
            recog_meta = self._recognition_meta(detection, recog_snapshot)
            if recog_meta is not None:
                meta["recognition"] = recog_meta
            click_snap = (
                self.recognition.click_snapshot()
                if self.recognition is not None
                else self._click_snapshot_last
            )
            if click_snap is not None:
                meta["click"] = click_snap.to_dict()
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            self.log.write(f"证据已保存：{fmt.upper()}={image_path}；JSON={meta_path}")
            return image_path
        except Exception as exc:  # noqa: BLE001
            self.log.write("保存证据失败：\n" + traceback.format_exc())
            return None

    def save_current_frame(self) -> None:
        if self.last_packet is None:
            self._ui_log("warn", "尚未收到任何帧，无法保存。请先完成一次捕获。")
            return
        if self.session is not None:
            snap = self.session.snapshot()
        else:
            snap = self._last_snapshot
        path = self._save_packet(
            self.last_packet, "manual_frame", snap,
            recog_snapshot=self._recog_snapshot, image_format="png",
        )
        if path is None:
            self._ui_log("err", "保存当前帧失败，详见日志。")
            messagebox.showerror("保存失败", "保存当前帧失败，请查看日志。")
        else:
            self._ui_log("good", f"当前帧 PNG 已保存：{path}")

    def _update_stats(self, snap: dict) -> None:
        if snap["frames"] and snap["width"]:
            interval = snap.get("interval_ms")
            interval_text = f"{interval:.1f} ms" if interval is not None else "—"
            self.preview_info_var.set(
                f"{snap['width']}×{snap['height']}  |  捕获回调 {snap['fps']:.1f} FPS  |  "
                f"帧间隔 {interval_text}  |  预览 {self._preview_fps():.1f} FPS"
            )
        else:
            since = snap.get("since_start_s") or 0.0
            self.preview_info_var.set(f"尚未收到帧（已等待 {since:.1f}s）")

    def _tick(self) -> None:
        if self.closing:
            return
        try:
            self._tick_once()
        except Exception:  # noqa: BLE001
            self.log.write("界面刷新循环异常：\n" + traceback.format_exc())
            try:
                self._ui_log("err", "界面刷新循环异常，已停止捕获。详情见日志。")
                if self.session is not None:
                    self._finish_capture("界面刷新循环异常", error=True)
                elif self.recognition is not None:
                    self._disable_auto_click_immediately()
                    self.recognition.stop()
                    self.recognition = None
                    self._close_click_csv()
            except Exception:
                self.log.write("停止捕获时再次异常：\n" + traceback.format_exc())
        finally:
            if not self.closing:
                try:
                    self._tick_id = self.root.after(33, self._tick)
                except tk.TclError:
                    pass

    def _tick_once(self) -> None:
        session = self.session
        if session is None:
            return
        now = time.perf_counter()

        if session.error:
            self.log.write("捕获回调异常（完整 traceback）：\n" + (session.error_traceback or session.error))
            self._finish_capture(f"捕获回调异常：{session.error}", error=True)
            return
        if session.closed:
            self.log.write("on_closed 回调触发：目标窗口关闭或 WGC 会话被系统结束。")
            self._finish_capture("目标窗口已关闭或 WGC 会话结束（on_closed）", error=True)
            return

        # 先处理识别/点击事件：命中帧自动保存、点击事件 CSV、识别/点击状态刷新都在这里完成。
        recog_error = self._poll_recognition(session.snapshot())
        if recog_error:
            self._finish_capture(f"识别线程异常：{recog_error}", error=True)
            return

        packet = session.latest()
        snap = session.snapshot()

        if packet is not None and packet.seq != self._last_seq:
            self._last_seq = packet.seq
            self._render_packet(packet)
            snap = session.snapshot()
            self._update_stats(snap)
            if not self._first_frame_logged:
                self._on_first_frame(packet, snap)
            elif self._stale_logged:
                # 断流后恢复：必须清除告警状态，否则会永远停在“超过 2 秒没有新帧”，
                # 且之后再次断流时不会再记录告警。
                self._stale_logged = False
                self._no_frame_logged = False
                self._ui_log(
                    "info",
                    f"断流后恢复：收到新帧（累计 {snap['frames']} 帧）。"
                    "请继续人工确认预览是游戏画面并随游戏变化。",
                )
                self._set_status(
                    f"已恢复收帧（累计 {snap['frames']} 帧）：请继续人工确认画面内容。",
                    "warn",
                )
            elif not self._stream_logged and snap["frames"] >= 12 and (snap.get("first_latency_ms") is not None):
                # 只是“连续收到帧”的提示，不是“画面正确”的结论。
                if snap.get("last_frame_age_s") is None or snap["last_frame_age_s"] < 1.0:
                    self._stream_logged = True
                    self._ui_log(
                        "info",
                        f"已连续收到 {snap['frames']} 帧（捕获回调 {snap['fps']:.1f} FPS）。"
                        "请继续人工确认画面随游戏变化，并确认不是本工具/桌面。",
                    )
                    self._no_frame_logged = False
                    self._stale_logged = False
                    self._set_status(
                        f"已收到 {snap['frames']} 帧：请人工确认预览是游戏画面并随游戏变化（程序不会替你判定）。",
                        "warn",
                    )
        else:
            self._update_stats(snap)

        snap = session.snapshot()
        # -- “会话已创建但没有帧”与“断流”必须明确报告，不能伪装成功 -------------
        if snap["frames"] == 0:
            since = snap.get("since_start_s") or 0.0
            if since >= 3.0 and not self._no_frame_logged:
                self._no_frame_logged = True
                self._ui_log(
                    "warn",
                    f"WGC 会话已创建，但 {since:.1f} 秒内没有收到任何帧（不是捕获成功）。"
                    "请检查目标是否被最小化、是否被独占全屏/受保护内容阻挡、窗口是否已失效。",
                )
                self._set_status(
                    f"WGC 会话已创建，但 {since:.1f} 秒内未收到任何帧——尚未捕获成功，请查看日志。",
                    "warn",
                )
        elif snap.get("last_frame_age_s") is not None and snap["last_frame_age_s"] >= 2.0:
            if not self._stale_logged:
                self._stale_logged = True
                age = snap["last_frame_age_s"]
                self._ui_log(
                    "warn",
                    f"已超过 {age:.1f} 秒没有新帧（可能最小化、被遮挡、暂停渲染或窗口即将关闭）。"
                    "这不是捕获成功画面。",
                )
                self._set_status(f"已超过 {age:.1f} 秒没有新帧——请恢复游戏窗口或重新开始捕获。", "warn")

        # -- 目标身份/状态周期检查 -------------------------------------------
        if now - self._last_target_check >= 0.5 and self.active_target is not None:
            self._last_target_check = now
            target = self.active_target
            ok, message = wc.check_target_alive(target.hwnd, target.pid)
            if not ok:
                self._ui_log("err", f"目标存活检查失败：{message}")
                self._finish_capture(message, error=True)
                return
            try:
                minimized = wc.is_minimized(target.hwnd)
            except Exception:
                minimized = False
            if minimized:
                if not self._minimize_logged:
                    self._minimize_logged = True
                    self._ui_log("warn", "目标窗口在捕获过程中被最小化。WGC 可能停止给帧；请恢复窗口。")
                if not self._stale_logged:
                    self._set_status("目标窗口已最小化：WGC 可能停止给帧，请恢复游戏窗口。", "warn")
            elif self._minimize_logged:
                self._minimize_logged = False
                self._ui_log("info", "目标窗口已从最小化恢复。")
                if self._first_frame_logged and not self._stale_logged:
                    self._set_status("目标窗口已恢复；请继续人工确认预览内容。", "warn")

    def _on_tk_exception(self, exc_type, exc_value, exc_tb) -> None:
        tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        self.log.write("Tk 回调异常（完整 traceback）：\n" + tb)
        try:
            self._ui_log("err", f"界面回调异常：{exc_type.__name__}: {exc_value}（完整堆栈已写入日志）")
            if self.session is not None:
                self._finish_capture("界面回调异常", error=True)
        except Exception:
            self.log.write("处理 Tk 回调异常时再次异常：\n" + traceback.format_exc())

    def close(self) -> None:
        if self.closing:
            return
        self.closing = True
        self.log.write("=" * 100)
        self.log.write("关闭程序")
        try:
            self._disable_auto_click_immediately()
            if self.session is not None:
                self._finish_capture("关闭窗口", error=False)
        except Exception:
            self.log.write("关闭时停止捕获异常：\n" + traceback.format_exc())
        try:
            if self._tick_id is not None:
                self.root.after_cancel(self._tick_id)
        except Exception:
            pass
        self.log.write("程序退出。")
        self.log.close()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main() -> None:
    global _DPI_MODE
    _DPI_MODE = enable_dpi_awareness()
    root = tk.Tk()
    try:
        FishingApp(root)
    except Exception:
        tb = traceback.format_exc()
        # 尽量把启动异常显示出来并写日志。
        try:
            app_log = prepare_output_dirs() / "logs" / f"startup_error_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
            app_log.write_text(tb, encoding="utf-8")
        except Exception:
            pass
        try:
            messagebox.showerror("程序启动失败", tb[-3000:])
        finally:
            root.destroy()
        raise
    root.mainloop()


_DPI_MODE = "未知"
if __name__ == "__main__":
    main()
