"""战斗里点屏幕、按键前看游戏在不在最前面（用户 2026-12-16 定）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from wwr.platform.foreground_guard import (
    DEFAULT_POLICY,
    ForegroundGuard,
    GameNotForeground,
    read_policy,
    write_policy,
)


class _Desk:
    def __init__(self, *, front: bool, can_focus: bool = True) -> None:
        self.front, self.can_focus, self.focus_calls = front, can_focus, 0

    def is_foreground(self, _hwnd: int) -> bool:
        return self.front

    def focus(self, _hwnd: int) -> bool:
        self.focus_calls += 1
        self.front = self.front or self.can_focus
        return self.front


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return lambda *_a, **_k: self.calls.append(name)


def _guard(desk: _Desk, policy: str, hwnd: int = 7) -> ForegroundGuard:
    return ForegroundGuard(hwnd, policy, is_foreground=desk.is_foreground, focus_window=desk.focus)


@pytest.mark.parametrize("policy", ["pause", "focus"])
def test_game_in_front_passes_without_focusing(policy: str) -> None:
    desk = _Desk(front=True)
    _guard(desk, policy).check("点一下")
    assert desk.focus_calls == 0


def test_pause_policy_refuses_without_focusing() -> None:
    desk = _Desk(front=False)
    with pytest.raises(GameNotForeground, match="不在前台"):
        _guard(desk, "pause").check("点一下")
    assert desk.focus_calls == 0 and not desk.front


def test_focus_policy_brings_game_back_then_passes() -> None:
    desk = _Desk(front=False)
    _guard(desk, "focus").check("点一下")
    assert desk.focus_calls == 1 and desk.front


def test_focus_policy_refuses_when_focus_fails() -> None:
    desk = _Desk(front=False, can_focus=False)
    with pytest.raises(GameNotForeground, match="切不回来"):
        _guard(desk, "focus").check("点一下")
    assert desk.focus_calls == 1


def test_no_window_known_does_not_block() -> None:
    desk = _Desk(front=False)
    _guard(desk, "pause", hwnd=0).check("点一下")


def test_unknown_policy_rejected() -> None:
    with pytest.raises(ValueError):
        _guard(_Desk(front=True), "ignore")


def test_blocked_touch_start_is_not_sent() -> None:
    desk, dev = _Desk(front=False), _Recorder()
    touch = _guard(desk, "pause").touch(dev)
    for name in ("tap", "click", "touch_down", "drag"):
        with pytest.raises(GameNotForeground):
            getattr(touch, name)(1, 2)
    assert dev.calls == []


def test_release_and_mid_drag_moves_always_pass() -> None:
    """松手、拖动中途的移动不拦：不然手指会卡在按下状态。"""
    desk, dev, mod = _Desk(front=False), _Recorder(), _Recorder()
    guard = _guard(desk, "pause")
    guard.touch(dev).touch_move(1, 2)
    guard.touch(dev).touch_up(1, 2)
    guard.input(mod).key_up(27)
    guard.input(mod).mouse_up("left")
    guard.input(mod).set_cursor(1, 2)
    assert dev.calls == ["touch_move", "touch_up"]
    assert mod.calls == ["key_up", "mouse_up", "set_cursor"]


def test_blocked_key_start_is_not_sent() -> None:
    desk, mod = _Desk(front=False), _Recorder()
    keys = _guard(desk, "pause").input(mod)
    for name in ("key_down", "press_key", "mouse_down", "mouse_click"):
        with pytest.raises(GameNotForeground):
            getattr(keys, name)(27)
    assert mod.calls == []


def test_inputs_sent_when_game_in_front() -> None:
    desk, dev, mod = _Desk(front=True), _Recorder(), _Recorder()
    guard = _guard(desk, "pause")
    guard.touch(dev).tap(1, 2)
    guard.input(mod).key_down(27)
    assert dev.calls == ["tap"] and mod.calls == ["key_down"]


def test_policy_file_round_trip_and_default(tmp_path: Path) -> None:
    path = tmp_path / "foreground.json"
    assert read_policy(path) == DEFAULT_POLICY == "pause"
    write_policy(path, "focus")
    assert read_policy(path) == "focus"
    with pytest.raises(ValueError):
        write_policy(path, "whatever")
    assert read_policy(path) == "focus"


def test_bad_policy_file_falls_back_to_pause(tmp_path: Path) -> None:
    path = tmp_path / "foreground.json"
    path.write_text('{"policy": "whatever"}', encoding="utf-8")
    assert read_policy(path) == "pause"
    path.write_text("not json", encoding="utf-8")
    assert read_policy(path) == "pause"
