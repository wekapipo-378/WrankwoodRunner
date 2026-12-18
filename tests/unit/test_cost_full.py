"""费用满（条变灰、中间写 MAX）：费用条停住不动，混合主备要一直用按键记帧，花掉费用后接着数。

2026-12-13 实机 20261213_212444：条被当成空条，一进子弹时间就认成「刚开始回费」，
帧号从 2795 / 2994 跳回 2695，逐帧走全部失败。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from tests.unit.test_clocks import (
    make_bar_strip,
    make_hud,
    make_sign_roi,
    make_tick,
    simulate_fp24_frames,
)
from wwr.clock import CostBarClock, HybridClock
from wwr.clock.cost_bar_clock import is_cost_full_strip

# 实机 1920x1080 截图里条身 6 行的中位数，从 x=1800 起（MAX 那几个字和两边的光晕）
_MAX_GLYPHS = [
    147, 149, 151, 153, 156, 158, 161, 165, 209, 255, 255, 241, 243, 238, 206, 235,
    239, 243, 248, 255, 235, 183, 185, 206, 251, 254, 245, 241, 255, 255, 209, 181,
    181, 181, 181, 208, 254, 254, 255, 255, 250, 189, 170, 167, 161, 158, 155, 152,
    150, 149, 147,
]  # fmt: skip
_MAX_X0 = 84


def make_max_strip(*, ref: int = 75, dim: float = 1.0, text: bool = True) -> np.ndarray:
    """费用满的条；ref = 条左边底板的亮度（画面变暗 / 变亮时会变）。"""
    arr = np.full((10, 195), ref, dtype=np.float32)
    arr[2:8, 15:] = 146
    if text:
        arr[2:8, _MAX_X0 : _MAX_X0 + len(_MAX_GLYPHS)] = _MAX_GLYPHS
    return np.clip(arr * dim, 0, 255).astype(np.uint8)


@pytest.mark.parametrize("ref", [40, 75, 110])
@pytest.mark.parametrize("dim", [1.0, 0.6])
def test_max_strip_is_cost_full(ref: int, dim: float):
    assert is_cost_full_strip(make_max_strip(ref=ref, dim=dim), 255 * dim)


def test_max_strip_without_text_needs_icon_white():
    """字闪一下看不清时靠灰度比例认；图标白度读不到就不硬猜。"""
    assert is_cost_full_strip(make_max_strip(text=False), 255)
    assert not is_cost_full_strip(make_max_strip(text=False), None)


@pytest.mark.parametrize("white", [None, 255])
@pytest.mark.parametrize("cap", [False, True])
def test_normal_bar_is_never_cost_full(cap: bool, white: int | None):
    for width in range(0, 181):
        for track in (45, 68, 80):
            strip = make_bar_strip(width, cap_bright=cap, track=track)
            assert not is_cost_full_strip(strip, white), (width, track)


def _tick(clock, seq, t, strip, *, running=True, speed_m=1.0, bullet=False):
    return clock.on_tick(
        make_tick(seq, t, bar_strip=strip, sign_roi=make_sign_roi(negative=False)),
        make_hud(seq, t, running=running, speed_m=speed_m, bullet=bullet),
    )


def _run_until_full(clock):
    """从开局跑到第 59 帧。返回 (seq, t)。"""
    clock.start_battle()
    seq, t = 0, 1.0
    for w, cap, _ in simulate_fp24_frames([(60, 100.0, False)]):
        seq, t = seq + 1, t + 1 / 30
        snap = _tick(clock, seq, t, make_bar_strip(w, cap_bright=cap))
    assert snap.frame == 59
    return seq, t


def test_cost_bar_clock_freezes_and_warns_while_full():
    """费用条模式：费用满时帧号冻住并说明原因，不管画面怎么变都不许当成恢复。"""
    clock = CostBarClock(rate_percent=100.0, require_hud=True)
    seq, t = _run_until_full(clock)
    for ref in [75] * 10 + [110] * 10 + [40] * 10 + [75] * 10:
        seq, t = seq + 1, t + 1 / 30
        snap = _tick(clock, seq, t, make_max_strip(ref=ref))
        assert snap.frame == 59
        assert "费用已满" in snap.warn


def test_hybrid_stays_on_logic_through_bullet_time_then_continues():
    clock = HybridClock(rate_percent=100.0, require_hud=True)
    seq, t = _run_until_full(clock)
    real = 59.0

    def feed(n, *, ref=75, running=True, speed_m=2.0, bullet=False, dt=1 / 60):
        nonlocal seq, t, real
        for _ in range(n):
            seq, t = seq + 1, t + dt
            if running:
                real += dt * 30 * (0.2 if bullet else speed_m)
            snap = _tick(clock, seq, t, make_max_strip(ref=ref), running=running,
                         speed_m=speed_m, bullet=bullet)
            assert snap.source == "hybrid:logic", snap
            assert abs(snap.frame - real) <= 2, (snap.frame, real)

    feed(240)  # 2 倍速跑 4 秒
    feed(30, running=False)  # 暂停
    feed(30, ref=110, running=False, bullet=True, speed_m=1.0)  # 进子弹时间，底板亮度变了
    for _ in range(5):  # 逐帧走 5 次
        feed(10, ref=110, bullet=True, speed_m=1.0)
        feed(10, ref=110, running=False, bullet=True, speed_m=1.0)
    feed(20, ref=40, running=False)
    feed(120)

    # 花掉费用：条从第 1 帧重新开始回
    before = clock.snapshot().frame
    for i, (w, cap, _) in enumerate(simulate_fp24_frames([(30, 100.0, False)])[1:], start=1):
        seq, t = seq + 1, t + 1 / 30
        snap = _tick(clock, seq, t, make_bar_strip(w, cap_bright=cap))
        assert abs(snap.frame - (before + i)) <= 1, (i, before, snap.frame)
    assert snap.source == "hybrid:cost_bar"


def test_hybrid_leaving_battle_while_full_keeps_frame():
    """费用满着打完：离开战斗前 3 秒帧号不能往回跳（实机 4389 → 2730），满 3 秒才归零。"""
    clock = HybridClock(rate_percent=100.0, require_hud=True)
    seq, t = _run_until_full(clock)
    for _ in range(300):
        seq, t = seq + 1, t + 1 / 30
        last = _tick(clock, seq, t, make_max_strip())
    assert last.frame > 350
    left = False
    reset_at = None
    for i in range(150):  # HUD 消失（共 5 秒）
        seq, t = seq + 1, t + 1 / 30
        snap = clock.on_tick(
            make_tick(seq, t, bar_strip=make_bar_strip(0, occluded=True)),
            make_hud(seq, t, running=None, pause_drawn=False, speed_drawn=False),
        )
        left = left or not snap.in_battle
        if reset_at is None and snap.frame == 0:
            reset_at = i
        if reset_at is None:
            assert snap.frame >= last.frame, (snap.frame, snap.in_battle, i)
    assert left
    assert reset_at is not None, "离开战斗满 3 秒后帧号应归零"
    assert 85 <= reset_at <= 95, f"应约 3 秒归零，实际在第 {reset_at} tick"


def test_hybrid_keeps_count_when_reanchor_is_ambiguous():
    """重新锚定那张图不唯一（低回费空条会停好几帧）时，也必须接着按键记帧的帧号数。"""
    states = simulate_fp24_frames([(480, 50.0, True)])
    clock = HybridClock(rate_percent=50.0, neg_override=True, require_hud=True)
    clock.arm(0)
    prev = 0
    for idx, (w, cap, _) in enumerate(states):
        t = 1.0 + idx / 30
        hidden = 60 <= idx < 240  # 恢复时正好是空条，连着几帧一样宽
        strip = make_bar_strip(0, occluded=True) if hidden else make_bar_strip(w, cap_bright=cap)
        snap = clock.on_tick(
            make_tick(idx + 1, t, bar_strip=strip), make_hud(idx + 1, t, running=True)
        )
        if idx >= 10:
            assert snap.frame >= prev, (idx, prev, snap.frame)
        if idx >= 60:
            assert abs(snap.frame - idx) <= 3, (idx, snap.frame, snap.source)
        prev = snap.frame


def test_real_screenshots_tell_full_cost_from_normal_bar():
    """实机截图：只有 MAX 那张算费用满，空条 / 满条 / 选方向调暗的都不算。"""
    import cv2

    from wwr.platform.capture_bus import cost_icon_white

    folder = Path(__file__).resolve().parents[1] / "fixtures" / "cost_bar"
    strips = sorted(folder.glob("*_strip.png"))
    assert len(strips) >= 5
    for path in strips:
        strip = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        icon = cv2.imread(str(path).replace("_strip", "_icon"), cv2.IMREAD_GRAYSCALE)
        assert is_cost_full_strip(strip, cost_icon_white(icon)) == (path.name == "max_strip.png")
