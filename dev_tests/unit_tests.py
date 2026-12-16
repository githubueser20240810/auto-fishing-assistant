# -*- coding: utf-8 -*-
"""V8.0 正式版离线单元测试（不启动 WGC / Tk / 不发送真实点击）。

覆盖：
- 真实 2560×1600 样本检测（沿用阶段 B 结果）；
- 状态机：单帧不点、2 帧确认、每次鱼钩一次、清空保持、闪烁/长间隔不重复；
- 点击控制器：干跑、实际点击（假后端）、前台/光标跳过、失败自动关闭、启用时拒绝命中态；
- 识别线程：完整检测 CSV 含命中行与点击动作、max_score、停止；
- 静态边界：只按 HWND 捕获；SendInput 只在 win_input.py；无 SetCursorPos/mouse_event/pyautogui。
"""
from __future__ import annotations

import ast
import csv
import sys
import tempfile
import threading
import time
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
sys.path.insert(0, str(PROJECT))

from click_controller import ClickController  # noqa: E402
from fishing_state import (  # noqa: E402
    BiteStateMachine,
    CONFIRM_BITE,
    WAIT_FOR_BITE,
    WAIT_FOR_CLEAR,
)
from hook_detector import DEFAULT_HIT_THRESHOLD, DetectionResult, HookDetector, load_rgb_image  # noqa: E402
from recognition_runner import RecognitionRunner  # noqa: E402
from win_capture import FramePacket  # noqa: E402
from win_input import ClickResult, PreflightResult, cursor_in_rect  # noqa: E402

SAMPLES = HERE / "samples"
TEMPLATE = PROJECT / "assets" / "hook_template.png"

POS = {
    "pos_132652.jpg": (1242, 476, 82, 82),
    "pos_132702.jpg": (1265, 413, 82, 82),
}
NEG = ["neg_132102.jpg", "neg_132418.jpg", "neg_132603.jpg"]


def make_detector(threshold: float = DEFAULT_HIT_THRESHOLD) -> HookDetector:
    return HookDetector(TEMPLATE, hit_threshold=threshold)


def make_result(hit: bool = True, score: float = 0.95) -> DetectionResult:
    return DetectionResult(
        hit=hit,
        score=score,
        bbox=(1200, 500, 82, 82) if hit else None,
        scale=1.20 if hit else None,
        scale_height_factor=1.0,
        candidates=4,
        used_candidates=2,
        elapsed_ms=12.0,
        frame_width=2560,
        frame_height=1600,
        threshold=0.75,
    )


class Target:
    hwnd = 0x00123456
    pid = 1234
    title = "fake"
    process_name = "fake.exe"
    class_name = "Fake"


class FakeBackend:
    def __init__(self, preflight: PreflightResult | None = None, click: ClickResult | None = None):
        self.preflight_result = preflight or PreflightResult(
            ok=True,
            reason="前置检查通过",
            target_alive=True,
            target_minimized=False,
            foreground_ok=True,
            cursor_in_target=True,
            cursor=(1200, 800),
            foreground_hwnd=Target.hwnd,
            target_rect=(0, 0, 2560, 1600),
            cursor_window_hwnd=Target.hwnd,
            cursor_over_target=True,
        )
        self.click_result = click or ClickResult(
            success=True,
            error="",
            cursor_before=(1200, 800),
            cursor_after=(1200, 800),
            duration_ms=31.0,
            down_sent=True,
            up_sent=True,
            cursor_moved=False,
        )
        self.preflight_calls: list = []
        self.click_calls: list = []

    def preflight(self, target):
        self.preflight_calls.append(target)
        return self.preflight_result

    def click_left(self, target):
        self.click_calls.append(target)
        return self.click_result


# ------------------------------------------------------------------ tests
def test_detector_positives_and_negatives():
    det = make_detector()
    for name, expected in POS.items():
        rgb = load_rgb_image(SAMPLES / name)
        assert tuple(rgb.shape[:2]) == (1600, 2560), rgb.shape
        res = det.detect(rgb)
        print(
            f"  {name}: hit={res.hit} score={res.score:.4f} bbox={res.bbox} "
            f"scale={res.scale} cand={res.candidates}/{res.used_candidates} elapsed={res.elapsed_ms:.1f}ms"
        )
        assert res.hit and res.score >= 0.90, (name, res.score)
        assert res.bbox is not None
        for got, exp in zip(res.bbox, expected):
            assert abs(got - exp) <= 8, (name, res.bbox, expected)
    for name in NEG:
        rgb = load_rgb_image(SAMPLES / name)
        res = det.detect(rgb)
        print(
            f"  {name}: hit={res.hit} score={res.score:.4f} bbox={res.bbox} "
            f"scale={res.scale} cand={res.candidates}/{res.used_candidates} elapsed={res.elapsed_ms:.1f}ms"
        )
        assert not res.hit and res.score < 0.60, (name, res.score)


def test_threshold_rejects_positive_when_too_high():
    det = make_detector(threshold=0.995)
    rgb = load_rgb_image(SAMPLES / "pos_132702.jpg")
    res = det.detect(rgb)
    assert not res.hit and res.score < 0.995, res


def test_resized_frames():
    det = make_detector()
    for width, height in ((1920, 1200), (1280, 800), (1152, 720)):
        pos = cv2.resize(load_rgb_image(SAMPLES / "pos_132702.jpg"), (width, height), interpolation=cv2.INTER_AREA)
        neg = cv2.resize(load_rgb_image(SAMPLES / "neg_132418.jpg"), (width, height), interpolation=cv2.INTER_AREA)
        rp = det.detect(np.ascontiguousarray(pos))
        rn = det.detect(np.ascontiguousarray(neg))
        print(f"  {width}x{height}: pos hit={rp.hit} score={rp.score:.3f}; neg hit={rn.hit} score={rn.score:.3f}")
        assert rp.hit, (width, height, rp.score, rp.bbox)
        assert not rn.hit, (width, height, rn.score, rn.bbox)


def test_state_machine_single_click_per_bite():
    sm = BiteStateMachine(confirm_frames=2, clear_hold_s=0.45, max_confirm_gap_s=0.25)
    d = sm.on_result(0.00, True)
    assert d.state == CONFIRM_BITE and not d.request_click
    d = sm.on_result(0.03, True)
    assert d.request_click and d.state == WAIT_FOR_CLEAR and 29 <= d.confirm_ms <= 31
    # 图标持续存在：绝不重复请求
    for t in (0.06, 0.30, 0.60, 0.90, 1.00):
        d = sm.on_result(t, True)
        assert not d.request_click, t
    # 未命中 0.45s 后重新布防
    assert not sm.on_result(1.10, False).rearmed
    assert not sm.on_result(1.40, False).rearmed
    d = sm.on_result(1.56, False)
    assert d.rearmed and d.state == WAIT_FOR_BITE
    # 下一次鱼钩：再次只请求一次
    assert not sm.on_result(2.00, True).request_click
    d = sm.on_result(2.03, True)
    assert d.request_click
    assert not sm.on_result(2.06, True).request_click


def test_state_machine_single_frame_and_flicker():
    sm = BiteStateMachine(2, 0.45, 0.25)
    assert not sm.on_result(0.0, True).request_click
    assert not sm.on_result(0.03, False).request_click  # 单帧命中不点
    assert sm.state == WAIT_FOR_BITE
    assert not sm.on_result(0.10, True).request_click
    assert sm.on_result(0.13, True).request_click
    # 图标闪烁：短暂未命中后又命中，不得重新点击
    for t in (0.20, 0.40, 0.60, 0.80, 1.00):
        hit = t in (0.20, 0.40, 0.60, 0.80)
        d = sm.on_result(t, hit)
        assert not d.request_click, t
    # 未命中从 1.00 开始计时；连续未命中 0.45s 才重新布防
    assert not sm.on_result(1.10, False).rearmed
    assert not sm.on_result(1.40, False).rearmed
    d = sm.on_result(1.46, False)
    assert d.rearmed


def test_state_machine_gap_resets_confirmation():
    sm = BiteStateMachine(2, 0.45, 0.25)
    assert not sm.on_result(0.00, True).request_click
    # 间隔 0.30s > 0.25s：不确认，重新从 1 开始
    d = sm.on_result(0.30, True)
    assert not d.request_click and d.state == CONFIRM_BITE and d.confirm_count == 1
    d = sm.on_result(0.33, True)
    assert d.request_click and 29 <= d.confirm_ms <= 31


def test_state_machine_click_delay_and_abort():
    # 延迟点击：确认后不立即点，必须等够 click_delay_s 且期间持续命中
    sm = BiteStateMachine(2, 0.45, 0.25, click_delay_s=0.20)
    assert not sm.on_result(0.00, True).request_click
    d = sm.on_result(0.03, True)
    assert not d.request_click and d.state == "WAIT_TIMING"
    for t in (0.06, 0.10, 0.15, 0.19):
        d = sm.on_result(t, True)
        assert not d.request_click and d.state == "WAIT_TIMING", t
    d = sm.on_result(0.21, True)
    assert d.request_click and d.state == WAIT_FOR_CLEAR
    assert 205 <= d.confirm_ms <= 215, d.confirm_ms
    assert not sm.on_result(0.24, True).request_click  # 持续命中不重复
    for t in (0.30, 0.50, 0.80):
        sm.on_result(t, True)
    # 延迟期间图标消失：取消点击，不请求
    sm2 = BiteStateMachine(2, 0.45, 0.25, click_delay_s=0.20)
    sm2.on_result(0.00, True)
    assert sm2.on_result(0.03, True).state == "WAIT_TIMING"
    d = sm2.on_result(0.08, False)
    assert d.aborted and not d.request_click and d.state == WAIT_FOR_BITE
    assert d.abort_reason and "等待点击时机" in d.abort_reason
    # 下一次重新完整确认+延迟
    assert not sm2.on_result(0.20, True).request_click
    d = sm2.on_result(0.23, True)
    assert d.state == "WAIT_TIMING" and not d.request_click
    d = sm2.on_result(0.41, True)
    assert d.request_click and 205 <= d.confirm_ms <= 215, d.confirm_ms
    # 等待期间检测间隔超限：取消，不点击
    sm3 = BiteStateMachine(2, 0.45, 0.25, click_delay_s=0.20)
    sm3.on_result(0.00, True)
    sm3.on_result(0.03, True)
    d = sm3.on_result(0.40, True)
    assert d.aborted and not d.request_click
    assert sm3.state == WAIT_FOR_BITE


def test_controller_click_delay_and_abort():
    # 干跑：延迟到时机才 would_click，且前置检查只在触发时执行
    backend = FakeBackend()
    ctrl = ClickController(Target(), backend=backend, click_delay_s=0.20)
    result = make_result(True, 0.95)
    assert ctrl.on_detection(0.00, result) == []
    events = ctrl.on_detection(0.03, result)
    assert events == [], [e.kind for e in events]
    assert ctrl.snapshot().state == "WAIT_TIMING"
    for t in (0.06, 0.10, 0.15, 0.19):
        assert ctrl.on_detection(t, result) == []
    assert len(backend.preflight_calls) == 0
    events = ctrl.on_detection(0.21, result)
    assert [e.kind for e in events] == ["would_click"]
    assert events[0].details["click_delay_ms"] == 200.0
    assert 205 <= events[0].details["confirm_ms"] <= 215
    assert len(backend.preflight_calls) == 1 and not backend.click_calls
    # 启用后：到时机才点一次；等待期间不点
    backend2 = FakeBackend()
    ctrl2 = ClickController(Target(), backend=backend2, click_delay_s=0.20)
    ctrl2.set_enabled(True)
    ctrl2.on_detection(0.00, result)
    assert ctrl2.on_detection(0.03, result) == []
    for t in (0.10, 0.19):
        assert ctrl2.on_detection(t, result) == []
    assert not backend2.click_calls
    events = ctrl2.on_detection(0.21, result)
    assert [e.kind for e in events] == ["click"]
    assert len(backend2.click_calls) == 1
    assert ctrl2.on_detection(0.24, result) == []
    assert len(backend2.click_calls) == 1
    # 等待期图标消失：click_abort，不点击；状态回到等待
    backend3 = FakeBackend()
    ctrl3 = ClickController(Target(), backend=backend3, click_delay_s=0.20)
    ctrl3.set_enabled(True)
    ctrl3.on_detection(0.00, result)
    ctrl3.on_detection(0.03, result)
    events = ctrl3.on_detection(0.08, make_result(False, 0.30))
    assert [e.kind for e in events] == ["click_abort"], [e.kind for e in events]
    assert not backend3.click_calls and len(backend3.preflight_calls) == 0
    snap = ctrl3.snapshot()
    assert snap.abort_count == 1 and snap.state == WAIT_FOR_BITE


def test_controller_dry_run_once_per_bite():
    sm = BiteStateMachine(2, 0.45, 0.25)
    backend = FakeBackend()
    ctrl = ClickController(Target(), backend=backend)
    result = make_result(True, 0.95)
    events = []
    events += ctrl.on_detection(0.00, result)
    events += ctrl.on_detection(0.03, result)
    kinds = [e.kind for e in events]
    assert kinds == ["would_click"], kinds
    assert not backend.click_calls and len(backend.preflight_calls) == 1
    snap = ctrl.snapshot()
    assert snap.bite_events == 1 and snap.would_click_count == 1 and snap.click_count == 0
    assert snap.enabled is False and snap.state == WAIT_FOR_CLEAR
    # 持续命中不重复
    for t in (0.10, 0.40, 0.80):
        assert ctrl.on_detection(t, result) == []
    # 清空 + 重新布防
    events = []
    for t in (1.00, 1.20, 1.50):
        events += ctrl.on_detection(t, make_result(False, 0.30))
    assert any(e.kind == "rearmed" for e in events), [e.kind for e in events]
    events = []
    events += ctrl.on_detection(2.00, result)
    events += ctrl.on_detection(2.03, result)
    assert [e.kind for e in events] == ["would_click"]
    assert ctrl.snapshot().would_click_count == 2
    assert not backend.click_calls, "干跑绝不能调用 click_left"


def test_controller_enabled_click_once_and_rearm():
    backend = FakeBackend()
    ctrl = ClickController(Target(), backend=backend)
    ok, msg = ctrl.set_enabled(True)
    assert ok, msg
    result = make_result(True, 0.95)
    assert ctrl.on_detection(0.00, result) == []
    events = ctrl.on_detection(0.03, result)
    assert [e.kind for e in events] == ["click"], [e.kind for e in events]
    d = events[0].details
    assert d["confirm_frames"] == 2 and d["preflight_ok"] is True
    assert d["cursor"] == [1200, 800] and d["cursor_after"] == [1200, 800]
    assert d["cursor_moved"] is False
    assert len(backend.click_calls) == 1
    assert len(backend.preflight_calls) == 1
    # 图标持续存在：不再点击
    for t in (0.10, 0.40, 0.80):
        assert ctrl.on_detection(t, result) == []
    assert len(backend.click_calls) == 1
    snap = ctrl.snapshot()
    assert snap.click_count == 1 and snap.bite_events == 1
    assert snap.last_click_cursor == (1200, 800)
    # 清空 0.45s 后重新布防，第二次鱼钩再点一次
    for t in (1.00, 1.20, 1.50):
        ctrl.on_detection(t, make_result(False, 0.30))
    assert ctrl.on_detection(2.00, result) == []
    events = ctrl.on_detection(2.03, result)
    assert [e.kind for e in events] == ["click"]
    assert len(backend.click_calls) == 2
    assert ctrl.snapshot().click_count == 2


def test_controller_skip_when_not_foreground():
    bad = PreflightResult(
        ok=False, reason="游戏不在前台", target_alive=True, target_minimized=False,
        foreground_ok=False, cursor_in_target=True, cursor=(1200, 800),
        foreground_hwnd=0x9999, target_rect=(0, 0, 2560, 1600),
        cursor_window_hwnd=0x9999, cursor_over_target=False,
    )
    backend = FakeBackend(preflight=bad)
    ctrl = ClickController(Target(), backend=backend)
    assert ctrl.set_enabled(True)[0]
    result = make_result(True, 0.95)
    ctrl.on_detection(0.00, result)
    events = ctrl.on_detection(0.03, result)
    assert [e.kind for e in events] == ["click_skip"], [e.kind for e in events]
    assert "游戏不在前台" in events[0].details["reason"]
    assert not backend.click_calls
    # 同一鱼钩周期内不重试；即使下一帧前置检查恢复也不点
    backend.preflight_result = FakeBackend().preflight_result
    assert ctrl.on_detection(0.06, result) == []
    assert not backend.click_calls
    snap = ctrl.snapshot()
    assert snap.skip_count == 1 and snap.click_count == 0


def test_controller_click_failure_auto_disables():
    failed = ClickResult(
        success=False, error="左键按下未被系统接受：Win32错误 5: 拒绝访问",
        cursor_before=(1200, 800), cursor_after=(1200, 800), duration_ms=0.2,
        down_sent=False, up_sent=False, cursor_moved=False,
    )
    backend = FakeBackend(click=failed)
    ctrl = ClickController(Target(), backend=backend)
    assert ctrl.set_enabled(True)[0]
    result = make_result(True, 0.95)
    ctrl.on_detection(0.00, result)
    events = ctrl.on_detection(0.03, result)
    assert [e.kind for e in events] == ["click_fail"]
    assert events[0].details["auto_disabled"] is True
    snap = ctrl.snapshot()
    assert snap.fail_count == 1 and snap.enabled is False and snap.auto_disabled is True
    assert len(backend.click_calls) == 1
    # 自动关闭后，下一次鱼钩只干跑
    ctrl.on_detection(1.00, make_result(False, 0.3))
    ctrl.on_detection(1.50, make_result(False, 0.3))
    ctrl.on_detection(2.00, result)
    events = ctrl.on_detection(2.03, result)
    assert [e.kind for e in events] == ["would_click"]
    assert len(backend.click_calls) == 1


def test_controller_rejects_enable_while_hit_and_pause():
    backend = FakeBackend()
    ctrl = ClickController(Target(), backend=backend)
    result = make_result(True, 0.95)
    ctrl.on_detection(0.00, result)
    ok, msg = ctrl.set_enabled(True)
    assert not ok and "仍检测到" in msg
    events = ctrl.on_detection(0.03, result)
    assert [e.kind for e in events] == ["would_click"]
    assert not backend.click_calls
    # 清空/重新布防后可以启用
    for t in (1.00, 1.20, 1.50):
        ctrl.on_detection(t, make_result(False, 0.3))
    assert ctrl.set_enabled(True)[0]
    # 收到第一帧命中后取消（暂停）：第二帧不得点击
    ctrl.on_detection(2.00, result)
    ctrl.set_enabled(False)
    events = ctrl.on_detection(2.03, result)
    assert [e.kind for e in events] == ["would_click"]
    assert not backend.click_calls


def test_cursor_in_rect_helper():
    assert cursor_in_rect((100, 100), (0, 0, 200, 200))
    assert not cursor_in_rect((200, 100), (0, 0, 200, 200))
    assert not cursor_in_rect(None, (0, 0, 200, 200))


def test_win_input_readonly_checks():
    """只读检查：不发送点击/不移动鼠标。"""
    import win_input

    cur = win_input.get_cursor_pos()
    assert cur is None or (isinstance(cur, tuple) and len(cur) == 2 and all(isinstance(v, int) for v in cur))
    fg = win_input.get_foreground_root()
    assert fg is None or isinstance(fg, int)
    at = win_input.get_window_at_cursor_root()
    assert at is None or isinstance(at, int)
    pre = win_input.preflight_click(None)
    assert not pre.ok and "没有捕获目标" in pre.reason
    # 非目标对象：不得因缺少字段而崩溃。
    pre2 = win_input.preflight_click(object())
    assert not pre2.ok


# ------------------------------------------------------------ runner + CSV
class FakeSession:
    def __init__(self):
        self._lock = threading.Lock()
        self._packet = None
        self._seq = 0
        self.target = Target()

    def feed(self, rgb: np.ndarray) -> None:
        with self._lock:
            self._seq += 1
            self._packet = FramePacket(
                seq=self._seq,
                rgb=rgb,
                width=int(rgb.shape[1]),
                height=int(rgb.shape[0]),
                arrival_perf=time.perf_counter(),
                arrival_wall=time.time(),
                timespan_s=float(self._seq) * 0.033,
            )

    def latest(self):
        with self._lock:
            return self._packet


def test_runner_complete_csv_and_click():
    det = make_detector()
    session = FakeSession()
    backend = FakeBackend()
    controller = ClickController(Target(), backend=backend)
    controller.set_enabled(True)
    with tempfile.TemporaryDirectory() as td:
        csv_path = Path(td) / "recognition_test.csv"
        runner = RecognitionRunner(session, det, target_interval_ms=20.0, click_controller=controller, csv_path=csv_path)
        runner.start()
        neg = load_rgb_image(SAMPLES / "neg_132418.jpg")
        pos = load_rgb_image(SAMPLES / "pos_132702.jpg")
        try:
            end = time.time() + 0.45
            while time.time() < end:
                session.feed(neg)
                time.sleep(0.03)
            end = time.time() + 0.70
            while time.time() < end:
                session.feed(pos)
                time.sleep(0.03)
            end = time.time() + 0.55
            while time.time() < end:
                session.feed(neg)
                time.sleep(0.03)
            time.sleep(0.15)
            snap = runner.latest()
            events = runner.drain_events()
            kinds = [e.kind for e in events]
            print("  runner events:", kinds)
            assert snap is not None and snap.running
            assert "hit" in kinds and "clear" in kinds and "click" in kinds, kinds
            assert "error" not in kinds, kinds
            assert snap.max_score >= 0.90, snap.max_score
            assert snap.click is not None and snap.click.click_count == 1
            assert len(backend.click_calls) == 1
        finally:
            ok = runner.stop(timeout=2.0)
            assert ok
        rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
        assert rows, "no CSV rows"
        assert any(r["hit"] == "1" for r in rows), "CSV 没有命中行"
        hit_rows = [r for r in rows if r["hit"] == "1"]
        assert any(r["click_action"] == "click" for r in hit_rows), [(r["click_action"], r["score"]) for r in hit_rows]
        click_rows = [r for r in rows if r["click_action"] == "click"]
        assert len(click_rows) == 1, len(click_rows)
        assert float(click_rows[0]["confirm_ms"]) >= 0.0
        print(f"  CSV rows={len(rows)} hit_rows={len(hit_rows)} click_rows={len(click_rows)} max_score={max(float(r['score']) for r in rows):.4f}")


def test_win_click_backend_rechecks_before_send():
    """真实后端的发送前复核逻辑（用 mock 替换真正的 Win32 调用，不发送输入）。"""
    from unittest.mock import patch

    import win_input

    target = Target()
    ok_pre = PreflightResult(
        ok=True, reason="ok", target_alive=True, target_minimized=False,
        foreground_ok=True, cursor_in_target=True, cursor=(1200, 800),
        foreground_hwnd=Target.hwnd, target_rect=(0, 0, 2560, 1600),
        cursor_window_hwnd=Target.hwnd, cursor_over_target=True,
    )
    bad_pre = PreflightResult(
        ok=False, reason="游戏不在前台", target_alive=True, target_minimized=False,
        foreground_ok=False, cursor_in_target=True, cursor=(1200, 800),
        foreground_hwnd=0x9999, target_rect=(0, 0, 2560, 1600),
        cursor_window_hwnd=0x9999, cursor_over_target=False,
    )
    ok_click = ClickResult(
        success=True, error="", cursor_before=(1200, 800), cursor_after=(1200, 800),
        duration_ms=30.0, down_sent=True, up_sent=True, cursor_moved=False,
    )
    backend = win_input.WinClickBackend(hold_s=0.123)
    with patch.object(win_input, "preflight_click", return_value=ok_pre) as pre, \
            patch.object(win_input, "send_left_click", return_value=ok_click) as send:
        res = backend.click_left(target)
        assert res.success and send.call_count == 1 and pre.call_count == 1
        assert send.call_args.args[0] == 0.123, send.call_args
    with patch.object(win_input, "preflight_click", return_value=bad_pre) as pre, \
            patch.object(win_input, "send_left_click", return_value=ok_click) as send:
        res = backend.click_left(target)
        assert not res.success and send.call_count == 0 and pre.call_count == 1
        assert "复核" in res.error and "游戏不在前台" in res.error
    # 不调用 SetCursorPos/移动鼠标符号（源码层）
    src = (PROJECT / "win_input.py").read_text(encoding="utf-8")
    assert "SetCursorPos(" not in src
    assert "MOUSEEVENTF_MOVE =" not in src


def test_integrity_read_and_risk_eval():
    """本机完整性级别可读；UIPI 风险判断符合“目标更高才拦截”。"""
    import os

    import win_input
    from win_input import IntegrityInfo

    own = win_input.get_current_integrity()
    assert own.known and own.rid is not None and own.label, own
    same = win_input.get_process_integrity(os.getpid())
    assert same.known and same.rid == own.rid, (own, same)
    risk, note = win_input.evaluate_uipi(own, same)
    assert risk is False and "不会拦截" in note, note

    low = IntegrityInfo(0x1000, "Low")
    medium = IntegrityInfo(0x2000, "Medium")
    high = IntegrityInfo(0x3000, "High")
    denied = IntegrityInfo(None, "未知", "OpenProcess失败：Win32错误 5")
    assert win_input.evaluate_uipi(low, medium)[0] is True
    assert win_input.evaluate_uipi(medium, low)[0] is False
    assert win_input.evaluate_uipi(medium, high)[0] is True
    assert win_input.evaluate_uipi(high, high)[0] is False
    risk, note = win_input.evaluate_uipi(medium, denied)
    assert risk is True and "无法读取" in note
    risk, note = win_input.evaluate_uipi(high, denied)
    assert risk is False and "继续尝试" in note


def test_preflight_uipi_block():
    """目标权限更高时，preflight 必须拒绝（不能把 SendInput 返回成功当成送到）。"""
    from types import SimpleNamespace
    from unittest.mock import patch

    import win_input
    from win_input import IntegrityInfo

    class Target:
        hwnd = 0x00123456
        pid = 4321

    target = SimpleNamespace(hwnd=Target.hwnd, pid=Target.pid)
    own = IntegrityInfo(0x2000, "Medium")
    higher = IntegrityInfo(0x3000, "High")
    same = IntegrityInfo(0x2000, "Medium", pid=Target.pid)

    def run(own_info, target_info):
        with patch.object(win_input, "get_current_integrity", return_value=own_info), \
                patch.object(win_input, "get_process_integrity", return_value=target_info), \
                patch.object(win_input.wc, "check_target_alive", return_value=(True, "")), \
                patch.object(win_input.wc, "is_minimized", return_value=False), \
                patch.object(win_input, "get_foreground_root", return_value=Target.hwnd), \
                patch.object(win_input, "get_cursor_pos", return_value=(100, 100)), \
                patch.object(win_input.wc, "get_window_rect", return_value=(0, 0, 2000, 2000)), \
                patch.object(win_input, "get_window_at_cursor_root", return_value=Target.hwnd):
            return win_input.preflight_click(target)

    blocked = run(own, higher)
    assert not blocked.ok and blocked.uipi_risk
    assert "权限不匹配" in blocked.reason and "UIPI" in blocked.reason, blocked.reason
    assert blocked.self_integrity == "Medium" and blocked.target_integrity == "High"
    allowed = run(own, same)
    assert allowed.ok and not allowed.uipi_risk, (allowed.ok, allowed.reason)


def test_app_defaults_match_user_mechanism():
    """用户确认：看到黄色鱼钩单击即成功；默认不应等待，按住接近人手。"""
    import auto_fishing_v8_0 as app

    assert app.DEFAULT_CLICK_DELAY_MS == 0
    assert app.DEFAULT_CLICK_HOLD_MS == 100
    # 源码里必须有 UIPI 权限检查与管理员启动提示
    src = (PROJECT / "auto_fishing_v8_0.py").read_text(encoding="utf-8")
    assert "UIPI" in src and "启动自动钓鱼V8.0.bat" in src
    assert app.APP_TITLE.startswith("自动钓鱼助手 V8.0")
    assert "收杆参考（本轮）" in src
    assert "权限" in src
    assert "get_process_integrity" in (PROJECT / "win_input.py").read_text(encoding="utf-8")


def test_send_left_click_hold_and_flags():
    """验证按下/抬起之间按 hold_s 等待，且只发送 LEFTDOWN/LEFTUP（不发送真实输入）。"""
    from unittest.mock import patch

    import win_input

    with patch.object(win_input, "get_cursor_pos", return_value=(1200, 800)), \
            patch.object(win_input, "_send_mouse_flag", side_effect=[(True, 0), (True, 0)]) as send, \
            patch.object(win_input, "time") as fake_time:
        fake_time.perf_counter.return_value = 1.0
        res = win_input.send_left_click(hold_s=0.123)
    assert res.success and res.down_sent and res.up_sent
    assert send.call_count == 2
    assert send.call_args_list[0].args[0] == win_input.MOUSEEVENTF_LEFTDOWN
    assert send.call_args_list[1].args[0] == win_input.MOUSEEVENTF_LEFTUP
    fake_time.sleep.assert_called_once_with(0.123)
    assert res.cursor_before == (1200, 800) and res.cursor_after == (1200, 800)


def test_capture_and_input_static():
    win_src = (PROJECT / "win_capture.py").read_text(encoding="utf-8")
    tree = ast.parse(win_src)
    calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if name == "WindowsCapture":
                calls.append(node)
    assert calls, "no WindowsCapture call found"
    for call in calls:
        kws = {kw.arg for kw in call.keywords}
        assert "window_hwnd" in kws, kws
        assert "window_name" not in kws, kws
        assert kws <= {"window_hwnd", "cursor_capture", "draw_border"}, kws

    prod = [
        "auto_fishing_v8_0.py", "win_capture.py", "hook_detector.py", "recognition_runner.py",
        "fishing_state.py", "click_controller.py", "win_input.py",
    ]
    forbidden_everywhere = ["import pyautogui", "mouse_event(", "keybd_event(", "SetCursorPos(", ".click("]
    for name in prod:
        text = (PROJECT / name).read_text(encoding="utf-8")
        for needle in forbidden_everywhere:
            assert needle not in text, (name, needle)
        if name != "win_input.py":
            assert "SendInput(" not in text, (name, "SendInput outside win_input.py")
    input_text = (PROJECT / "win_input.py").read_text(encoding="utf-8")
    assert "SendInput(" in input_text
    assert "MOUSEEVENTF_MOVE =" not in input_text
    assert "MOUSEEVENTF_ABSOLUTE =" not in input_text
    assert "SetCursorPos" not in input_text or "SetCursorPos(" not in input_text
    # 确认输入结构大小与标志（不实际发送输入）
    import ctypes
    import win_input

    assert ctypes.sizeof(win_input.MOUSEINPUT) == 32
    assert ctypes.sizeof(win_input.INPUT) == 40
    assert win_input.MOUSEEVENTF_LEFTDOWN == 0x0002
    assert win_input.MOUSEEVENTF_LEFTUP == 0x0004
    assert not hasattr(win_input, "MOUSEEVENTF_MOVE")
    assert not hasattr(win_input, "MOUSEEVENTF_ABSOLUTE")
    pre = win_input.preflight_click(None)
    assert not pre.ok and "没有捕获目标" in pre.reason


def main() -> int:
    tests = [
        test_detector_positives_and_negatives,
        test_threshold_rejects_positive_when_too_high,
        test_resized_frames,
        test_state_machine_single_click_per_bite,
        test_state_machine_single_frame_and_flicker,
        test_state_machine_gap_resets_confirmation,
        test_state_machine_click_delay_and_abort,
        test_controller_click_delay_and_abort,
        test_controller_dry_run_once_per_bite,
        test_controller_enabled_click_once_and_rearm,
        test_controller_skip_when_not_foreground,
        test_controller_click_failure_auto_disables,
        test_controller_rejects_enable_while_hit_and_pause,
        test_cursor_in_rect_helper,
        test_win_input_readonly_checks,
        test_runner_complete_csv_and_click,
        test_win_click_backend_rechecks_before_send,
        test_integrity_read_and_risk_eval,
        test_preflight_uipi_block,
        test_app_defaults_match_user_mechanism,
        test_send_left_click_hold_and_flags,
        test_capture_and_input_static,
    ]
    failed = 0
    for fn in tests:
        print(f"RUN {fn.__name__}")
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback

            print(f"FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
            traceback.print_exc()
    print(f"RESULT {len(tests) - failed}/{len(tests)} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
