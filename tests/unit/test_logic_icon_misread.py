"""按键记帧：子弹时间里倍速按钮没认出来的画面，不算退出子弹时间。

「>>>」没认出来时（speed_drawn=False）HUD 沿用上一次的 2X、bullet=False。2026-12-14 实测
误认 12 次全是这样，最长连着 7 张，超过 ``BULLET_EXIT_CONFIRM=3`` 就被当成真退出，
按 2 倍速多算了 4~6 帧；真退出 137 次第一张就认得出按钮。
"""

from __future__ import annotations

import pytest

from tests.unit.test_clocks import make_hud, make_tick
from wwr.clock import LogicIconClock
from wwr.clock.logic_icon_clock import BULLET_EXIT_UNDRAWN_MAX


def _feed(states: list[tuple[bool, bool, bool]]) -> list[int]:
    """每张 1/60 秒，喂一串 (在跑, 子弹时间, 认出倍速按钮)，2 倍速；返回每张之后的帧号。"""
    clock = LogicIconClock(auto_arm_from_bar=False)
    clock.arm(0)
    frames = []
    for i, (running, bullet, drawn) in enumerate(states, start=1):
        t = i / 60.0
        hud = make_hud(i, t, running=running, speed_m=2.0, bullet=bullet, speed_drawn=drawn)
        frames.append(clock.on_tick(make_tick(i, t), hud).frame)
    return frames


@pytest.mark.parametrize("glitch", [4, 7, BULLET_EXIT_UNDRAWN_MAX])
def test_undrawn_misread_inside_bullet_time_adds_nothing(glitch: int):
    total = 81
    want = _feed([(True, True, True)] * total)
    states = [
        (True, False, False) if 30 <= i < 30 + glitch else (True, True, True) for i in range(total)
    ]
    assert _feed(states) == want


def test_drawn_glitch_longer_than_confirm_still_counts_as_exit():
    """认出了按钮、连着 4 张以上：照旧当成真退出（规则只放过没认出按钮的张）。"""
    total = 81
    want = _feed([(True, True, True)] * total)
    states = [(True, False, True) if 30 <= i < 34 else (True, True, True) for i in range(total)]
    assert _feed(states)[-1] > want[-1]


def test_real_exit_with_undrawn_button_is_caught_up():
    """真的退出了、前面十几张按钮都没认出来：认定退出后把少算的补上，总帧数一帧不少。"""
    undrawn = BULLET_EXIT_UNDRAWN_MAX + 3
    frames = _feed(
        [(True, True, True)] * 51 + [(True, False, False)] * undrawn + [(True, False, True)] * 10
    )
    assert frames == sorted(frames)
    assert frames[50] == 5  # 50 张子弹时间 = 5 帧
    assert frames[-1] == 5 + undrawn + 10  # 之后每张 2 倍速 = 1 帧


def test_real_exit_drawn_first_image_unchanged():
    """真退出第一张就认得出按钮（实机几乎都这样）：和以前一样第 4 张起补齐。"""
    frames = _feed([(True, True, True)] * 51 + [(True, False, True)] * 20)
    assert frames[50] == 5
    assert frames[54] == 9
    assert frames[-1] == 25
