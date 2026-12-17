"""Immutable runtime state snapshots and capture packets.

Zero Win32 / OpenCV / numpy runtime dependencies.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .geometry import ViewportGeometry


@dataclass(frozen=True)
class RoiTick:
    seq: int
    timespan_s: float
    mono_s: float
    geom: ViewportGeometry
    pause_roi: Any
    speed_roi: Any
    bar_strip: Any
    sign_roi: Any
    speed_white: bool = False
    # 倍速键白字区域（SPEED_WHITE_ROI）里最亮的灰度值 0..255；None = 没取到。
    # 开局抢暂停的 speed 触发用它判"单帧从暗跳成纯白"（开局帧 S）。
    speed_peak: int | None = None
    # 费用图标（白色菱形「C」，不透明）的白度 0..255；None = 没取到。
    # 选方向时游戏把底部 UI 调暗，费用条认满条的门槛跟着它变。
    cost_icon_white: int | None = None
    # 鼠标压在费用条上（实机抓屏时读系统鼠标位置）；None = 不知道（录像重放 / 测试）。
    cursor_on_bar: bool | None = None


class FramePacket:
    """抓到的一帧（只读）。

    ``bgr`` 可以直接给，也可以给 ``make_bgr``：第一次读 ``bgr`` 时才转出来，之后一直用这一份。
    记帧每帧只看费用条那一小条，整张图大多数帧没人看，用到时再转能省下每帧约 1 毫秒（2026-12-16）。
    """

    __slots__ = ("seq", "timespan_s", "mono_s", "geom", "_bgr", "_make_bgr", "_bgr_lock")

    def __init__(
        self,
        seq: int,
        timespan_s: float,
        mono_s: float,
        bgr: Any = None,
        geom: ViewportGeometry | None = None,
        *,
        make_bgr: Callable[[], Any] | None = None,
    ) -> None:
        set_ = object.__setattr__
        set_(self, "seq", seq)
        set_(self, "timespan_s", timespan_s)
        set_(self, "mono_s", mono_s)
        set_(self, "geom", geom)
        set_(self, "_bgr", bgr)
        set_(self, "_make_bgr", make_bgr if bgr is None else None)
        set_(self, "_bgr_lock", threading.Lock())

    @property
    def bgr(self) -> Any:
        if self._make_bgr is None:
            return self._bgr
        with self._bgr_lock:
            make = self._make_bgr
            if make is not None:
                object.__setattr__(self, "_bgr", make())
                object.__setattr__(self, "_make_bgr", None)  # 放掉原始画面
        return self._bgr

    def with_geom(self, geom: ViewportGeometry) -> FramePacket:
        """换几何、共用同一份画面（没转过的也不在这里转）。"""
        return FramePacket(
            self.seq, self.timespan_s, self.mono_s, geom=geom, make_bgr=lambda: self.bgr
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("FramePacket is read-only")

    def __repr__(self) -> str:
        return f"FramePacket(seq={self.seq}, timespan_s={self.timespan_s}, mono_s={self.mono_s})"


@dataclass(frozen=True)
class HudSnapshot:
    pkt_seq: int
    sample_ts: float
    running: bool | None
    pause_drawn: bool
    speed_m: float
    bullet: bool
    speed_drawn: bool
    start_screen: bool = False


@dataclass(frozen=True)
class ClockSnapshot:
    pkt_seq: int
    sample_ts: float
    frame: int
    uncertainty: int = 0
    in_battle: bool = False
    out_of_battle_s: float = 0.0
    armed: bool = False
    running: bool | None = None
    speed_m: float = 1.0
    bullet: bool = False
    neg_cost: bool = False
    phase: int | None = None
    cycle_len: int | None = None
    rate_percent: float | None = None
    bar_width: int | None = None
    # 费用条条帽比轨道亮多少（测 CAP_DARK 门槛用，只记录不参与判断）
    cap_diff: float | None = None
    warn: str = ""
    # 费用条跟丢后接不回来（对得上的位置不止一处）：本把后面的帧号不算数，执行器停手
    frame_unreliable: bool = False
    source: str = "cost_bar"


@dataclass(frozen=True)
class OcrSnapshot:
    seq: int = 0
    ts: float = 0.0
    name: str | None = None
    hp_cur: int | None = None
    hp_max: int | None = None
    attack: int | None = None
    defense: int | None = None
    resist: int | None = None
    block: int | None = None
    cost: int | None = None
    deploy_left: int | None = None


@dataclass(frozen=True)
class DeployedUnit:
    unit: str
    alias: str | None = None
    pos: str | None = None
    tile_pos: tuple[int, int] | None = None
    view_front: tuple[float, float] | None = None
    view_side: tuple[float, float] | None = None
    direction: str | None = None


@dataclass(frozen=True)
class ActionRuntimeResult:
    action_id: str
    status: str  # pending | running | ok | failed | skipped
    actual_frame: int | None = None
    note: str = ""


@dataclass(frozen=True)
class BattleState:
    phase: str
    clock: ClockSnapshot
    hud: HudSnapshot
    ocr: OcrSnapshot
    deployed: tuple[DeployedUnit, ...] = ()
    selected_unit: str | None = None
    current_action_id: str | None = None
    results: dict[str, ActionRuntimeResult] = field(default_factory=dict)
    error: str = ""
    manual_paused: bool = False
