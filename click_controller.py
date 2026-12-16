# -*- coding: utf-8 -*-
"""阶段 C 点击控制器：把连续命中帧、单次点击、安全前置检查、清空重新布防串起来。

运行在识别线程中：点击请求不经过 Tk 界面线程，因此界面渲染/日志/存证不会
延迟点击；但所有 Win32 检查仍在发送前执行。

默认 enabled=False（只观察 + 干跑）：状态机照常跑，发出 would_click 事件，
绝不发送输入。只有用户在界面显式启用后才可能实际点击。
"""
from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

from fishing_state import (
    BiteStateMachine,
    DEFAULT_CLEAR_HOLD_S,
    DEFAULT_CONFIRM_FRAMES,
    DEFAULT_MAX_CONFIRM_GAP_S,
)
from hook_detector import DetectionResult
from win_capture import WindowInfo
from win_input import ClickResult, PreflightResult, WinClickBackend


@dataclass
class ClickEvent:
    kind: str  # would_click / click / click_skip / click_fail / rearmed
    details: dict[str, Any]
    wall_time: float


@dataclass
class ClickSnapshot:
    enabled: bool
    state: str
    confirm_count: int
    confirm_needed: int
    bite_events: int
    would_click_count: int
    click_count: int
    skip_count: int
    fail_count: int
    abort_count: int
    last_event: str | None
    last_detail: str | None
    last_click_wall: float | None
    last_click_cursor: tuple[int, int] | None
    last_latency_ms: float | None
    last_preflight_ready: bool | None
    last_skip_reason: str | None
    auto_disabled: bool

    def to_dict(self) -> dict:
        return asdict(self)


class ClickController:
    def __init__(
        self,
        target: WindowInfo,
        backend: Any | None = None,
        confirm_frames: int = DEFAULT_CONFIRM_FRAMES,
        clear_hold_s: float = DEFAULT_CLEAR_HOLD_S,
        max_confirm_gap_s: float = DEFAULT_MAX_CONFIRM_GAP_S,
        click_delay_s: float = 0.0,
    ):
        self.target = target
        self.backend = backend if backend is not None else WinClickBackend()
        self.click_delay_s = float(click_delay_s)
        self.sm = BiteStateMachine(
            confirm_frames=confirm_frames,
            clear_hold_s=clear_hold_s,
            max_confirm_gap_s=max_confirm_gap_s,
            click_delay_s=click_delay_s,
        )
        self._lock = threading.RLock()
        self._enabled = False
        self._last_detection_hit = False
        self._bite_events = 0
        self._would_click_count = 0
        self._click_count = 0
        self._skip_count = 0
        self._fail_count = 0
        self._abort_count = 0
        self._last_event: str | None = None
        self._last_detail: str | None = None
        self._last_click_wall: float | None = None
        self._last_click_cursor: tuple[int, int] | None = None
        self._last_latency_ms: float | None = None
        self._last_preflight_ready: bool | None = None
        self._last_skip_reason: str | None = None
        self._auto_disabled = False

    # ------------------------------------------------------------------
    def set_enabled(self, enabled: bool) -> tuple[bool, str]:
        """线程安全地与 UI 交互；启用时拒绝“图标当前仍在画面中”的时刻。"""
        with self._lock:
            if enabled:
                if self._last_detection_hit:
                    return False, "当前仍检测到黄色鱼钩（或正在确认）。请等图标消失、重新布防后再启用自动点击。"
                self._enabled = True
                self._auto_disabled = False
                return True, "自动点击已启用：仅当游戏在前台且鼠标位于游戏窗口内时才会发送单击。"
            self._enabled = False
            return True, "自动点击已关闭：观察与干跑继续，后续不会再发送点击。"

    def is_enabled(self) -> bool:
        with self._lock:
            return bool(self._enabled)

    def snapshot(self) -> ClickSnapshot:
        with self._lock:
            return ClickSnapshot(
                enabled=bool(self._enabled),
                state=self.sm.state,
                confirm_count=self.sm.confirm_count,
                confirm_needed=self.sm.confirm_frames,
                bite_events=self._bite_events,
                would_click_count=self._would_click_count,
                click_count=self._click_count,
                skip_count=self._skip_count,
                fail_count=self._fail_count,
                abort_count=self._abort_count,
                last_event=self._last_event,
                last_detail=self._last_detail,
                last_click_wall=self._last_click_wall,
                last_click_cursor=self._last_click_cursor,
                last_latency_ms=self._last_latency_ms,
                last_preflight_ready=self._last_preflight_ready,
                last_skip_reason=self._last_skip_reason,
                auto_disabled=self._auto_disabled,
            )

    def reset(self) -> None:
        with self._lock:
            self.sm.reset()
            self._last_detection_hit = False

    # ------------------------------------------------------------------
    def _safe_preflight(self) -> PreflightResult:
        try:
            pre = self.backend.preflight(self.target)
            if isinstance(pre, PreflightResult):
                return pre
            # 允许测试后端返回带同名属性的自定义对象。
            return PreflightResult(
                ok=bool(getattr(pre, "ok", False)),
                reason=str(getattr(pre, "reason", "")),
                target_alive=bool(getattr(pre, "target_alive", False)),
                target_minimized=bool(getattr(pre, "target_minimized", True)),
                foreground_ok=bool(getattr(pre, "foreground_ok", False)),
                cursor_in_target=bool(getattr(pre, "cursor_in_target", False)),
                cursor=getattr(pre, "cursor", None),
                foreground_hwnd=getattr(pre, "foreground_hwnd", None),
                target_rect=getattr(pre, "target_rect", None),
                cursor_window_hwnd=getattr(pre, "cursor_window_hwnd", None),
                cursor_over_target=bool(getattr(pre, "cursor_over_target", False)),
                uipi_risk=bool(getattr(pre, "uipi_risk", False)),
                self_integrity=getattr(pre, "self_integrity", None),
                target_integrity=getattr(pre, "target_integrity", None),
                integrity_note=str(getattr(pre, "integrity_note", "")),
            )
        except Exception as exc:  # noqa: BLE001
            return PreflightResult(
                ok=False,
                reason=f"前置检查异常：{type(exc).__name__}: {exc}",
                target_alive=False,
                target_minimized=True,
                foreground_ok=False,
                cursor_in_target=False,
                cursor=None,
                foreground_hwnd=None,
                target_rect=None,
            )

    def on_detection(self, now_perf: float, result: DetectionResult, wall_time: float | None = None) -> list[ClickEvent]:
        """在识别线程中调用；返回需交给 UI 记录的事件。"""
        wall_time = time.time() if wall_time is None else float(wall_time)
        events: list[ClickEvent] = []

        with self._lock:
            self._last_detection_hit = bool(result.hit)
            decision = self.sm.on_result(now_perf, result.hit)
            enabled_at_request = bool(self._enabled)

        if decision.rearmed:
            details = {
                "action": "rearmed",
                "state": decision.state,
                "enabled": enabled_at_request,
                "score": round(float(result.score), 4),
                "hit": bool(result.hit),
                "click_delay_ms": round(self.click_delay_s * 1000.0, 1),
            }
            with self._lock:
                self._last_event = "rearmed"
                self._last_detail = "图标稳定消失，已重新布防"
            events.append(ClickEvent("rearmed", details, wall_time))

        if decision.aborted:
            reason = decision.abort_reason or "等待点击时机期间图标消失，本次不点击"
            details = {
                "action": "click_abort",
                "state": decision.state,
                "enabled": enabled_at_request,
                "score": round(float(result.score), 4),
                "bbox": list(result.bbox) if result.bbox else None,
                "confirm_frames": int(decision.confirm_count),
                "confirm_needed": int(decision.confirm_needed),
                "click_delay_ms": round(self.click_delay_s * 1000.0, 1),
                "reason": reason,
                "input_sent": False,
            }
            with self._lock:
                self._abort_count += 1
                self._last_event = "click_abort"
                self._last_detail = reason
                self._last_preflight_ready = None
                self._last_skip_reason = reason
            events.append(ClickEvent("click_abort", details, wall_time))

        if not decision.request_click:
            return events

        with self._lock:
            self._bite_events += 1
            bite_index = self._bite_events
        confirm_ms = float(decision.confirm_ms or 0.0)
        details: dict[str, Any] = {
            "action": "click_request",
            "state": "CLICK_ONCE",
            "bite_index": bite_index,
            "enabled": enabled_at_request,
            "confirm_frames": int(decision.confirm_count),
            "confirm_needed": int(decision.confirm_needed),
            "confirm_ms": round(confirm_ms, 2),
            "click_delay_ms": round(self.click_delay_s * 1000.0, 1),
            "score": round(float(result.score), 4),
            "bbox": list(result.bbox) if result.bbox else None,
            "threshold": round(float(result.threshold), 4),
            "target_hwnd": f"0x{self.target.hwnd:08X}",
        }
        pre = self._safe_preflight()
        pre_dict = pre.to_dict()
        details["preflight"] = pre_dict
        details["preflight_ok"] = bool(pre.ok)
        details["preflight_reason"] = pre.reason
        details["cursor"] = list(pre.cursor) if pre.cursor is not None else None
        details["foreground_hwnd"] = f"0x{pre.foreground_hwnd:08X}" if pre.foreground_hwnd else None
        details["cursor_window_hwnd"] = (
            f"0x{pre.cursor_window_hwnd:08X}" if pre.cursor_window_hwnd else None
        )
        details["cursor_over_target"] = bool(pre.cursor_over_target)
        details["uipi_risk"] = bool(pre.uipi_risk)
        details["self_integrity"] = pre.self_integrity
        details["target_integrity"] = pre.target_integrity
        details["integrity_note"] = pre.integrity_note

        if not enabled_at_request:
            details["action"] = "would_click"
            details["input_sent"] = False
            details["reason"] = (
                "自动点击关闭（干跑）；前置条件满足"
                if pre.ok
                else f"自动点击关闭（干跑）；实际启用时会跳过：{pre.reason}"
            )
            with self._lock:
                self._would_click_count += 1
                self._last_event = "would_click"
                self._last_detail = details["reason"]
                self._last_preflight_ready = bool(pre.ok)
                self._last_latency_ms = round(confirm_ms, 2)
                if not pre.ok:
                    self._last_skip_reason = pre.reason
            events.append(ClickEvent("would_click", details, wall_time))
            return events

        # 点击前再确认一次“未被关闭”：用户在 preflight 期间取消勾选也必须生效。
        with self._lock:
            still_enabled = self._enabled
        if not still_enabled:
            details["action"] = "click_skip"
            details["input_sent"] = False
            details["reason"] = "自动点击在发送前被关闭/暂停"
            with self._lock:
                self._skip_count += 1
                self._last_event = "click_skip"
                self._last_detail = details["reason"]
                self._last_preflight_ready = bool(pre.ok)
                self._last_latency_ms = round(confirm_ms, 2)
                self._last_skip_reason = details["reason"]
            events.append(ClickEvent("click_skip", details, wall_time))
            return events

        if not pre.ok:
            details["action"] = "click_skip"
            details["input_sent"] = False
            details["reason"] = pre.reason
            with self._lock:
                self._skip_count += 1
                self._last_event = "click_skip"
                self._last_detail = details["reason"]
                self._last_preflight_ready = False
                self._last_latency_ms = round(confirm_ms, 2)
                self._last_skip_reason = details["reason"]
            events.append(ClickEvent("click_skip", details, wall_time))
            return events

        # 实际点击。backend.click_left 内会再次做前置检查，再发送左键按下/抬起。
        try:
            cr = self.backend.click_left(self.target)
            if not isinstance(cr, ClickResult):
                cr = ClickResult(
                    success=bool(getattr(cr, "success", False)),
                    error=str(getattr(cr, "error", "")),
                    cursor_before=getattr(cr, "cursor_before", None),
                    cursor_after=getattr(cr, "cursor_after", None),
                    duration_ms=float(getattr(cr, "duration_ms", 0.0)),
                    down_sent=bool(getattr(cr, "down_sent", False)),
                    up_sent=bool(getattr(cr, "up_sent", False)),
                    cursor_moved=bool(getattr(cr, "cursor_moved", False)),
                )
        except Exception as exc:  # noqa: BLE001
            cr = ClickResult(
                success=False,
                error=f"点击调用异常：{type(exc).__name__}: {exc}",
                cursor_before=pre.cursor,
                cursor_after=None,
                duration_ms=0.0,
                down_sent=False,
                up_sent=False,
                cursor_moved=False,
            )
        details["click_result"] = cr.to_dict()
        details["cursor_after"] = list(cr.cursor_after) if cr.cursor_after is not None else None
        details["click_duration_ms"] = round(float(cr.duration_ms), 2)
        details["cursor_moved"] = bool(cr.cursor_moved)
        details["input_sent"] = bool(cr.down_sent)
        total_latency = confirm_ms + float(cr.duration_ms)
        details["latency_ms"] = round(total_latency, 2)

        if cr.success:
            details["action"] = "click"
            details["reason"] = (
                "已发送一次左键（当前鼠标位置）"
                + ("；注意：光标在点击期间发生了变化" if cr.cursor_moved else "")
            )
            with self._lock:
                self._click_count += 1
                self._last_event = "click"
                self._last_detail = details["reason"]
                self._last_click_wall = wall_time
                self._last_click_cursor = cr.cursor_before
                self._last_latency_ms = round(total_latency, 2)
                self._last_preflight_ready = True
            events.append(ClickEvent("click", details, wall_time))
            return events

        # 失败：记录并自动关闭自动点击，避免在同一故障下继续尝试。
        details["action"] = "click_fail"
        details["reason"] = cr.error or "SendInput 未成功"
        details["auto_disabled"] = True
        with self._lock:
            self._fail_count += 1
            self._enabled = False
            self._auto_disabled = True
            self._last_event = "click_fail"
            self._last_detail = details["reason"]
            self._last_click_wall = wall_time
            self._last_latency_ms = round(total_latency, 2)
            self._last_skip_reason = details["reason"]
        events.append(ClickEvent("click_fail", details, wall_time))
        return events
