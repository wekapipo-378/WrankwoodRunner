"""费用条跟丢后怎么接回来（2026-12-17）。

以前连错 3 张就「重新起锚」：只按条长定相位、帧号接着旧的数，可能差几帧而且之后不再报警
（1-7 录屏第 52 秒敌人走过条后面，帧号快了 4 帧）。现在：

- 跟丢期间帧号停在最后一次对上的地方，同时按暂停键 / 倍速键 / 子弹时间和时间累计
  游戏可能走了几帧；重新看清条时只在这个范围里找条长对得上的位置。
- 只有一处 → 接着数；不止一处 → 「帧号不可靠」，执行器停手。
- 鼠标压在费用条上那几张直接不看（参考 CostBarRulerPlus）。
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from typing import Any

import pytest

from tests.unit.test_clocks import (
    make_bar_strip,
    make_hud,
    make_sign_roi,
    make_tick,
    simulate_fp24_frames,
)
from wwr.clock.cost_bar_clock import CostBarClock
from wwr.domain.geometry import ViewportGeometry
from wwr.platform.capture_bus import cursor_on_bar

DT = 1 / 30


def _tick(clock: CostBarClock, seq: int, t: float, state, *, occluded: bool = False,
          cursor: bool | None = None, running: bool | None = True, speed_m: float = 1.0,
          bullet: bool = False):
    w, cap, _neg = state
    strip = make_bar_strip(0, occluded=True) if occluded else make_bar_strip(w, cap_bright=cap)
    tick = make_tick(seq, t, bar_strip=strip, sign_roi=make_sign_roi(negative=False))
    if cursor is not None:
        tick = replace(tick, cursor_on_bar=cursor)
    return clock.on_tick(tick, make_hud(seq, t, running=running, speed_m=speed_m, bullet=bullet))


def _started(n: int) -> tuple[CostBarClock, list]:
    clock = CostBarClock(rate_percent=100.0, require_hud=True)
    clock.start_battle()
    return clock, simulate_fp24_frames([(n, 100.0, False)])


@pytest.mark.parametrize(("speed_m", "hidden"), [(1.0, 90), (2.0, 150), (1.0, 300)])
def test_long_occlusion_while_running_relocks_exactly(speed_m: float, hidden: int) -> None:
    """挡住超过一圈（30 帧）也能接上：匀速跑时按时间算帧数，误差远小于一圈。"""
    step = 1 if speed_m == 1.0 else 2  # 2 倍速：每张画面游戏走 2 帧
    n = 700 + hidden
    clock, states = _started(n + 10)
    seq, t = 0, 1.0
    for f in range(0, n, step):
        seq += 1
        t += DT
        hide = 300 <= f < 300 + hidden
        snap = _tick(clock, seq, t, states[f], occluded=hide, speed_m=speed_m)
        assert not snap.frame_unreliable
        if hide:
            assert snap.frame <= 300 and snap.warn
        else:
            assert snap.frame == f, f"frame {f}: {snap.frame} {snap.warn}"
            assert snap.warn == ""


def test_occlusion_while_paused_keeps_frame() -> None:
    """暂停时被挡多久都行：游戏没走，帧号不变。"""
    clock, states = _started(400)
    seq, t = 0, 1.0
    for f in range(200):
        seq += 1
        t += DT
        _tick(clock, seq, t, states[f])
    # 第 200 帧按暂停：先看见暂停图标、条没被挡，停稳后再被挡 5 秒
    for _ in range(15):
        seq += 1
        t += DT
        _tick(clock, seq, t, states[199], running=False)
    for _ in range(150):
        seq += 1
        t += DT
        snap = _tick(clock, seq, t, states[199], occluded=True, running=False)
        assert snap.frame == 199
    for f in range(200, 400):
        seq += 1
        t += DT
        snap = _tick(clock, seq, t, states[f])
        assert snap.frame == f and snap.warn == "" and not snap.frame_unreliable


def test_long_occlusion_in_bullet_time_is_unreliable() -> None:
    """子弹时间走多慢不固定：挡太久范围超过一圈，接不回来 → 帧号不可靠，一直挂着。"""
    clock, states = _started(600)
    seq, t = 0, 1.0
    for f in range(200):
        seq += 1
        t += DT
        _tick(clock, seq, t, states[f])
    f = 200
    for _ in range(90):  # 3 秒子弹时间，游戏实际每 3 张画面走 1 帧
        seq += 1
        t += DT
        _tick(clock, seq, t, states[f], occluded=True, bullet=True)
        if seq % 3 == 0:
            f += 1
    seq += 1
    t += DT
    snap = _tick(clock, seq, t, states[f], bullet=True)
    assert snap.frame_unreliable and snap.warn.startswith("帧号不可靠")
    for g in range(f + 1, f + 100):
        seq += 1
        t += DT
        snap = _tick(clock, seq, t, states[g])
        assert snap.frame_unreliable and snap.warn.startswith("帧号不可靠")


def test_short_occlusion_in_bullet_time_relocks() -> None:
    """子弹时间里只挡一小会：范围不到一圈，照样接上。"""
    clock, states = _started(400)
    seq, t = 0, 1.0
    for f in range(200):
        seq += 1
        t += DT
        _tick(clock, seq, t, states[f])
    f = 200
    for _ in range(12):
        seq += 1
        t += DT
        _tick(clock, seq, t, states[f], occluded=True, bullet=True)
        if seq % 3 == 0:
            f += 1
    seq += 1
    t += DT
    snap = _tick(clock, seq, t, states[f], bullet=True)
    assert snap.frame == f and snap.warn == "" and not snap.frame_unreliable


def test_cursor_on_bar_ticks_are_skipped() -> None:
    """鼠标压在条上：那几张条宽是错的（白色箭头被量进去），不拿来核对。"""
    clock, states = _started(400)
    seq, t = 0, 1.0
    for f in range(400):
        seq += 1
        t += DT
        on_bar = 150 <= f < 170
        w, cap, neg = states[f]
        state = (min(180, w + 9), cap, neg) if on_bar else states[f]
        snap = _tick(clock, seq, t, state, cursor=on_bar)
        if on_bar:
            assert snap.frame <= 150 and "鼠标" in snap.warn
        else:
            assert snap.frame == f and snap.warn == ""


@pytest.mark.parametrize(
    ("pos", "expect"),
    [
        ((1800, 812), True),   # 箭头尖在条上
        ((1760, 780), True),   # 箭头尖在条上方，箭身压到条
        ((1800, 972), False),  # 进子弹点 (15/16, 9/10)
        ((1500, 812), False),  # 条左边
        (None, None),
    ],
)
def test_cursor_on_bar_geometry(pos, expect) -> None:
    geom = ViewportGeometry.from_16_9(1920, 1080)
    assert cursor_on_bar(pos, geom) is expect


def test_scheduler_stops_when_frame_unreliable(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.test_scheduler import FakeProjector, _make_wired_scheduler
    from wwr.domain.axis import AxisAction, AxisDocument, AxisSettings

    monkeypatch.setattr("wwr.engine.primitives.hybrid_sleep", lambda _s: None)
    monkeypatch.setattr("wwr.engine.scheduler.hybrid_sleep", lambda _s: None)
    doc = AxisDocument(
        settings=AxisSettings(end_pause=True),
        actions=[AxisAction(id="sk_late", frame=500, kind="skill", unit="桃金娘", pos="D4")],
    )
    proj = FakeProjector({"D4": ((3, 3), (0.50, 0.50), (0.52, 0.50))})
    sched, store, bus, clk, _touch, _inp, _prim = _make_wired_scheduler(
        doc, frame=300, projector=proj
    )
    clk.set_state(running=True, store=store)

    def _lose() -> None:
        time.sleep(0.03)
        snap = clk.set_state(frame=310, in_battle=True, running=True)
        clk._snap = replace(snap, frame_unreliable=True, warn="帧号不可靠：测试")
        hud: Any = store.hud()
        store.update_tick(hud, clk._snap)

    th = threading.Thread(target=_lose, daemon=True)
    th.start()
    sched.run(start_frame=300)
    th.join(timeout=2.0)

    assert sched.exit_reason == "frame_unreliable"
    assert any(
        ev.kind == "auto_stop" and ev.data.get("reason") == "frame_unreliable"
        for ev in bus.recent(50)
    )
