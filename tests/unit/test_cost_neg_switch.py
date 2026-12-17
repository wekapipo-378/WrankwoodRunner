"""进 / 出负费时费用条记帧怎么切（2026-12-17，对照 CostBarRulerPlus 和欠费录屏）。

- 减号一变，这一张就按新速度（负费 = 回费速度减半）对条，不再等第二张。
- 切换落在两张画面之间时，"前几帧旧速度、后几帧新速度"每种分法都试；
  第 f 帧的减号管 f 到 f+1 这一步，所以上一张看清了旧减号，第一步一定按旧速度。
"""

from __future__ import annotations

import pytest

from tests.unit.test_clocks import (
    make_bar_strip,
    make_hud,
    make_sign_roi,
    make_tick,
    simulate_fp24_frames,
)
from wwr.clock.cost_bar_clock import CostBarClock

DT = 1 / 30


def _run(rate: float, schedule: list[tuple[int, float, bool]], step: int, speed_m: float):
    """按 ``step`` 帧一张喂画面，逐张核对帧号、警告、负费标记。"""
    states = simulate_fp24_frames(schedule)
    clock = CostBarClock(rate_percent=rate, require_hud=True)
    clock.start_battle()
    seq, t = 0, 1.0
    for f in range(0, len(states), step):
        w, cap, neg = states[f]
        seq += 1
        t += DT
        tick = make_tick(
            seq, t, bar_strip=make_bar_strip(w, cap_bright=cap), sign_roi=make_sign_roi(negative=neg)
        )
        snap = clock.on_tick(tick, make_hud(seq, t, running=True, speed_m=speed_m))
        assert snap.warn == "", f"frame {f}: {snap.warn}"
        assert snap.frame <= f <= snap.frame + snap.uncertainty, (
            f"frame {f}: got [{snap.frame}, {snap.frame + snap.uncertainty}]"
        )
        assert snap.neg_cost is neg, f"frame {f}: 负费标记没当张切过来"


@pytest.mark.parametrize("rate", [100.0, 80.0])
@pytest.mark.parametrize("enter", [31, 40, 47])
@pytest.mark.parametrize("length", [45, 61, 90])
def test_neg_switch_1x_every_frame(rate: float, enter: int, length: int) -> None:
    """1 倍速每帧一张：进出负费当张生效，帧号逐帧不差。"""
    _run(rate, [(enter, rate, False), (length, rate, True), (60, rate, False)], 1, 1.0)


@pytest.mark.parametrize("rate", [100.0, 80.0])
@pytest.mark.parametrize("enter", [31, 40, 47])
@pytest.mark.parametrize("length", [45, 61, 90])
def test_neg_switch_2x_between_captures(rate: float, enter: int, length: int) -> None:
    """2 倍速两帧一张：切换点落在两张画面之间也不差帧、不冻结。"""
    _run(rate, [(enter, rate, False), (length, rate, True), (60, rate, False)], 2, 2.0)


@pytest.mark.parametrize("enter", range(31, 61))
def test_neg_switch_every_phase_2x(enter: int) -> None:
    """进负费落在一圈里的每个位置（含两张中间）都不差帧。"""
    _run(100.0, [(enter, 100.0, False), (61, 100.0, True), (60, 100.0, False)], 2, 2.0)
