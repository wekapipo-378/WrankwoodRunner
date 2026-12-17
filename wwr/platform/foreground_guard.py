"""战斗里点屏幕、按键之前，先看游戏在不在最前面（用户 2026-12-16 定）。

按键只会发给最前面的窗口；触控点的是屏幕上的固定位置，游戏被挡住就会点到别的窗口上。
所以只在「开始」类的输入（点一下、手指按下、按下键）之前查；松手、松键、拖动中途的移动
照常放行，免得手指或按键卡在按下状态。

游戏不在前台时怎么办，网页上二选一（存在 ``out/foreground.json``）：

- ``pause``（默认）：不点不按，抛 ``GameNotForeground``，由调度器转成手动暂停等人处理；
- ``focus``：先把游戏切回最前面再点；切不回来，照 ``pause`` 处理。

查一次约 2 微秒（2026-12-16 实测），不影响帧时序。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

ForegroundPolicy = Literal["pause", "focus"]
POLICIES: tuple[str, ...] = ("pause", "focus")
DEFAULT_POLICY: ForegroundPolicy = "pause"

# 只拦「开始」类：拖动中途的 touch_move、松开类都不拦
_TOUCH_START = frozenset({"tap", "click", "touch_down", "drag"})
_INPUT_START = frozenset({"key_down", "press_key", "mouse_down", "mouse_click"})


class GameNotForeground(RuntimeError):
    """游戏不在最前面，这次点击 / 按键没有发出去。"""


class ForegroundGuard:
    """每次「开始」类输入前问一次：游戏在不在最前面。"""

    def __init__(
        self,
        hwnd: int,
        policy: str,
        *,
        is_foreground: Callable[[int], bool],
        focus_window: Callable[[int], bool],
    ) -> None:
        if policy not in POLICIES:
            raise ValueError(f"不认识的前台处理方式：{policy!r}")
        self.hwnd = int(hwnd)
        self.policy = policy
        self._is_foreground = is_foreground
        self._focus_window = focus_window

    def check(self, what: str) -> None:
        """游戏在前台就直接返回；不在：``focus`` 先切回来，切不回来或 ``pause`` 就抛异常。"""
        if self.hwnd <= 0 or self._is_foreground(self.hwnd):
            return
        if self.policy == "focus":
            self._focus_window(self.hwnd)
            if self._is_foreground(self.hwnd):
                logger.info("游戏不在前台，已切回最前面再%s", what)
                return
            raise GameNotForeground(f"{what}之前游戏不在前台，也切不回来")
        raise GameNotForeground(f"{what}之前游戏不在前台")

    def touch(self, device: Any) -> _Guarded:
        return _Guarded(self, device, _TOUCH_START, "触控")

    def input(self, module: Any) -> _Guarded:
        return _Guarded(self, module, _INPUT_START, "按键 / 鼠标")


class _Guarded:
    """包一层触控设备或键鼠模块：「开始」类先过 ``check``，其它原样转发。"""

    def __init__(self, guard: ForegroundGuard, target: Any, start: frozenset[str], kind: str):
        self._guard = guard
        self._target = target
        self._start = start
        self._kind = kind

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._target, name)
        if name not in self._start:
            return attr
        guard, what = self._guard, f"{self._kind} {name}"

        def call(*args: Any, **kwargs: Any) -> Any:
            guard.check(what)
            return attr(*args, **kwargs)

        return call


def read_policy(path: Path | str) -> ForegroundPolicy:
    """读 ``out/foreground.json``；没有文件、读不了、值不认识都按默认（暂停）。"""
    p = Path(path)
    if not p.exists():
        return DEFAULT_POLICY
    try:
        value = json.loads(p.read_text(encoding="utf-8")).get("policy")
    except Exception:
        logger.warning("%s 读不了，游戏不在前台时按默认处理（暂停）", p.name, exc_info=True)
        return DEFAULT_POLICY
    if value not in POLICIES:
        logger.warning("%s 里 policy=%r 不认识，按默认处理（暂停）", p.name, value)
        return DEFAULT_POLICY
    return value  # type: ignore[return-value]


def write_policy(path: Path | str, policy: str) -> None:
    if policy not in POLICIES:
        raise ValueError(f"游戏不在前台时只能选 pause 或 focus，现在是 {policy!r}")
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"policy": policy}, ensure_ascii=False, indent=2), encoding="utf-8")
