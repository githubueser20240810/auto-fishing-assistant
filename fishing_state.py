# -*- coding: utf-8 -*-
"""阶段 C 的纯状态机：从“命中帧序列”决定何时请求一次点击。

不涉及 Win32、线程或真实点击，便于离线测试。

状态：
- WAIT_FOR_BITE：等待首次命中；
- CONFIRM_BITE：已看到命中，等待连续确认帧；
- WAIT_TIMING：已确认，处于“识别到鱼钩后再等待 click_delay_s 才点击”的
  时机等待期；这期间必须持续命中，任何未命中/中断都会取消点击；
- WAIT_FOR_CLEAR：已请求一次点击（无论实际/干跑/跳过），必须等图标
  稳定消失 clear_hold_s 后才会重新布防；期间绝不再次请求。

约束：
- 每次图标事件最多请求一次点击；
- 连续命中帧之间超过 max_confirm_gap_s 则确认重新开始/取消等待；
- 连续未命中达到 clear_hold_s 才 REARM；
- 中间短暂未命中不会让状态重新布防，避免同一鱼钩重复点击；
- 延长等待时间后，点击发生在图标持续可见期间；若图标在等待期消失则取消
  本次点击（不发送输入），状态回到等待下一次鱼钩。
"""
from __future__ import annotations

from dataclasses import dataclass

WAIT_FOR_BITE = "WAIT_FOR_BITE"
CONFIRM_BITE = "CONFIRM_BITE"
WAIT_TIMING = "WAIT_TIMING"
WAIT_FOR_CLEAR = "WAIT_FOR_CLEAR"

DEFAULT_CONFIRM_FRAMES = 2
DEFAULT_CLEAR_HOLD_S = 0.45
DEFAULT_MAX_CONFIRM_GAP_S = 0.25
DEFAULT_CLICK_DELAY_S = 0.0


@dataclass
class StateDecision:
    state: str
    request_click: bool
    rearmed: bool
    confirm_count: int
    confirm_needed: int
    confirm_ms: float | None = None
    aborted: bool = False
    abort_reason: str | None = None


class BiteStateMachine:
    def __init__(
        self,
        confirm_frames: int = DEFAULT_CONFIRM_FRAMES,
        clear_hold_s: float = DEFAULT_CLEAR_HOLD_S,
        max_confirm_gap_s: float = DEFAULT_MAX_CONFIRM_GAP_S,
        click_delay_s: float = DEFAULT_CLICK_DELAY_S,
    ):
        if confirm_frames < 1:
            raise ValueError("confirm_frames 必须 >= 1")
        if click_delay_s < 0:
            raise ValueError("click_delay_s 必须 >= 0")
        self.confirm_frames = int(confirm_frames)
        self.clear_hold_s = float(clear_hold_s)
        self.max_confirm_gap_s = float(max_confirm_gap_s)
        self.click_delay_s = float(click_delay_s)
        self.reset()

    def reset(self) -> None:
        self.state = WAIT_FOR_BITE
        self.confirm_count = 0
        self.last_hit_perf: float | None = None
        self.first_hit_perf: float | None = None
        self.clear_since_perf: float | None = None
        self.last_confirm_ms: float | None = None
        self.last_hit: bool | None = None

    def _decision(
        self,
        request_click: bool = False,
        rearmed: bool = False,
        confirm_ms: float | None = None,
        aborted: bool = False,
        abort_reason: str | None = None,
    ) -> StateDecision:
        return StateDecision(
            state=self.state,
            request_click=request_click,
            rearmed=rearmed,
            confirm_count=self.confirm_count,
            confirm_needed=self.confirm_frames,
            confirm_ms=confirm_ms,
            aborted=aborted,
            abort_reason=abort_reason,
        )

    def _reset_to_wait(self) -> None:
        self.state = WAIT_FOR_BITE
        self.confirm_count = 0
        self.last_hit_perf = None
        self.first_hit_perf = None
        self.clear_since_perf = None

    def _elapsed_ms(self, now_perf: float) -> float:
        first = self.first_hit_perf if self.first_hit_perf is not None else now_perf
        return max(0.0, (now_perf - first) * 1000.0)

    def on_result(self, now_perf: float, hit: bool) -> StateDecision:
        self.last_hit = bool(hit)

        if self.state == WAIT_FOR_BITE:
            if not hit:
                self._reset_to_wait()
                return self._decision()
            self.confirm_count = 1
            self.last_hit_perf = now_perf
            self.first_hit_perf = now_perf
            if self.confirm_count >= self.confirm_frames:
                if self.click_delay_s > 0.0:
                    # 已确认，但还没到“鱼钩出现后等待 X ms”的点击时机。
                    self.state = WAIT_TIMING
                    return self._decision()
                confirm_ms = 0.0
                self.last_confirm_ms = confirm_ms
                self.state = WAIT_FOR_CLEAR
                self.clear_since_perf = None
                return self._decision(request_click=True, confirm_ms=confirm_ms)
            self.state = CONFIRM_BITE
            return self._decision()

        if self.state == CONFIRM_BITE:
            if not hit:
                self._reset_to_wait()
                return self._decision()
            # 检测循环卡顿/长时间间隔后，不把两次相隔很远的 hits 当作连续确认。
            if self.last_hit_perf is not None and (now_perf - self.last_hit_perf) > self.max_confirm_gap_s:
                self.confirm_count = 1
                self.first_hit_perf = now_perf
                self.last_hit_perf = now_perf
                return self._decision()
            self.confirm_count += 1
            self.last_hit_perf = now_perf
            if self.confirm_count >= self.confirm_frames:
                if self.click_delay_s > 0.0 and (now_perf - (self.first_hit_perf if self.first_hit_perf is not None else now_perf)) < self.click_delay_s:
                    self.state = WAIT_TIMING
                    return self._decision()
                confirm_ms = self._elapsed_ms(now_perf)
                self.last_confirm_ms = confirm_ms
                self.state = WAIT_FOR_CLEAR
                self.clear_since_perf = None
                return self._decision(request_click=True, confirm_ms=confirm_ms)
            return self._decision()

        if self.state == WAIT_TIMING:
            if not hit:
                self._reset_to_wait()
                return self._decision(aborted=True, abort_reason="鱼钩在等待点击时机期间消失/检测中断，本次不点击")
            if self.last_hit_perf is not None and (now_perf - self.last_hit_perf) > self.max_confirm_gap_s:
                self._reset_to_wait()
                return self._decision(aborted=True, abort_reason="等待点击时机期间检测中断超过最大间隔，本次不点击")
            self.last_hit_perf = now_perf
            if (now_perf - (self.first_hit_perf if self.first_hit_perf is not None else now_perf)) >= self.click_delay_s:
                confirm_ms = self._elapsed_ms(now_perf)
                self.last_confirm_ms = confirm_ms
                self.state = WAIT_FOR_CLEAR
                self.clear_since_perf = None
                return self._decision(request_click=True, confirm_ms=confirm_ms)
            return self._decision()

        # WAIT_FOR_CLEAR
        if hit:
            self.clear_since_perf = None
            return self._decision()
        if self.clear_since_perf is None:
            self.clear_since_perf = now_perf
            return self._decision()
        if (now_perf - self.clear_since_perf) >= self.clear_hold_s:
            self._reset_to_wait()
            return self._decision(rearmed=True)
        return self._decision()

    def clear_elapsed(self, now_perf: float) -> float:
        if self.clear_since_perf is None:
            return 0.0
        return max(0.0, now_perf - self.clear_since_perf)
