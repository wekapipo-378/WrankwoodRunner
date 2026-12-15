"""全局热键回调不在消息循环里跑：按键只入队，避免「按一次卡一下」。"""

from __future__ import annotations

import queue
import threading

from wwr.engine.runtime import WwrRuntime
from wwr.platform.hotkey import WM_HOTKEY, WM_QUIT, GlobalHotkeyManager

F6_VK = 0x75
MOD_NOREPEAT = 0x4000


def test_dispatch_only_enqueues_when_worker_exists() -> None:
    called: list[str] = []
    mgr = GlobalHotkeyManager()
    hid = mgr.register_vk(MOD_NOREPEAT, F6_VK, lambda: called.append("f6"), label="F6")
    assert hid is not None

    pending: queue.Queue[object] = queue.Queue()
    mgr._pending_callbacks = pending  # type: ignore[assignment]
    mgr._worker = object()  # type: ignore[assignment]

    mgr._dispatch_hotkey(hid)
    assert pending.qsize() == 1
    assert called == []  # 没在消息循环线程里执行

    entry = pending.get_nowait()
    mgr._run_callback(entry)  # type: ignore[arg-type]
    assert called == ["f6"]


def test_dispatch_runs_inline_without_worker() -> None:
    """没起工作线程（测试/离线）时退回原来的同步执行，别把回调丢了。"""
    called: list[str] = []
    mgr = GlobalHotkeyManager()
    hid = mgr.register_vk(MOD_NOREPEAT, F6_VK, lambda: called.append("f6"), label="F6")
    assert hid is not None
    mgr._dispatch_hotkey(hid)
    assert called == ["f6"]


class _FakeBackend:
    """假的消息循环：测试往队列里放按键，代替真的按键盘。"""

    def __init__(self) -> None:
        self.messages: queue.Queue[tuple[int, int] | None] = queue.Queue()

    def get_current_thread_id(self) -> int:
        return 1

    def ensure_message_queue(self) -> None:
        pass

    def register_hotkey(self, hotkey_id: int, modifiers: int, vk: int) -> bool:
        return True

    def unregister_hotkey(self, hotkey_id: int) -> bool:
        return True

    def get_message(self) -> tuple[int, int] | None:
        return self.messages.get()

    def post_thread_message(self, thread_id: int, msg: int) -> bool:
        self.messages.put(None if msg == WM_QUIT else (msg, 0))
        return True


def test_urgent_hotkey_does_not_wait_for_busy_callback() -> None:
    """F5 的回调还没做完时按 F8，F8 要当场执行；普通按键照旧排队。"""
    backend = _FakeBackend()
    mgr = GlobalHotkeyManager(backend=backend)
    busy, release, normal, stopped = (threading.Event() for _ in range(4))

    def slow() -> None:
        busy.set()
        release.wait(5)

    f5 = mgr.register("F5", slow)
    f7 = mgr.register("F7", normal.set)
    f8 = mgr.register("F8", stopped.set, urgent=True)
    assert f5 is not None and f7 is not None and f8 is not None
    mgr.start()
    try:
        backend.messages.put((WM_HOTKEY, f5))
        assert busy.wait(2)
        backend.messages.put((WM_HOTKEY, f7))
        backend.messages.put((WM_HOTKEY, f8))
        assert stopped.wait(2)  # F5 还卡着，F8 已经执行
        assert not normal.is_set()
        release.set()
        assert normal.wait(2)
    finally:
        release.set()
        mgr.stop()


def test_runtime_registers_f8_as_urgent() -> None:
    seen: dict[str, bool] = {}

    class FakeManager:
        def register(self, spec: str, _cb: object, *, urgent: bool = False) -> int:
            seen[spec] = urgent
            return len(seen)

        def start(self) -> dict[int, bool]:
            return {1: True, 2: True, 3: True}

    rt = object.__new__(WwrRuntime)
    rt._hotkey_manager = FakeManager()  # type: ignore[assignment]
    rt._start_hotkeys()
    assert seen == {"F5": False, "F7": False, "F8": True}
    assert rt._f8_ok is True
