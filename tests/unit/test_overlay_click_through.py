"""帧数浮窗：一直点击穿透；贴在游戏窗口的四个角；开关不重建窗口（重建会抢前台）。"""

from __future__ import annotations

import ctypes
import sys
import time
from collections.abc import Iterator
from ctypes import wintypes
from pathlib import Path

import pytest

import wwr.engine.runtime_overlay as overlay_mod
from wwr.engine.runtime import WwrRuntime
from wwr.ui.frame_overlay import (
    CORNERS,
    GWL_EXSTYLE,
    MARGIN_PX,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TRANSPARENT,
    FrameOverlay,
    FrameOverlayConfig,
)

TITLE = "wwr-overlay-click-through-test"
AREA = (100, 60, 900, 600)  # 假装游戏窗口在这：左、上、宽、高


@pytest.fixture
def overlay(monkeypatch: pytest.MonkeyPatch) -> Iterator[FrameOverlay]:
    if sys.platform != "win32":
        pytest.skip("只在 Windows 上有这个窗口")
    real = FrameOverlay._apply_window

    def titled(self: FrameOverlay, root: object, label: object) -> None:
        root.title(TITLE)  # type: ignore[attr-defined]
        real(self, root, label)  # type: ignore[arg-type]

    monkeypatch.setattr(FrameOverlay, "_apply_window", titled)
    ov = FrameOverlay(FrameOverlayConfig(enabled=True, alpha=0.2), area=lambda: AREA)
    ov.start()
    if not ctypes.windll.user32.FindWindowW(None, TITLE):
        pytest.skip("没有桌面，开不了窗口")
    yield ov
    ov.close()
    assert ov._thread is not None
    ov._thread.join(2)


def _style() -> int:
    user32 = ctypes.windll.user32
    return int(user32.GetWindowLongW(user32.FindWindowW(None, TITLE), GWL_EXSTYLE))


@pytest.mark.parametrize("alpha", [0.5, 1.0])
def test_changing_alpha_keeps_click_through(overlay: FrameOverlay, alpha: float) -> None:
    """在网页改透明度，不能变成挡点击。"""
    assert _style() & WS_EX_TRANSPARENT and _style() & WS_EX_LAYERED
    overlay.apply_config(FrameOverlayConfig(enabled=True, alpha=alpha))
    time.sleep(0.3)
    assert _style() & WS_EX_TRANSPARENT


def _wait_visible(want: bool) -> bool:
    user32 = ctypes.windll.user32
    end = time.monotonic() + 2
    while time.monotonic() < end:
        if bool(user32.IsWindowVisible(user32.FindWindowW(None, TITLE))) is want:
            return True
        time.sleep(0.02)
    return False


def test_toggling_reuses_the_same_window(overlay: FrameOverlay) -> None:
    """Tk 建窗口时会抢前台：开关浮窗只能显示 / 隐藏，绝不能重建。"""
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, TITLE)
    assert _wait_visible(True)
    for enabled in (False, True, False, True):
        overlay.apply_config(FrameOverlayConfig(enabled=enabled, alpha=0.2))
        assert _wait_visible(enabled)
        assert user32.FindWindowW(None, TITLE) == hwnd
    assert _style() & WS_EX_NOACTIVATE


def _edges() -> tuple[int, int, int, int]:
    """浮窗四边离假游戏窗口左、上、右、下边各多少像素。"""
    rect = wintypes.RECT()
    user32 = ctypes.windll.user32
    user32.GetWindowRect(user32.FindWindowW(None, TITLE), ctypes.byref(rect))
    left, top, width, height = AREA
    return (
        rect.left - left, rect.top - top, left + width - rect.right, top + height - rect.bottom
    )  # fmt: skip


@pytest.mark.parametrize("corner", CORNERS)
def test_sticks_to_the_corner_even_when_text_grows(overlay: FrameOverlay, corner: str) -> None:
    overlay.apply_config(FrameOverlayConfig(enabled=True, alpha=0.2, corner=corner))
    vertical, horizontal = corner.split("_")
    for log in ("短", "很长很长的一行运行日志" * 3):
        overlay.update({"frame": 1, "log": log})
        time.sleep(0.4)
        left, top, right, bottom = _edges()
        assert (left if horizontal == "left" else right) == MARGIN_PX
        assert (top if vertical == "top" else bottom) == MARGIN_PX


def test_runtime_builds_it_once_even_when_turned_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """设置里关着也要在启动时建好；之后 F7 不再建新的。"""
    built: list[_FakeOverlay] = []

    def build(*_a: object, **_k: object) -> _FakeOverlay:
        built.append(_FakeOverlay())
        return built[-1]

    monkeypatch.setattr(overlay_mod, "FrameOverlay", build)
    rt = object.__new__(WwrRuntime)
    rt._overlay = None
    rt._overlay_cfg = FrameOverlayConfig(enabled=False)
    rt._overlay_path = str(tmp_path / "frame_overlay.json")
    rt._overlay_loop = lambda: None  # type: ignore[method-assign]
    rt._ensure_overlay()
    for _ in range(3):
        rt._on_hotkey_f7()
    assert len(built) == 1
    assert built[0].started == 1
    assert built[0].enabled == [True, False, True]


class _FakeOverlay:
    def __init__(self) -> None:
        self.started = 0
        self.enabled: list[bool] = []

    def start(self) -> None:
        self.started += 1

    def apply_config(self, cfg: FrameOverlayConfig) -> None:
        self.enabled.append(cfg.enabled)
