# -*- coding: utf-8 -*-
"""阶段 C 的识别/点击线程。

- 从捕获会话取最新帧，约 20 ms 循环做黄色鱼钩检测；
- 每次检测结果送入 ClickController：连续确认、前置检查、单次点击、清空重新布防；
- 点击请求由本线程直接触发（不经过 Tk 界面线程），因此 UI 保存/渲染不会延迟点击；
- 写完整识别 CSV（每个检测帧一行，包含命中行与点击动作）；
- 本模块自身不直接调用输入 API；实际 SendInput 在 win_input.py 中，由 ClickController 调用。
"""
from __future__ import annotations

import csv
import ctypes
import queue
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Optional

from click_controller import ClickController, ClickSnapshot
from hook_detector import DetectionResult, HookDetector
from win_capture import CaptureSession, FramePacket

DEFAULT_TARGET_INTERVAL_MS = 20.0

try:
    _winmm = ctypes.WinDLL("winmm")
    _winmm.timeBeginPeriod.argtypes = [ctypes.c_uint]
    _winmm.timeEndPeriod.argtypes = [ctypes.c_uint]
except Exception:  # pragma: no cover - 非 Windows
    _winmm = None


def _timer_begin() -> bool:
    """临时把定时器精度提高到 1 ms；默认 15.6 ms 会把 20 ms 循环拖到 ~31 ms。"""
    if _winmm is None:
        return False
    try:
        return bool(_winmm.timeBeginPeriod(1) == 0)
    except Exception:
        return False


def _timer_end() -> None:
    if _winmm is None:
        return
    try:
        _winmm.timeEndPeriod(1)
    except Exception:
        pass


CSV_HEADER = [
    "saved_at", "target_hwnd", "frame_seq", "score", "hit",
    "bbox_x", "bbox_y", "bbox_w", "bbox_h", "scale", "candidates",
    "single_detect_ms", "loop_ms", "threshold", "click_action", "confirm_ms",
]


@dataclass
class RecognitionSnapshot:
    running: bool
    frame_seq: int
    score: float
    hit: bool
    bbox: tuple[int, int, int, int] | None
    scale: float | None
    candidates: int
    elapsed_ms: float
    loop_ms: float
    detect_ms: float
    detections: int
    hits: int
    max_score: float
    threshold: float
    loop_interval_ms: float
    last_detect_wall: float | None
    error: str | None
    click: ClickSnapshot | None = None


@dataclass
class RecognitionEvent:
    kind: str  # hit / clear / error / would_click / click / click_skip / click_fail / rearmed
    packet: FramePacket | None
    result: DetectionResult | None
    wall_time: float
    details: dict | None = None
    error: str | None = None


class RecognitionRunner:
    def __init__(
        self,
        session: CaptureSession,
        detector: HookDetector,
        target_interval_ms: float = DEFAULT_TARGET_INTERVAL_MS,
        click_controller: ClickController | None = None,
        csv_path: str | Path | None = None,
    ):
        self.session = session
        self.detector = detector
        self.loop_interval_ms = float(target_interval_ms)
        self._interval_s = max(0.005, self.loop_interval_ms / 1000.0)
        self.click_controller = click_controller
        self._csv_path: Path | None = Path(csv_path) if csv_path is not None else None
        self._csv_fp = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._events: "queue.Queue[RecognitionEvent]" = queue.Queue(maxsize=200)
        self._snapshot: Optional[RecognitionSnapshot] = None
        self._detections = 0
        self._hits = 0
        self._max_score = 0.0
        self._timer_raised = False

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("识别线程已经启动")
        if self._csv_path is not None:
            self._csv_path.parent.mkdir(parents=True, exist_ok=True)
            fp = open(self._csv_path, "w", encoding="utf-8", newline="")
            writer = csv.writer(fp)
            writer.writerow(CSV_HEADER)
            fp.flush()
            self._csv_fp = fp
        self._timer_raised = _timer_begin()
        self._thread = threading.Thread(target=self._run, name="hook-recognition", daemon=True)
        try:
            self._thread.start()
        except Exception:
            self._thread = None
            self._close_csv()
            if self._timer_raised:
                _timer_end()
                self._timer_raised = False
            raise

    def stop(self, timeout: float = 2.0) -> bool:
        self._stop_event.set()
        thread = self._thread
        self._thread = None
        ok = True
        if thread is not None:
            thread.join(timeout=timeout)
            ok = not thread.is_alive()
        self._close_csv()
        if self._timer_raised:
            _timer_end()
            self._timer_raised = False
        return ok

    def set_click_enabled(self, enabled: bool) -> tuple[bool, str]:
        if self.click_controller is None:
            return False, "未启用点击控制器"
        return self.click_controller.set_enabled(enabled)

    def click_snapshot(self) -> ClickSnapshot | None:
        if self.click_controller is None:
            return None
        return self.click_controller.snapshot()

    def latest(self) -> Optional[RecognitionSnapshot]:
        with self._lock:
            return self._snapshot

    def drain_events(self) -> list[RecognitionEvent]:
        events: list[RecognitionEvent] = []
        while True:
            try:
                events.append(self._events.get_nowait())
            except queue.Empty:
                break
        return events

    def _close_csv(self) -> None:
        fp = self._csv_fp
        self._csv_fp = None
        if fp is not None:
            try:
                fp.flush()
                fp.close()
            except Exception:
                pass

    def _put_event(self, event: RecognitionEvent) -> None:
        try:
            self._events.put_nowait(event)
        except queue.Full:
            try:
                self._events.get_nowait()
            except queue.Empty:
                pass
            try:
                self._events.put_nowait(event)
            except queue.Full:
                pass

    def _write_csv_row(
        self,
        wall_time: float,
        packet_seq: int,
        result: DetectionResult,
        loop_ms: float,
        click_action: str,
        confirm_ms: str,
    ) -> None:
        fp = self._csv_fp
        if fp is None:
            return
        try:
            box = result.bbox or ("", "", "", "")
            target = self.session.target
            csv.writer(fp).writerow([
                time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(wall_time)) + f".{int(wall_time * 1000) % 1000:03d}",
                f"0x{target.hwnd:08X}",
                packet_seq,
                f"{result.score:.5f}",
                int(result.hit),
                box[0], box[1], box[2], box[3],
                "" if result.scale is None else f"{result.scale:.3f}",
                int(result.candidates),
                f"{result.elapsed_ms:.2f}",
                f"{loop_ms:.2f}",
                f"{result.threshold:.2f}",
                click_action,
                confirm_ms,
            ])
            fp.flush()
        except Exception:
            # 识别/点击不能因为日志 CSV 写失败而停止；错误写入 stderr 供排查。
            try:
                print("写识别 CSV 失败：\n" + traceback.format_exc(), flush=True)
            except Exception:
                pass

    def _publish(
        self,
        running: bool,
        frame_seq: int,
        score: float,
        hit: bool,
        bbox,
        scale,
        candidates: int,
        detect_ms: float,
        loop_ms: float,
        last_detect_wall: float | None,
        error: str | None,
    ) -> None:
        click_snap = self.click_snapshot()
        snap = RecognitionSnapshot(
            running=running,
            frame_seq=int(frame_seq),
            score=float(score),
            hit=bool(hit),
            bbox=tuple(bbox) if bbox else None,
            scale=float(scale) if scale is not None else None,
            candidates=int(candidates),
            elapsed_ms=float(detect_ms),
            loop_ms=float(loop_ms),
            detect_ms=float(detect_ms),
            detections=int(self._detections),
            hits=int(self._hits),
            max_score=float(self._max_score),
            threshold=float(self.detector.hit_threshold),
            loop_interval_ms=float(self.loop_interval_ms),
            last_detect_wall=last_detect_wall,
            error=error,
            click=click_snap,
        )
        with self._lock:
            self._snapshot = snap

    # -- worker ------------------------------------------------------------
    def _run(self) -> None:
        last_seq = 0
        last_loop_start: float | None = None
        prev_hit = False
        loop_gaps: deque[float] = deque(maxlen=240)
        detect_ms_history: deque[float] = deque(maxlen=240)
        last_score = 0.0
        last_hit = False
        last_bbox = None
        last_scale = None
        last_candidates = 0
        last_frame_seq = 0
        last_detect_wall: float | None = None
        last_error: str | None = None
        try:
            while not self._stop_event.is_set():
                loop_start = time.perf_counter()
                if last_loop_start is not None:
                    loop_gaps.append(loop_start - last_loop_start)
                last_loop_start = loop_start

                packet = self.session.latest()
                if packet is not None and packet.seq != last_seq:
                    last_seq = packet.seq
                    result = self.detector.detect(packet.rgb)
                    detect_now = time.perf_counter()
                    detect_wall = time.time()
                    detect_ms_history.append(result.elapsed_ms)
                    self._detections += 1
                    if result.score > self._max_score:
                        self._max_score = result.score
                    last_frame_seq = packet.seq
                    last_score = result.score
                    last_hit = result.hit
                    last_bbox = result.bbox
                    last_scale = result.scale
                    last_candidates = result.candidates
                    last_detect_wall = detect_wall

                    click_action = ""
                    confirm_ms = ""
                    click_events = []
                    if self.click_controller is not None:
                        click_events = self.click_controller.on_detection(detect_now, result, detect_wall)
                        for ce in click_events:
                            if ce.kind in ("would_click", "click", "click_skip", "click_fail", "click_abort"):
                                click_action = str(ce.details.get("action", ce.kind))
                                confirm_ms = f"{float(ce.details.get('confirm_ms', 0.0)):.2f}"

                    loop_ms = (median(loop_gaps) * 1000.0) if loop_gaps else 0.0
                    self._write_csv_row(detect_wall, packet.seq, result, loop_ms, click_action, confirm_ms)

                    if result.hit and not prev_hit:
                        self._hits += 1
                        self._put_event(RecognitionEvent("hit", packet, result, detect_wall))
                    elif prev_hit and not result.hit:
                        self._put_event(RecognitionEvent("clear", None, result, detect_wall))
                    prev_hit = result.hit

                    for ce in click_events:
                        self._put_event(
                            RecognitionEvent(
                                kind=ce.kind,
                                packet=packet if ce.kind in ("would_click", "click", "click_skip", "click_fail", "click_abort") else None,
                                result=result,
                                wall_time=ce.wall_time,
                                details=ce.details,
                            )
                        )

                loop_ms = (median(loop_gaps) * 1000.0) if loop_gaps else 0.0
                detect_ms = median(detect_ms_history) if detect_ms_history else 0.0
                self._publish(
                    running=True,
                    frame_seq=last_frame_seq,
                    score=last_score,
                    hit=last_hit,
                    bbox=last_bbox,
                    scale=last_scale,
                    candidates=last_candidates,
                    detect_ms=detect_ms,
                    loop_ms=loop_ms,
                    last_detect_wall=last_detect_wall,
                    error=last_error,
                )

                remaining = self._interval_s - (time.perf_counter() - loop_start)
                if remaining > 0:
                    self._stop_event.wait(remaining)
        except Exception as exc:  # noqa: BLE001
            tb = traceback.format_exc()
            last_error = f"{type(exc).__name__}: {exc}"
            self._publish(
                running=False,
                frame_seq=last_frame_seq,
                score=last_score,
                hit=last_hit,
                bbox=last_bbox,
                scale=last_scale,
                candidates=last_candidates,
                detect_ms=median(detect_ms_history) if detect_ms_history else 0.0,
                loop_ms=(median(loop_gaps) * 1000.0) if loop_gaps else 0.0,
                last_detect_wall=last_detect_wall,
                error=last_error,
            )
            self._put_event(RecognitionEvent("error", None, None, time.time(), error=tb))
        finally:
            try:
                self._close_csv()
            except Exception:
                pass
            snap = self.latest()
            if snap is not None and snap.running:
                self._publish(
                    running=False,
                    frame_seq=snap.frame_seq,
                    score=snap.score,
                    hit=snap.hit,
                    bbox=snap.bbox,
                    scale=snap.scale,
                    candidates=snap.candidates,
                    detect_ms=snap.detect_ms,
                    loop_ms=snap.loop_ms,
                    last_detect_wall=snap.last_detect_wall,
                    error=snap.error,
                )
