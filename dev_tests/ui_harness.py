# -*- coding: utf-8 -*-
"""V8.0 正式版 UI/识别/点击/权限检查测试脚手架（开发期，不随用户包发布）。

- 目标窗口是独立进程的 Synthetic Capture Target（不操作游戏）。
- 帧源是 samples 里的真实游戏帧，通过合成捕获送入；不是真实 WGC 验收。
- 点击后端使用 FakeBackend：只记录 preflight/click 调用，不发送真实 Win32 输入。
  因此这里验证的是 UI/状态机/单次点击逻辑，不是真实鼠标点击效果。

测试流程：
1. 会话 1：自动点击保持关闭 → 干跑；每个鱼钩记录 1 次 would_click，不调用点击后端。
2. 会话 2：显式勾选启用（askyesno=True）→ 每个鱼钩实际点击 1 次；持续命中不重复；
   清空后重新布防；点击后端共 2 次。
3. 会话 3：启用后运行中关闭窗口 → 关闭前禁用点击，日志记录停止捕获，不再有点击。
"""
from __future__ import annotations

import csv
import json
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import numpy as np
from PIL import Image, ImageGrab

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
sys.path.insert(0, str(PROJECT))

import auto_fishing_v8_0 as obs  # noqa: E402
import win_capture as wc  # noqa: E402
from win_input import ClickResult, PreflightResult  # noqa: E402

ART = HERE / "artifacts"
ART.mkdir(parents=True, exist_ok=True)
SAMPLES = HERE / "samples"
TARGET_TITLE = "Synthetic Capture Target (Test Only)"
RECORD: dict = {}
MB_CALLS: list[tuple] = []


def load_bgra(name: str) -> np.ndarray:
    im = Image.open(SAMPLES / name).convert("RGB")
    rgb = np.array(im, dtype=np.uint8)
    h, w = rgb.shape[:2]
    bgra = np.empty((h, w, 4), dtype=np.uint8)
    bgra[..., 0] = rgb[..., 2]
    bgra[..., 1] = rgb[..., 1]
    bgra[..., 2] = rgb[..., 0]
    bgra[..., 3] = 255
    return bgra


class FakeFrame:
    def __init__(self, bgra, width, height, timespan):
        self.frame_buffer = bgra
        self.width = width
        self.height = height
        self.timespan = timespan


class FakeControlCallback:
    def __init__(self, cap):
        self.cap = cap

    def stop(self):
        self.cap.stop_event.set()


class FakeControl:
    def __init__(self, cap):
        self.cap = cap

    def stop(self):
        self.cap.stop_event.set()
        t = self.cap.thread
        if t is not None:
            t.join(timeout=3.0)


class SampleCapture:
    """按时间顺序循环送真实帧样本；约 30 fps。"""

    def __init__(self, **kwargs):
        RECORD["fake_kwargs"] = kwargs
        self.frame_handler = None
        self.closed_handler = None
        self.stop_event = threading.Event()
        self.thread = None
        self._frames = {
            name: load_bgra(name)
            for name in (
                "neg_132418.jpg", "pos_132652.jpg", "neg_132603.jpg",
                "pos_132702.jpg", "neg_132102.jpg",
            )
        }

    def event(self, handler):
        if handler.__name__ == "on_frame_arrived":
            self.frame_handler = handler
        elif handler.__name__ == "on_closed":
            self.closed_handler = handler
        else:
            raise ValueError("bad handler")
        return handler

    def start_free_threaded(self):
        if self.frame_handler is None or self.closed_handler is None:
            raise RuntimeError("handlers missing")
        self.thread = threading.Thread(target=self._run, name="sample-capture", daemon=True)
        self.thread.start()
        return FakeControl(self)

    def _run(self):
        # (sample, duration_s) 与 V7.3 harness 相同；从 start_free_threaded 起算
        phases = [
            ("neg_132418.jpg", 1.2),
            ("pos_132652.jpg", 1.6),
            ("neg_132603.jpg", 1.1),
            ("pos_132702.jpg", 1.6),
            ("neg_132418.jpg", 1.2),
        ]
        total = sum(d for _, d in phases)
        t0 = time.perf_counter()
        i = 0
        while not self.stop_event.is_set():
            elapsed = (time.perf_counter() - t0) % total
            acc = 0.0
            name = phases[-1][0]
            for n, d in phases:
                if elapsed < acc + d:
                    name = n
                    break
                acc += d
            bgra = self._frames[name]
            h, w = bgra.shape[:2]
            frame = FakeFrame(bgra, w, h, i * 333_333)
            self.frame_handler(frame, FakeControlCallback(self))
            i += 1
            self.stop_event.wait(0.032)
        return


class FakeClickBackend:
    """替代 WinClickBackend：只记录调用，不发送真实输入。"""

    def __init__(self):
        self.preflight_calls: list = []
        self.click_calls: list = []
        self.preflight_result = PreflightResult(
            ok=True,
            reason="测试前置检查通过",
            target_alive=True,
            target_minimized=False,
            foreground_ok=True,
            cursor_in_target=True,
            cursor=(1280, 900),
            foreground_hwnd=0x12345678,
            target_rect=(0, 0, 2560, 1600),
            cursor_window_hwnd=0x12345678,
            cursor_over_target=True,
        )

    def preflight(self, target):
        self.preflight_calls.append(target)
        return self.preflight_result

    def click_left(self, target):
        self.click_calls.append(target)
        return ClickResult(
            success=True,
            error="",
            cursor_before=(1280, 900),
            cursor_after=(1280, 900),
            duration_ms=100.0,
            down_sent=True,
            up_sent=True,
            cursor_moved=False,
        )


def patch_messageboxes():
    import tkinter.messagebox as mb

    def showerror(*args, **kwargs):
        MB_CALLS.append(("showerror", args))
        print("MESSAGEBOX showerror:", args[:2], flush=True)
        return "ok"

    def showwarning(*args, **kwargs):
        MB_CALLS.append(("showwarning", args))
        print("MESSAGEBOX showwarning:", args[:2], flush=True)
        return "ok"

    def askyesno(*args, **kwargs):
        MB_CALLS.append(("askyesno", args))
        print("MESSAGEBOX askyesno:", args[:2], flush=True)
        return True

    mb.showerror = showerror
    mb.showwarning = showwarning
    mb.askyesno = askyesno
    obs.messagebox = mb


def start_target():
    proc = subprocess.Popen([sys.executable, str(HERE / "target_window.py")])
    target = None
    for _ in range(80):
        time.sleep(0.1)
        target = next((w for w in wc.list_windows() if w.title == TARGET_TITLE), None)
        if target is not None and target.pid == proc.pid and not target.minimized and target.visible:
            break
        target = None
    if target is None:
        proc.terminate()
        raise RuntimeError("synthetic target window did not appear")
    print("SYNTHETIC_TARGET", hex(target.hwnd), target.pid, flush=True)
    return proc, target


def stop_target(proc) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def select_target(app, target) -> None:
    app.refresh_windows()
    idx = next((i for i, w in enumerate(app.windows) if w.hwnd == target.hwnd), None)
    if idx is None:
        raise RuntimeError("synthetic target not listed by app")
    app.window_combo.current(idx)
    app.window_var.set(app.window_combo["values"][idx])
    app._apply_selection(app.windows[idx], force_log=True)
    print("APP_SELECTED", hex(app.selected_hwnd), app.status_var.get(), flush=True)


def screenshot(root, name: str) -> None:
    root.update_idletasks()
    root.update()
    hwnd = wc.get_own_root_hwnd(root)
    rect = wc.get_window_rect(hwnd)
    im = ImageGrab.grab(bbox=rect, all_screens=True)
    path = ART / name
    im.save(path)
    print(f"SCREENSHOT {path} rect={rect} size={im.size}", flush=True)


def run() -> int:
    wc.WindowsCapture = SampleCapture
    obs._DPI_MODE = obs.enable_dpi_awareness()
    import tkinter as tk

    patch_messageboxes()
    evidence_dir = ART / "v80_evidence"
    if evidence_dir.exists():
        shutil.rmtree(evidence_dir)
    proc = None
    try:
        proc, target = start_target()
        root = tk.Tk()
        app = obs.FishingApp(root)
        app.evidence_dir = evidence_dir
        app.evidence_dir.mkdir(parents=True, exist_ok=True)
        backend = FakeClickBackend()
        app._click_backend = backend
        root.attributes("-topmost", True)
        root.lift()
        root.update()
        select_target(app, target)
        observed: dict = {}

        def snapshot_click() -> dict:
            snap = app.recognition.click_snapshot() if app.recognition is not None else None
            if snap is None:
                return {}
            return {
                "enabled": bool(snap.enabled),
                "state": snap.state,
                "bite_events": snap.bite_events,
                "would_click_count": snap.would_click_count,
                "click_count": snap.click_count,
                "skip_count": snap.skip_count,
                "fail_count": snap.fail_count,
                "last_event": snap.last_event,
            }

        def start(tag=""):
            print(f"CALL start_capture {tag}", flush=True)
            app.start_capture()

        def enable_click():
            print("CALL enable_click", flush=True)
            app.click_var.set(True)
            app._on_click_toggle()

        def observe(tag):
            s = app.session
            r = app._recog_snapshot
            observed[tag] = {
                "session": s is not None,
                "recognition": app.recognition is not None,
                "recog_status": app.recog_status_var.get(),
                "recog_timing": app.recog_timing_var.get(),
                "hit": bool(r.hit) if r else None,
                "score": round(r.score, 4) if r else None,
                "bbox": r.bbox if r else None,
                "overlay_hit": bool(app._last_overlay.hit) if app._last_overlay else False,
                "has_photo": app.photo is not None,
                "start_state": str(app.start_btn["state"]),
                "stop_state": str(app.stop_btn["state"]),
                "save_state": str(app.save_btn["state"]),
                "click_check_state": str(app.click_check["state"]),
                "click_var": bool(app.click_var.get()),
                "delay_value": app.delay_var.get(),
                "hold_value": app.hold_var.get(),
                "delay_spin_state": str(app.delay_spin["state"]),
                "hold_spin_state": str(app.hold_spin["state"]),
                "uipi_risk": bool(app._uipi_risk),
                "uipi_note": app._uipi_note,
                "self_integrity": app._self_integrity.label if app._self_integrity else None,
                "target_integrity": app._target_integrity.label if app._target_integrity else None,
                "click_state": app.click_state_var.get(),
                "click_stats": app.click_stats_var.get(),
                "click": snapshot_click(),
                "preview_info": app.preview_info_var.get(),
                "status": app.status_var.get(),
                "hit_frames": len(list((app.evidence_dir).glob("hit_frame_*.json"))) if app.evidence_dir.exists() else 0,
            }
            print("OBSERVE", tag, observed[tag], flush=True)

        def stop_first():
            print("CALL stop_by_user first", flush=True)
            app.stop_by_user()
            observe("after_stop1")

        def start_second():
            print("CALL start_capture second", flush=True)
            app.start_capture()

        def observe_second_after_stop():
            app.stop_by_user()
            observe("after_stop2")

        def start_third():
            print("CALL start_capture third", flush=True)
            app.start_capture()

        def enable_third():
            print("CALL enable_click third", flush=True)
            app.click_var.set(True)
            app._on_click_toggle()

        def close_running():
            print("CALL close while running", flush=True)
            app.close()

        schedule = [
            # 会话 1：干跑（点击关闭）
            (600, lambda: start("first")),
            (1500, lambda: observe("s1_neg")),
            (2600, lambda: observe("s1_hit1")),
            (3000, lambda: observe("s1_hit1_hold")),
            (3100, lambda: screenshot(root, "ui_v80_dryrun_hit1.png")),
            (4000, lambda: observe("s1_neg_between")),
            (5200, lambda: observe("s1_hit2")),
            (5300, lambda: screenshot(root, "ui_v80_dryrun_hit2.png")),
            (6200, stop_first),
            # 会话 2：显式启用自动点击（FakeBackend）
            (6600, start_second),
            (7000, enable_click),
            (7500, lambda: observe("s2_neg")),
            (8600, lambda: observe("s2_hit1")),
            (9000, lambda: observe("s2_hit1_hold")),
            (9100, lambda: screenshot(root, "ui_v80_click_hit1.png")),
            (10500, lambda: observe("s2_neg_between")),
            (11500, lambda: observe("s2_hit2")),
            (11600, lambda: screenshot(root, "ui_v80_click_hit2.png")),
            (12500, observe_second_after_stop),
            # 会话 3：启用点击后运行中关闭窗口
            (12900, start_third),
            (13300, enable_third),
            (13900, close_running),
        ]
        for ms, fn in schedule:
            root.after(ms, fn)
        root.mainloop()
        print("MAINLOOP_ENDED", flush=True)

        with open(app.log.path, encoding="utf-8") as fh:
            log = fh.read()
        evidence_files = sorted(p.name for p in app.evidence_dir.glob("*"))
        hit_jsons = sorted(app.evidence_dir.glob("hit_frame_*.json"))
        hit_imgs = sorted(app.evidence_dir.glob("hit_frame_*.jpg"))
        detection_csvs = sorted(app.evidence_dir.glob("recognition_*.csv"))
        click_csvs = sorted(app.evidence_dir.glob("click_events_*.csv"))
        det_rows = []
        for cf in detection_csvs:
            with open(cf, encoding="utf-8", newline="") as fh:
                det_rows.extend(list(csv.DictReader(fh)))
        click_rows = []
        click_file_rows: list[list[dict]] = []
        for cf in click_csvs:
            with open(cf, encoding="utf-8", newline="") as fh:
                rows = list(csv.DictReader(fh))
                click_file_rows.append(rows)
                click_rows.extend(rows)
        print("CLICK_FILE_ROWS", [[r["event"] for r in rows] for rows in click_file_rows], flush=True)
        hit_meta = []
        for j in hit_jsons:
            data = json.loads(j.read_text(encoding="utf-8"))
            hit_meta.append({
                "reason": data.get("save_reason"),
                "mode": data.get("mode"),
                "image": data.get("image"),
                "click": data.get("click"),
                "hit": data.get("recognition", {}).get("hit"),
                "score": data.get("recognition", {}).get("score"),
                "bbox": data.get("recognition", {}).get("bbox"),
                "hwnd": data.get("capture", {}).get("requested_hwnd"),
            })
        print("EVIDENCE_FILES", evidence_files, flush=True)
        print("HIT_META", hit_meta, flush=True)
        print("DETECTION_CSV", [p.name for p in detection_csvs], "rows", len(det_rows), flush=True)
        print("CLICK_CSV", [p.name for p in click_csvs], "rows", len(click_rows), flush=True)
        print("MB_CALLS", [(x[0], x[1][0] if x[1] else "") for x in MB_CALLS], flush=True)

        would_events = [r for r in click_rows if r["event"] == "would_click"]
        click_events = [r for r in click_rows if r["event"] == "click"]
        rearm_events = [r for r in click_rows if r["event"] == "rearmed"]
        det_hits = [r for r in det_rows if r["hit"] == "1"]
        det_click = [r for r in det_rows if r["click_action"] == "click"]
        det_would = [r for r in det_rows if r["click_action"] == "would_click"]
        summaries = [ln for ln in log.splitlines() if "识别汇总：" in ln]

        s1_file, s2_file, s3_file = (click_file_rows + [[], [], []])[:3]
        s1_events = [r["event"] for r in s1_file]
        s2_events = [r["event"] for r in s2_file]
        s3_events = [r["event"] for r in s3_file]
        checks = {
            "selected_target": app.selected_hwnd == target.hwnd,
            "fake_hwnd_exact": RECORD.get("fake_kwargs", {}).get("window_hwnd") == target.hwnd,
            "fake_window_name_absent": "window_name" not in RECORD.get("fake_kwargs", {}),
            # 会话 1：干跑（点击关闭）
            "s1_click_disabled": observed["s1_hit1"]["click"]["enabled"] is False,
            "s1_click_var_off": observed["s1_hit1"]["click_var"] is False,
            "s1_click_check_normal": observed["s1_hit1"]["click_check_state"] == "normal",
            "timing_defaults": observed["s1_hit1"]["delay_value"] == "0"
            and observed["s1_hit1"]["hold_value"] == "100",
            "timing_locked_running": observed["s1_hit1"]["delay_spin_state"] == "disabled"
            and observed["s1_hit1"]["hold_spin_state"] == "disabled",
            "timing_unlocked_after_stop": observed["after_stop1"]["delay_spin_state"] == "normal"
            and observed["after_stop1"]["hold_spin_state"] == "normal",
            "permission_check_logged": "启动前权限检查" in log and "不会拦截" in log,
            "synthetic_uipi_not_risky": observed["s1_hit1"]["uipi_risk"] is False
            and "不会拦截" in observed["s1_hit1"]["uipi_note"],
            "synthetic_integrity_same": observed["s1_hit1"]["self_integrity"] is not None
            and observed["s1_hit1"]["self_integrity"] == observed["s1_hit1"]["target_integrity"],
            "permission_label_shown": "权限 " in observed["s1_hit1"]["click_stats"],
            "s1_hit1": observed["s1_hit1"]["hit"] is True,
            "s1_hit2": observed["s1_hit2"]["hit"] is True,
            "s1_neg_no_hit": observed["s1_neg"]["hit"] is False,
            "s1_neg_between_no_hit": observed["s1_neg_between"]["hit"] is False,
            "s1_hit1_overlay": observed["s1_hit1"]["overlay_hit"] is True,
            "s1_would_once_at_hit1": observed["s1_hit1"]["click"].get("would_click_count") == 1,
            "s1_no_repeat_while_hit": observed["s1_hit1_hold"]["click"].get("would_click_count") == 1,
            "s1_would_twice_by_hit2": observed["s1_hit2"]["click"].get("would_click_count") == 2,
            "s1_click_events_none": s1_events.count("click") == 0 and s1_events.count("would_click") == 2,
            "s1_no_click_fail_skip": s1_events.count("click_fail") == 0 and s1_events.count("click_skip") == 0,
            "s1_hit_frames_2": observed["s1_hit2"]["hit_frames"] >= 2,
            "s1_stopped": observed["after_stop1"]["session"] is False
            and observed["after_stop1"]["click_check_state"] == "disabled"
            and "已停止" in observed["after_stop1"]["click_state"],
            # 会话 2：显式启用后实际点击（假后端）
            "s2_click_enabled": observed["s2_hit1"]["click"]["enabled"] is True,
            "s2_enabled_after_toggle": observed["s2_neg"]["click_var"] is True,
            "s2_hit1": observed["s2_hit1"]["hit"] is True,
            "s2_hit2": observed["s2_hit2"]["hit"] is True,
            "s2_neg_no_hit": observed["s2_neg"]["hit"] is False,
            "s2_mid_no_hit": observed["s2_neg_between"]["hit"] is False,
            "s2_click_once_at_hit1": observed["s2_hit1"]["click"].get("click_count") == 1,
            "s2_no_repeat_while_hit": observed["s2_hit1_hold"]["click"].get("click_count") == 1,
            "s2_rearmed_before_hit2": observed["s2_neg_between"]["click"].get("state") == "WAIT_FOR_BITE",
            "s2_click_twice_by_hit2": observed["s2_hit2"]["click"].get("click_count") == 2,
            "s2_no_skip_fail": observed["s2_hit2"]["click"].get("skip_count") == 0
            and observed["s2_hit2"]["click"].get("fail_count") == 0,
            "s2_click_stats_text": "实际点击 2 次" in observed["s2_hit2"]["click_stats"]
            and "取消 0 次" in observed["s2_hit2"]["click_stats"],
            "s2_hit_frames_4": observed["s2_hit2"]["hit_frames"] >= 4,
            "s2_click_events_two": s2_events.count("click") == 2 and s2_events.count("would_click") == 0,
            "s2_stopped": observed["after_stop2"]["session"] is False
            and observed["after_stop2"]["click_check_state"] == "disabled"
            and "已停止" in observed["after_stop2"]["click_state"],
            # 会话 3：关闭前启用点击，但运行中关闭
            "s3_stopped": "停止捕获：关闭窗口" in log and observed["s2_hit2"]["session"] is True,
            # 证据 / 日志
            "hit_jpgs_4": len(hit_imgs) >= 4,
            "hit_json_true_all": len(hit_meta) >= 4 and all(m["hit"] is True for m in hit_meta),
            "hit_json_stage_c_mode": all(m["mode"] == "stage_c_single_click_state_machine" for m in hit_meta),
            "hit_json_jpeg": all(m["image"] and m["image"].get("format") == "jpeg" for m in hit_meta),
            "hit_json_has_click_snapshot": all(m["click"] is not None for m in hit_meta),
            "detection_csv_complete": len(det_rows) >= 100,
            "detection_csv_has_hits": len(det_hits) >= 4,
            "detection_csv_click_action": len(det_click) >= 2 and len(det_would) >= 2,
            "click_csv_would_2": len(would_events) == 2 and len([r for r in s1_file if r["event"] == "would_click"]) == 2,
            "click_csv_click_2": len(click_events) == 2 and len([r for r in s2_file if r["event"] == "click"]) == 2,
            "click_csv_rearm": len(rearm_events) >= 2 and s1_events.count("rearmed") >= 1 and s2_events.count("rearmed") >= 1,
            "click_events_confirm_2": all(int(r["confirm_frames"]) == 2 for r in click_events),
            "click_delay_applied": all(
                float(r["confirm_ms"]) < 150.0 and abs(float(r["click_delay_ms"])) < 0.01
                for r in (would_events + click_events)
            ),
            "click_abort_none": all(r["event"] != "click_abort" for r in click_rows),
            "click_hold_applied": all(float(r["click_duration_ms"]) >= 90.0 for r in click_events),
            "click_hold_logged": "按住=100 ms" in log,
            "click_delay_logged": "点击延迟=0 ms" in log,
            "click_events_position": all(r["cursor_x"] == "1280" and r["cursor_y"] == "900" for r in click_events),
            "click_events_no_move": all(r["cursor_moved"] == "0" for r in click_events),
            "click_events_input_sent": all(r["input_sent"] == "1" for r in click_events),
            "would_events_input_not_sent": all(r["input_sent"] == "0" for r in would_events),
            "click_csv_cursor_over_target": all(
                r["cursor_over_target"] == "1" for r in (would_events + click_events)
            ),
            "summary_max_score_fixed": len(summaries) >= 3 and any("最高 score=0.9" in s for s in summaries),
            "summary_no_wrong_max": not any("最高 score=0.35" in s or "最高 score=0.3804" in s for s in summaries),
            "click_summary_logged": log.count("点击汇总：") >= 3,
            "click_summary_uipi_clean": "UIPI风险=否" in log,
            "click_clear_summary_logged": log.count("收杆参考（本轮）：") >= 1,
            "stop_logged_twice": log.count("停止捕获：用户点击停止") >= 2,
            "close_while_running_logged": "停止捕获：关闭窗口" in log,
            "summaries_3": log.count("识别汇总：") >= 3,
            "no_error_mb": not any(x[0] in ("showerror",) for x in MB_CALLS),
            "user_confirmed_click": sum(1 for x in MB_CALLS if x[0] == "askyesno") >= 2,
        }
        # 后端只在会话 2 真正点击 2 次；会话 1 仅 preflight，会话 3 关闭前无触发。
        checks["backend_clicks_exactly_2"] = len(backend.click_calls) == 2
        checks["backend_preflight_4"] = len(backend.preflight_calls) == 4
        checks["s3_no_click_events"] = len(s3_events) == 0
        print("CHECKS", checks, flush=True)
        print("CLICK_CALLS", len(backend.click_calls), "PREFLIGHT_CALLS", len(backend.preflight_calls), flush=True)
        failed = [k for k, v in checks.items() if not v]
        if failed:
            print("FAILED_CHECKS", failed, flush=True)
        return 0 if all(checks.values()) else 2
    finally:
        if proc is not None:
            stop_target(proc)


def main() -> int:
    try:
        return run()
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
