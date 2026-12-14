"""手动暂停 / 继续 / F5：用一个「按键过一会儿才生效」的假游戏，照着实机的毛病测。"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from waa.domain.axis import AxisAction, AxisDocument, AxisSettings
from waa.domain.state import ClockSnapshot, HudSnapshot
from waa.engine.event_bus import EventBus
from waa.engine.primitives import VK_ESCAPE, ActionPrimitives
from waa.engine.runtime import WaaRuntime
from waa.engine.scheduler import AxisScheduler
from waa.engine.state_store import BattleStateStore

KEY_DELAY_S = 0.07  # 实机 Esc 从按下到游戏停住约 65~80 毫秒


class FakeGame:
    """每 1/60 秒走 1 帧并上报画面；Esc 按下后过 KEY_DELAY_S 才切换暂停 / 运行。"""

    def __init__(self, store: BattleStateStore, *, frame: int = 100, running: bool = True) -> None:
        self.store = store
        self.frame = frame
        self.running = running
        self.esc_count = 0
        self._seq = 1
        self._toggles: list[float] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._publish()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def press_esc(self) -> None:
        """人或程序按 Esc / 空格，效果一样。"""
        with self._lock:
            self._toggles.append(time.perf_counter() + KEY_DELAY_S)

    def snapshot(self) -> ClockSnapshot:
        return self.store.clock()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)

    def _publish(self) -> None:
        self._seq += 1
        now = time.perf_counter()
        self.store.update_tick(
            HudSnapshot(
                pkt_seq=self._seq, sample_ts=now, running=self.running, pause_drawn=True,
                speed_m=1.0, bullet=False, speed_drawn=True,
            ),
            ClockSnapshot(
                pkt_seq=self._seq, sample_ts=now, frame=self.frame, in_battle=True, armed=True,
                running=self.running, speed_m=1.0, bullet=False, source="fake",
            ),
        )

    def _loop(self) -> None:
        while not self._stop.wait(1 / 60):
            with self._lock:
                now = time.perf_counter()
                due = [t for t in self._toggles if t <= now]
                self._toggles = [t for t in self._toggles if t > now]
            if len(due) % 2:
                self.running = not self.running
            elif self.running:
                self.frame += 1
            self._publish()


class FakeKeys:
    def __init__(self) -> None:
        self.game: FakeGame | None = None

    def key_down(self, vk: int) -> None:
        if vk == VK_ESCAPE and self.game is not None:
            self.game.esc_count += 1
            self.game.press_esc()

    def key_up(self, vk: int) -> None:
        pass

    def set_cursor(self, x: int, y: int) -> None:
        pass


class FakeTouch:
    def __getattr__(self, _name: str) -> Callable[..., None]:
        return lambda *_a, **_k: None


def _until(cond: Callable[[], bool], timeout_s: float = 2.0) -> bool:
    end = time.perf_counter() + timeout_s
    while time.perf_counter() < end:
        if cond():
            return True
        time.sleep(0.005)
    return cond()


def _far_axis() -> AxisDocument:
    return AxisDocument(
        settings=AxisSettings(end_pause=False),
        actions=[AxisAction(id="far", frame=90000, kind="pause")],
    )


class Bench:
    def __init__(self, doc: AxisDocument, *, frame: int = 100) -> None:
        self.store = BattleStateStore()
        self.keys = FakeKeys()
        self.game = FakeGame(self.store, frame=frame)
        self.keys.game = self.game
        self.prim = ActionPrimitives(
            touch=FakeTouch(),  # type: ignore[arg-type]
            input_win32=self.keys,  # type: ignore[arg-type]
            state_store=self.store,
        )
        self.sched = AxisScheduler(
            doc=doc,
            state_store=self.store,
            event_bus=EventBus(),
            clock=self.game,  # type: ignore[arg-type]
            primitives=self.prim,
            verifier=self.prim.verifier,
        )
        self.worker = threading.Thread(
            target=lambda: self.sched.run(start_frame=None, stay_alive_on_complete=True), daemon=True
        )

    def start(self, phase: str) -> None:
        self.worker.start()
        assert _until(lambda: phase in self.store.snapshot().phase)
        time.sleep(0.3)  # 让暂停监视先看够「一直在跑」

    def close(self) -> None:
        self.sched.request_stop()
        if self.worker.ident is not None:
            self.worker.join(timeout=3.0)
        self.game.close()


@pytest.fixture
def bench() -> Iterator[Callable[..., Bench]]:
    made: list[Bench] = []

    def _make(doc: AxisDocument | None = None, **kw: Any) -> Bench:
        b = Bench(doc or _far_axis(), **kw)
        made.append(b)
        return b

    yield _make
    for b in made:
        b.close()


def _stays(b: Bench, *, running: bool, for_s: float = 0.6) -> bool:
    end = time.perf_counter() + for_s
    while time.perf_counter() < end:
        if b.game.running is not running:
            return False
        time.sleep(0.01)
    return True


def test_web_pause_is_not_cancelled_by_watcher(bench: Callable[..., Bench]) -> None:
    """网页点「暂停」：游戏还没停下的那几十毫秒，监视线程不能当成「用户继续了」。"""
    b = bench()
    b.start("等待目标帧")
    b.sched.pause_manual()
    assert _until(lambda: not b.game.running)
    assert _stays(b, running=False)
    assert b.sched.manual_pause_event.is_set()
    assert b.game.esc_count == 1


def test_f5_pause_presses_once_and_holds_axis(bench: Callable[..., Bench]) -> None:
    b = bench()
    b.start("等待目标帧")
    assert b.sched.pause_now() is True
    assert b.game.running is False  # 返回时游戏已经停住
    frame = b.game.frame
    assert _stays(b, running=False)
    assert b.game.frame == frame
    assert b.sched.manual_pause_event.is_set()
    assert b.game.esc_count == 1


def test_f5_when_already_paused_does_not_unpause(bench: Callable[..., Bench]) -> None:
    b = bench()
    b.start("等待目标帧")
    b.sched.pause_now()
    assert b.sched.pause_now() is True
    assert _stays(b, running=False)
    assert b.game.esc_count == 1


def test_web_continue_after_user_space_pause(bench: Callable[..., Bench]) -> None:
    """自己按空格暂停、再点网页「继续」：游戏要跑起来，不能又被监视线程按回去。"""
    b = bench()
    b.start("等待目标帧")
    b.game.press_esc()
    assert _until(lambda: "手动暂停" in b.store.snapshot().phase)  # 轴也停住了，人才会去点
    b.sched.resume_manual()
    assert _until(lambda: b.game.running)
    assert _stays(b, running=True)
    assert not b.sched.manual_pause_event.is_set()
    assert b.game.esc_count == 1


def test_user_space_resumes_after_f5(bench: Callable[..., Bench]) -> None:
    b = bench()
    b.start("等待目标帧")
    b.sched.pause_now()
    time.sleep(0.3)
    b.game.press_esc()
    assert _until(lambda: not b.sched.manual_pause_event.is_set())
    assert _stays(b, running=True)
    assert b.game.esc_count == 1


def test_pause_and_continue_after_axis_complete(bench: Callable[..., Bench]) -> None:
    """轴打完还留着打轴：暂停、继续照样管用，没有剩下的动作时「继续」要让游戏跑起来。"""
    b = bench(AxisDocument(settings=AxisSettings(end_pause=False), actions=[]))
    b.start("轴完成")
    for n in (1, 3):
        assert b.sched.pause_now() is True
        assert _stays(b, running=False, for_s=0.3)
        b.sched.resume_manual()
        assert _until(lambda: b.game.running)
        assert _stays(b, running=True, for_s=0.3)
        assert b.game.esc_count == n + 1
    b.game.press_esc()  # 用户自己按空格，照样跟着停
    assert _until(b.sched.manual_pause_event.is_set)


def test_continue_close_to_target_does_not_run_past_it(bench: Callable[..., Bench]) -> None:
    """F5 停在离目标帧很近的地方：继续时从停住的帧往前步进，不能先放开游戏冲过头。"""
    b = bench()
    b.start("等待目标帧")
    b.sched.pause_now()
    time.sleep(0.1)
    target = b.game.frame + 3
    b.sched.request_stop()
    b.worker.join(timeout=3.0)
    b.sched.stop_event.clear()
    b.game.press_esc()
    assert _until(lambda: b.game.running)
    b.game.frame = target - 40
    out: list[int] = []
    t = threading.Thread(target=lambda: out.append(b.sched._pause_at(target, 9)), daemon=True)
    t.start()
    time.sleep(0.1)
    b.sched.pause_now()
    b.game.frame = target - 3
    time.sleep(0.1)
    b.sched.resume_manual()
    t.join(timeout=3.0)
    assert out == [target - 3]


@pytest.mark.parametrize("axis_running", [False, True])
def test_f5_records_the_frame_the_game_stopped_on(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, axis_running: bool, bench: Callable[..., Bench]
) -> None:
    b = bench()
    rt = WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        touch=FakeTouch(),
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    try:
        doc, _ = rt.new_axis("F5", "1-7")
        doc.settings.pause_on_mark = True
        rt.update_current_axis(doc)
        rt._state_store = b.store
        rt._input = b.keys
        if axis_running:
            b.start("等待目标帧")
            rt._scheduler = b.sched
            monkeypatch.setattr(WaaRuntime, "is_running", property(lambda _self: True))
        _action, frame = rt.mark_current_frame()
        assert b.game.running is False
        assert _stays(b, running=False, for_s=0.3)
        assert frame == b.game.frame
        assert b.game.esc_count == 1
    finally:
        monkeypatch.undo()
        rt._scheduler = None
        rt.shutdown()
