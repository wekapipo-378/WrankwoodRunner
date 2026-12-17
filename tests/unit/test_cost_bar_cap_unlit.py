"""费用条清零那一帧的条帽亮暗（2026-12-16 OR-8 录屏 + 实机发现）。

游戏里条帽只有两档：两帧清零的第 1 帧暗（比轨道暗约 26），其余不暗（约 2）。旧门槛
``CAP_DARK=5`` 要「比轨道亮 5」才算不暗，永远过不了：第 11 次回费（31 帧那一圈）以后
每次清零只剩一帧、模型要它不暗，以前会判「匹配失败」冻结帧号，1 倍速下连错几张还会
重新起锚、永久丢帧。现在：① 门槛改到两档中间；② 亮暗对不上也不算匹配失败（保险）。
"""

from __future__ import annotations

import numpy as np
import pytest

from tests.unit.test_clocks import (
    make_bar_strip,
    make_hud,
    make_sign_roi,
    make_tick,
    simulate_fp24_frames,
)
from wwr.clock import CostBarClock
from wwr.clock.cost_bar_clock import measure_bar_strip

N_FRAMES = 800  # 跨过第 11 次回费（331 帧）后十几圈


@pytest.mark.parametrize(
    ("ticks_per_frame", "speed_m"),
    [
        (1, 2.0),  # 2 倍速：每帧大约抓到一张
        (2, 1.0),  # 1 倍速：每帧抓到两张
    ],
)
def test_cost_bar_clock_exact_when_cap_never_lit(ticks_per_frame: int, speed_m: float):
    """保险：条帽一直被读成暗（门槛不合适、画面异常）也不冻结帧号，最多慢 1 帧。"""
    states = simulate_fp24_frames([(N_FRAMES, 100.0, False)])
    clock = CostBarClock(rate_percent=100.0, require_hud=True)
    clock.arm(0)
    sign_pos = make_sign_roi(negative=False)
    dt = 1.0 / 60.0
    seq = 0
    wrong: list[tuple[int, int]] = []
    warned: list[int] = []
    for idx, (w, _cap, _neg) in enumerate(states):
        for _ in range(ticks_per_frame):
            seq += 1
            t = seq * dt
            snap = clock.on_tick(
                make_tick(seq, t, bar_strip=make_bar_strip(w, cap_bright=False), sign_roi=sign_pos),
                make_hud(seq, t, running=True, speed_m=speed_m),
            )
            if snap.warn:
                warned.append(idx)
            if w > 0:
                # 条长出来以后必须一帧不差
                if snap.frame != idx:
                    wrong.append((idx, snap.frame))
            elif not (idx - 1 <= snap.frame <= idx):
                # 0 宽：条帽不亮就分不出连着两帧 0 宽里的第二帧，最多慢 1 帧
                # （下一张条长出来就补回；要消掉得先把 CAP_DARK 调准）
                wrong.append((idx, snap.frame))
    assert warned == []
    assert wrong == []
    # 条帽亮暗值要记下来（clock.csv 的 cap_diff 列），以后用实机数据定 CAP_DARK
    assert isinstance(clock.snapshot().cap_diff, float)


# 2026-12-16 OR-8 实机（无损抓屏）量的条帽比轨道亮多少：没有「亮」，只有暗和不暗
REAL_CAP_DARK = -26  # 两帧清零的第 1 帧（运行时；暂停 / 子弹时间里整体亮约 12）
REAL_CAP_UNLIT = -2  # 两帧清零的第 2 帧、单帧清零、条在长时


def real_bar_strip(width: int, *, last_zero: bool, track: int = 80) -> np.ndarray:
    """按实测亮暗造条：清零最后一帧（模型里的 cap_bright）不暗，其余 0 宽帧暗。"""
    arr = np.full((10, 195), track, dtype=np.uint8)
    arr[:, 14] = 30
    if width == 0:
        arr[:, 12:14] = track + (REAL_CAP_UNLIT if last_zero else REAL_CAP_DARK)
    else:
        arr[:, 12:14] = track + REAL_CAP_UNLIT
        arr[2:8, 15 : 15 + min(180, width)] = 245
    arr.setflags(write=False)
    return arr


def test_real_cap_levels_measure_as_model_expects():
    _w, dark_is_lit, _d = measure_bar_strip(real_bar_strip(0, last_zero=False))
    _w, unlit_is_lit, _d = measure_bar_strip(real_bar_strip(0, last_zero=True))
    assert dark_is_lit is False
    assert unlit_is_lit is True


def _cap_strip(cap_diff: int, track: int = 80) -> np.ndarray:
    arr = np.full((10, 195), track, dtype=np.uint8)
    arr[:, 14] = 30
    arr[:, 12:14] = track + cap_diff
    arr.setflags(write=False)
    return arr


@pytest.mark.parametrize(
    ("state", "cap_diff", "not_dark"),
    [
        # 2026-12-16 OR-8 实机：暂停 / 子弹时间里条帽整体亮约 12，两档照样分得开
        ("运行-暗", -26, False),
        ("运行-不暗", -2, True),
        ("子弹运行-暗", -24, False),
        ("子弹运行-不暗", 10, True),
        ("子弹停住-暗", -12, False),  # 第 60 帧步进停下：门槛 −14 时被当成 61，误判过头
        ("子弹停住-不暗", 27, True),
        ("暂停-暗", -13, False),
        ("暂停-不暗", 21, True),
    ],
)
def test_cap_threshold_separates_every_ui_state(state: str, cap_diff: int, not_dark: bool):
    _w, lit, measured = measure_bar_strip(_cap_strip(cap_diff))
    assert round(measured) == cap_diff
    assert lit is not_dark, state


@pytest.mark.parametrize(
    ("ticks_per_frame", "speed_m"),
    [(1, 2.0), (2, 1.0)],
)
def test_cost_bar_clock_exact_on_every_zero_frame_with_real_caps(ticks_per_frame: int, speed_m: float):
    """门槛调准后，两帧清零的第 2 帧也认得出来，不再慢 1 帧。"""
    states = simulate_fp24_frames([(N_FRAMES, 100.0, False)])
    clock = CostBarClock(rate_percent=100.0, require_hud=True)
    clock.arm(0)
    sign_pos = make_sign_roi(negative=False)
    dt = 1.0 / 60.0
    seq = 0
    wrong: list[tuple[int, int, int]] = []
    for idx, (w, cap, _neg) in enumerate(states):
        for _ in range(ticks_per_frame):
            seq += 1
            t = seq * dt
            snap = clock.on_tick(
                make_tick(seq, t, bar_strip=real_bar_strip(w, last_zero=cap), sign_roi=sign_pos),
                make_hud(seq, t, running=True, speed_m=speed_m),
            )
            if idx > 0 and (snap.frame != idx or snap.uncertainty != 0 or snap.warn):
                wrong.append((idx, snap.frame, snap.uncertainty))
    assert wrong == []
