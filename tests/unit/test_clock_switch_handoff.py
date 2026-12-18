"""中途切记帧方式：旧钟接着记，在同一张图上交接，不丢帧（2026-12-17 手动打少 61 帧）。

一把标准 100% 回费的战斗喂 1900 张图（一张一帧），中途切换记帧方式，最后帧号必须是 1899。
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from tests.unit.test_clocks import (
    make_bar_strip,
    make_hud,
    make_sign_roi,
    make_tick,
    simulate_fp24_frames,
)
from wwr.domain.state import HudSnapshot, OcrSnapshot, RoiTick
from wwr.engine.clock_pump import HANDOFF_WAIT_WARN, ClockPump
from wwr.engine.event_bus import EventBus
from wwr.engine.state_store import BattleStateStore

N = 1900
STATES = simulate_fp24_frames([(N, 100.0, False)])
SIGN = make_sign_roi(negative=False)


class _Hud:
    def detect_tick(self, tick: RoiTick, start_screen: bool = False) -> HudSnapshot:
        return make_hud(tick.seq, tick.timespan_s, running=True, speed_m=1.0)


class _Stage:
    def is_start_screen(self, _bgr: Any) -> bool:
        return False


class _Ocr:
    def submit(self, *_a: Any, **_kw: Any) -> None:
        pass

    def latest(self) -> OcrSnapshot:
        return OcrSnapshot(seq=0)


def _pump(mode: str) -> ClockPump:
    pump = ClockPump(
        state_store=BattleStateStore(),
        event_bus=EventBus(),
        hud_detector=_Hud(),  # type: ignore[arg-type]
        stage_detector=_Stage(),  # type: ignore[arg-type]
        ocr_service=_Ocr(),  # type: ignore[arg-type]
        auto_discover_window=False,
    )
    pump.switch_clock(mode, arm_frame=0)  # type: ignore[arg-type]
    return pump


def _feed(pump: ClockPump, start: int, end: int, *, covered: bool = False) -> None:
    for idx in range(start, end):
        w, cap, _neg = STATES[idx]
        tick = make_tick(idx + 1, idx / 30.0, bar_strip=make_bar_strip(w, cap_bright=cap), sign_roi=SIGN)
        if covered:
            tick = dataclasses.replace(tick, cursor_on_bar=True)
        pump._process_tick(tick)


@pytest.mark.parametrize(
    ("first", "second"),
    [("cost_bar", "logic_icon"), ("logic_icon", "cost_bar"), ("cost_bar", "cost_bar")],
)
def test_switch_while_running_keeps_frame(first: str, second: str) -> None:
    """游戏走着、条看得清时切：不少 1 帧（以前每切一次少 1 帧）。"""
    pump = _pump(first)
    _feed(pump, 0, 900)
    pump.calibrate(mode=second)
    _feed(pump, 900, N)
    snap = pump.clock_snapshot()
    assert snap.source == second
    assert int(snap.frame) == N - 1


def test_switch_to_cost_bar_while_cursor_on_bar_keeps_frame() -> None:
    """切到费用条记帧时鼠标压着条 2 秒：旧钟接着记，移开后在同一张图上交接（以前少 61 帧）。"""
    pump = _pump("logic_icon")
    _feed(pump, 0, 900)
    pump.calibrate(mode="cost_bar")
    _feed(pump, 900, 960, covered=True)
    waiting = pump.clock_snapshot()
    assert waiting.source == "logic_icon"  # 条看不清：还没交接，旧钟接着数
    assert waiting.warn == HANDOFF_WAIT_WARN
    assert pump.clock_mode == "cost_bar"
    _feed(pump, 960, N)
    snap = pump.clock_snapshot()
    assert snap.source == "cost_bar"
    assert int(snap.frame) == N - 1


def test_switch_away_while_cost_bar_lost_keeps_frame() -> None:
    """费用条被鼠标压着（帧号停住等接回）时切到按键：等它接回再交接（以前少 60 帧）。"""
    pump = _pump("cost_bar")
    _feed(pump, 0, 900)
    _feed(pump, 900, 930, covered=True)
    pump.calibrate(mode="logic_icon")
    _feed(pump, 930, 960, covered=True)
    assert pump.clock_snapshot().source == "cost_bar"
    _feed(pump, 960, N)
    snap = pump.clock_snapshot()
    assert snap.source == "logic_icon"
    assert int(snap.frame) == N - 1


def test_handoff_calls_swap_callback_with_new_clock() -> None:
    """交接完成才回调（轴在跑时 Runtime 用它把新钟交给调度器）。"""
    pump = _pump("cost_bar")
    got: list[Any] = []
    pump.set_clock_swap_callback(got.append)
    _feed(pump, 0, 300)
    pump.calibrate(mode="logic_icon")
    assert got == []
    _feed(pump, 300, 301)
    assert got == [pump.clock]
    assert pump.clock.snapshot().source == "logic_icon"
