"""回费那两帧空条（0/30 暗帽、1/30 不暗）在各种状态下认得对（2026-12-17 1-7 实机）。

旧判法「条帽 − 底色 >= −6.5」只适合正常运行：子弹时间停住时 0/30 只有 −5，被当成 1/30，
报「走过头」；进出子弹时间那一张闪图条帽假亮，步进一按「继续」就被当成走了一帧、早停 1 帧。
现在：① 看条帽 ÷ 底色（整屏变暗是按比例的）；② 刚进出子弹时间、条宽 0 的张不拿来推帧号。

素材是两把实机的费用条无损原图（10×195，开局 10 圈回费前后几帧）+ 每张抓图的状态：
- ``replay_17_refill0of30.npz``：轴 ``1-7_refill_frame_test``，6 次都真停在 0/30
  （恢复运行后都先出 1 张暗帽）；旧代码 3 次报走过头、3 次早停 1 帧报成功。
- ``replay_17_refill1of30.npz``：轴 ``1-7_cap_1of30_test``，9 次快速过帧都真停在 1/30。
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pytest

from tests.unit.test_clocks import make_bar_strip, make_hud, make_sign_roi, make_tick
from wwr.clock import CostBarClock
from wwr.clock.cost_bar_clock import measure_bar_strip

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "cost_bar"
SAVED_PHASES = {28, 29, 0, 1, 2}  # RunRecorder 只存这几帧，和上一张一样的不存

# 0/30 那几次：旧代码记成「停住帧 + 1」，到恢复运行、真的走到 1/30 的那张为止
REFILL0_STOPS = ((30, 4367), (90, 4477), (150, 4649), (210, 4813), (270, 4985), (300, 5090))


def _load(name: str) -> dict[str, np.ndarray]:
    with np.load(FIXTURES / name) as d:
        return {k: d[k] for k in d.files}


def _truth_refill0(d: dict[str, np.ndarray]) -> np.ndarray:
    truth = d["frame"].copy()
    for stop, real_1of30 in REFILL0_STOPS:
        wrong = (d["frame"] == stop + 1) & (d["seq"] < real_1of30)
        assert wrong.any()
        truth[wrong] = stop
    return truth


def _replay(d: dict[str, np.ndarray]) -> list[int]:
    """从开局帧 S 起按抓图顺序喂给记帧；没存原图的张：同一段回费里沿用上一张，条在长就按宽度造一张。"""
    clock = CostBarClock(rate_percent=100.0, require_hud=True)
    clock.start_battle()
    sign = make_sign_roi(negative=False)
    last = None
    frames: list[int] = []
    for i, seq in enumerate(d["seq"]):
        si = int(d["strip_idx"][i])
        if si >= 0:
            strip = d["strips"][si]
            last = strip
        elif int(d["frame"][i]) % 30 in SAVED_PHASES and last is not None:
            strip = last
        else:
            strip = make_bar_strip(int(d["width"][i]), cap_bright=True)
        ts = float(d["ts"][i])
        run = int(d["running"][i])
        tick = dataclasses.replace(
            make_tick(int(seq), ts, bar_strip=strip, sign_roi=sign), cost_icon_white=255.0
        )
        hud = make_hud(
            int(seq),
            ts,
            running=None if run < 0 else bool(run),
            speed_m=float(d["speed"][i]),
            bullet=bool(d["bullet"][i] == 1),
        )
        frames.append(clock.on_tick(tick, hud).frame)
    return frames


@pytest.mark.parametrize(
    ("name", "truth_fn"),
    [
        ("replay_17_refill0of30.npz", _truth_refill0),
        ("replay_17_refill1of30.npz", lambda d: d["frame"]),
    ],
)
def test_real_replay_every_capture_exact(name, truth_fn):
    d = _load(name)
    truth = truth_fn(d)
    got = _replay(d)
    wrong = [(int(s), int(t), g) for s, t, g in zip(d["seq"], truth, got, strict=True) if g != t]
    assert wrong == []


def _real_strips() -> list[tuple[str, np.ndarray, bool]]:
    """两把里每张真实原图和它该有的亮暗（帧号按上面核对过的真值）。"""
    out = []
    for name, truth_fn in (
        ("replay_17_refill0of30.npz", _truth_refill0),
        ("replay_17_refill1of30.npz", lambda d: d["frame"]),
    ):
        d = _load(name)
        truth = truth_fn(d)
        for i, si in enumerate(d["strip_idx"]):
            if si < 0 or d["width"][i] != 0:
                continue
            out.append((f"{name}:{int(d['seq'][i])}", d["strips"][si], int(truth[i]) % 30 == 1))
    return out


def test_ratio_separates_0of30_and_1of30_in_every_state():
    """闪图（进出子弹时间那一张）除外，每张空条原图的亮暗都认对。"""
    flashes = {4362, 4443, 4469, 4644, 4781, 4807, 4979, 5060, 5085}  # 0/30 上的闪图
    wrong = []
    for label, strip, lit_expected in _real_strips():
        if int(label.rsplit(":", 1)[1]) in flashes and label.startswith("replay_17_refill0"):
            continue
        _w, lit, _diff = measure_bar_strip(strip, 255.0)
        if lit is not lit_expected:
            wrong.append(label)
    assert wrong == []


def test_bullet_flip_flash_does_not_advance_frame():
    """单看一张闪图会认成 1/30；刚进出子弹时间、条宽 0 时这张不拿来推帧号。"""
    d = _load("replay_17_refill0of30.npz")
    seqs = list(d["seq"])
    for seq in (4443, 4781, 5060):  # 进子弹时间、步进刚按「继续」的闪图
        strip = d["strips"][d["strip_idx"][seqs.index(seq)]]
        _w, lit, _diff = measure_bar_strip(strip, 255.0)
        assert lit is True  # 单看会假亮
    frames = _replay(d)
    for stop, seq in ((90, 4443), (210, 4781), (300, 5060)):
        assert frames[seqs.index(seq)] == stop
