"""全局热键回调不在消息循环里跑：按键只入队，避免「按一次卡一下」。"""

from __future__ import annotations

import queue

from waa.platform.hotkey import GlobalHotkeyManager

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
