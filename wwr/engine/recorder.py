"""Automatic gameplay axis recorder (`AxisRecorder`).

Translates passive low-level mouse & keyboard input (`RawInputEvent`) together with
the current `ViewportGeometry`, `CardDetector`, `MapProjector`, `BattleStateStore`,
and `OcrService` into structured `AxisAction` entries:
- 部署：卡牌栏按下 -> 拖到地图格子松手（`side=True`）-> 划方向（`atan2`）。
  手势只说明"想部署"，成没成看画面（用户 2026-12-15 定）：
  * 松手后等子弹时间结束：要调朝向的单位放上去后一直在子弹时间里，等你划方向；
    子弹时间结束时卡用掉了 = 不用调朝向的单位放好了（按松手那帧记、不带朝向）；
    卡还亮着 = 没放成 / 调朝向时取消了，不记。
  * 划完方向后看卡：用掉了（离开待部署区或进了再部署）才按划完那帧记，到时间还亮着不记。
  * 等划方向时又在卡牌栏按到一张卡 = 重新拿卡。
  * 认不出卡、判不了成败的，不记，写日志。
  右键 / ESC / 顶部取消区直接回到 `IDLE`。
- 技能 / 撤退：先点地图选中干员，再按 E / Q，或用鼠标点菱形面板上的技能 / 撤退按钮。
  按钮位置在画面上找（`unit_panel.find_unit_panel`，改写自 Cost-bar Plus，不靠关卡地图，用户 2026-12-17 定）：
  红色撤退图标；技能按钮要有 READY 黄绿条或 STOP 停止开关才算能点。
  是谁：先看点的那一格之前部署了谁（要关卡地图），没有就在选中（进子弹时间）时
  读左边面板上的名字，不等按 E / Q 时才读；同样只当"想做"，看画面才记：
  * 按下时要在子弹时间里（选中了干员），否则不算；
  * 之后 0.3 秒内退出子弹时间才算生效（和执行轴按 E / Q 的判法一样）；
    鼠标点技能时，按钮从 READY 变成 STOP（或反过来）也算；
  * 撤退只要确认退出了子弹时间就记，不再等卡回到待部署区。
  判不了的不记，写日志。
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections.abc import Callable
from typing import Literal

import numpy as np

from wwr.domain.axis import AxisAction, Direction
from wwr.domain.geometry import ViewportGeometry
from wwr.perception.card_detector import CardDetector
from wwr.perception.map_projector import MapProjector
from wwr.perception.nav_detector import name_matches
from wwr.perception.ocr_service import OcrService, panel_name
from wwr.perception.unit_panel import UnitPanel, find_unit_panel
from wwr.platform.input_listener import (
    VK_E,
    VK_ESC,
    VK_Q,
    LowLevelInputListener,
    RawInputEvent,
)

from .primitives import KEY_CONFIRM
from .state_store import BattleStateStore
from .verifier import ActionVerifier

logger = logging.getLogger("wwr.engine.recorder")

RecorderState = Literal["IDLE", "DRAGGING_CARD", "AWAITING_ORIENT"]
UnitButton = Literal["skill", "retreat"]

DRAG_MIN_PX: float = 24.0
CARD_BAR_HEIGHT_RATIO: float = 0.22
TOP_CANCEL_X0: float = 0.56
TOP_CANCEL_X1: float = 0.72
TOP_CANCEL_Y1: float = 0.10
# 看卡判部署成败最多等多久：和执行轴一样（verifier.wait_target_card_consumed 的 0.9 秒）
CARD_JUDGE_TIMEOUT_S: float = 0.9
JUDGE_POLL_S: float = 0.03
SELECT_IDENTIFY_TIMEOUT_S: float = 0.9  # 选中干员后等面板出现 / 认字的最长时间
_ACTION_LABEL = {"skill": "技能", "retreat": "撤退"}


class _ButtonPress:
    """在选中干员的面板按钮上按下鼠标时看到的东西。"""

    __slots__ = ("kind", "bullet", "panel", "frame")

    def __init__(self, kind: UnitButton, bullet: bool | None, panel: UnitPanel, frame: np.ndarray) -> None:
        self.kind = kind
        self.bullet = bullet
        self.panel = panel
        self.frame = frame


_EDGE_NOISE = re.compile(r"^[^0-9A-Za-z一-鿿]+|[^0-9A-Za-z一-鿿]+$")


def _panel_name_line(raw: str | None) -> str | None:
    """面板名字那一行读出的字：单字名（望、年、W）直接收；其余按 ``panel_name`` 筛。

    ``panel_name`` 要求至少 2 个字，是怕整块面板里混进的零碎杂字；这里裁的正好只有名字那一行，
    单个汉字或英文字母就是名字（用户 2026-12-17 定）。
    """
    s = _EDGE_NOISE.sub("", "".join(str(raw or "").split()))
    if len(s) == 1 and ("一" <= s <= "鿿" or (s.isascii() and s.isalpha())):
        return s
    return panel_name(str(raw or ""))


def _is_card_bar(ry: float, geom: ViewportGeometry) -> bool:
    return ry >= 1.0 - CARD_BAR_HEIGHT_RATIO * geom.vscale


def _is_top_cancel(rx: float, ry: float) -> bool:
    return TOP_CANCEL_X0 <= rx <= TOP_CANCEL_X1 and ry <= TOP_CANCEL_Y1


def _swipe_direction(dx: float, dy: float) -> Direction:
    angle = math.atan2(dy, dx)
    if -math.pi / 4.0 <= angle < math.pi / 4.0:
        return "right"
    if math.pi / 4.0 <= angle < 3.0 * math.pi / 4.0:
        return "down"
    if -3.0 * math.pi / 4.0 <= angle < -math.pi / 4.0:
        return "up"
    return "left"


class AxisRecorder:
    """State-machine recorder that turns raw player mouse/key input into `AxisAction`s."""

    def __init__(
        self,
        state_store: BattleStateStore,
        get_frame_fn: Callable[[], np.ndarray | None],
        get_geom_fn: Callable[[], ViewportGeometry | None],
        card_detector: CardDetector,
        projector_fn: Callable[[], MapProjector | None],
        ocr_service: OcrService | None,
        on_action: Callable[[AxisAction], None],
        listener: LowLevelInputListener | None = None,
        scope_units_fn: Callable[[], list[str] | None] | None = None,
        verifier: ActionVerifier | None = None,
        card_timeout_s: float = CARD_JUDGE_TIMEOUT_S,
        poll_s: float = JUDGE_POLL_S,
    ) -> None:
        self._state_store = state_store
        self._get_frame_fn = get_frame_fn
        self._get_geom_fn = get_geom_fn
        self._card_detector = card_detector
        self._projector_fn = projector_fn
        self._ocr_service = ocr_service
        self._on_action = on_action
        self._listener = listener
        self._owns_listener = listener is None
        self._scope_units_fn = scope_units_fn
        self._verifier = verifier if verifier is not None else ActionVerifier(card_detector=card_detector)
        self._card_timeout_s = max(0.0, float(card_timeout_s))
        self._poll_s = max(0.001, float(poll_s))

        self._lock = threading.RLock()
        self._recording: bool = False
        self._recorded_count: int = 0
        self._state: RecorderState = "IDLE"

        # Pending deploy gesture state
        self._gesture_id: int = 0  # 每次回到 IDLE / 重新拿卡都加 1，旧的看画面线程自己退出
        self._drag_start_px: tuple[int, int] | None = None
        self._pending_unit: str | None = None
        self._pending_pos: str | None = None
        self._orient_down_px: tuple[int, int] | None = None

        # IDLE click & unit selection context
        self._idle_down_px: tuple[int, int] | None = None
        self._selected_pos: str | None = None
        self._selected_unit: str | None = None
        self._select_seq: int = 0
        # 在技能 / 撤退按钮上按下时看到的面板（松手时还在同一个按钮上才算点了）
        self._button_press: _ButtonPress | None = None

        # Internal map of deployed tile -> unit name
        self._deployed_map: dict[str, str] = {}

        # 看画面判部署成败的后台线程
        self._judges: list[threading.Thread] = []
        self._wake = threading.Event()  # 只用来可打断地睡；stop 时置位

    @property
    def recording(self) -> bool:
        with self._lock:
            return self._recording

    @property
    def recorded_count(self) -> int:
        with self._lock:
            return self._recorded_count

    @property
    def state(self) -> RecorderState:
        with self._lock:
            return self._state

    @property
    def deployed_map(self) -> dict[str, str]:
        with self._lock:
            return dict(self._deployed_map)

    def start(self) -> None:
        """Start recording session and attach/start the low-level input listener."""
        with self._lock:
            if self._recording:
                return
            self._recording = True
            self._recorded_count = 0
            self._wake.clear()
            self._reset_gesture_locked()
            self._clear_selection_locked()
            self._idle_down_px = None
            self._button_press = None
            self._deployed_map = {}
            for dep in self._state_store.deployed():
                if dep.pos and dep.unit:
                    self._deployed_map[dep.pos] = dep.unit

            listener = self._listener
            if listener is None:
                listener = LowLevelInputListener(on_event=self._on_listener_event)
                self._listener = listener
                self._owns_listener = True
            else:
                listener.set_callback(self._on_listener_event)

        try:
            listener.start()
        except Exception:
            with self._lock:
                self._recording = False
            raise

    def stop(self) -> None:
        """Stop recording session and release/stop the low-level input listener."""
        with self._lock:
            was_recording = self._recording
            self._recording = False
            self._reset_gesture_locked()
            self._clear_selection_locked()
            self._idle_down_px = None
            self._button_press = None
            listener = self._listener
            owns = self._owns_listener

        if listener is not None:
            if not owns:
                listener.set_callback(None)
            if was_recording or listener.running:
                try:
                    listener.stop()
                except Exception:
                    logger.debug("LowLevelInputListener stop failed", exc_info=True)
            if owns:
                with self._lock:
                    if self._listener is listener:
                        self._listener = None

        # 划完方向、正在看卡的那几条让它看完（最多 card_timeout_s），等子弹时间的线程已随手势作废退出
        self.wait_judges(self._card_timeout_s + 1.0)
        self._wake.set()

    def wait_judges(self, timeout_s: float = 5.0) -> bool:
        """等所有看画面判部署的线程结束；全结束返回 True。"""
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            with self._lock:
                self._judges = [t for t in self._judges if t.is_alive()]
                pending = list(self._judges)
            if not pending:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            pending[0].join(timeout=remaining)

    def _on_listener_event(self, evt: RawInputEvent) -> None:
        with self._lock:
            if not self._recording:
                return
        self.process_event(evt)

    def _reset_gesture_locked(self) -> None:
        self._state = "IDLE"
        self._gesture_id += 1
        self._drag_start_px = None
        self._pending_unit = None
        self._pending_pos = None
        self._orient_down_px = None

    def _clear_selection_locked(self) -> None:
        self._select_seq += 1
        self._selected_pos = None
        self._selected_unit = None

    def _screen_to_ratio(self, x: int, y: int) -> tuple[float, float, ViewportGeometry] | None:
        geom = self._get_geom_fn()
        if geom is None or geom.content_w <= 0 or geom.content_h <= 0:
            return None
        cx = int(x) - (geom.client_left + geom.content_x)
        cy = int(y) - (geom.client_top + geom.content_y)
        if cx < 0 or cy < 0 or cx >= geom.content_w or cy >= geom.content_h:
            return None
        return (cx / float(geom.content_w), cy / float(geom.content_h), geom)

    def _current_ocr_name(self) -> str | None:
        snap_name = self._state_store.ocr().name
        if snap_name and str(snap_name).strip():
            return str(snap_name).strip()
        if self._ocr_service is not None:
            try:
                latest_name = self._ocr_service.latest().name
                if latest_name and str(latest_name).strip():
                    return str(latest_name).strip()
            except Exception:
                logger.debug("OcrService.latest() failed", exc_info=True)
        return None

    def _lookup_deployed_unit(self, pos: str | None) -> str | None:
        """按位置查已部署表里的干员（不认字）。"""
        if pos:
            unit = self._deployed_map.get(pos)
            if unit:
                return unit
            deployed = self._state_store.snapshot().deployed
            for dep in reversed(deployed):
                if dep.pos == pos and dep.unit:
                    return dep.unit
        return None

    def _spawn_selection_identify(self, seq: int, fallback_unit: str | None = None) -> None:
        """选中干员（子弹时间）时就在后台读面板名字，按 E / Q 时直接用，不再临时认字。

        先 OCR 读面板名字；读不出来再退回已部署表里的记录。
        """
        if self._ocr_service is None:
            with self._lock:
                if seq == self._select_seq and not self._selected_unit:
                    self._selected_unit = fallback_unit
            return
        t = threading.Thread(
            target=self._identify_selected_unit,
            args=(seq, max(0.05, SELECT_IDENTIFY_TIMEOUT_S), fallback_unit),
            name="wwr-record-select",
            daemon=True,
        )
        t.start()

    def _identify_selected_unit(
        self, seq: int, timeout_s: float, fallback_unit: str | None = None
    ) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self._lock:
                if seq != self._select_seq or self._selected_unit:
                    return
            if self._bullet_now() is True:
                frame = self._get_frame_fn()
                if frame is not None and getattr(frame, "size", 0) > 0:
                    panel = self._look_panel(frame)
                    if panel is not None:
                        name = self._read_panel_name(frame, panel)
                        if name:
                            with self._lock:
                                if seq == self._select_seq and not self._selected_unit:
                                    self._selected_unit = name
                            return
            self._wake.wait(self._poll_s)
        with self._lock:
            if seq == self._select_seq and not self._selected_unit:
                self._selected_unit = fallback_unit

    def _scope(self) -> list[str] | None:
        return self._scope_units_fn() if self._scope_units_fn is not None else None

    def _identify_card(self, rx: float, ry: float) -> str | None:
        frame = self._get_frame_fn()
        if frame is None or getattr(frame, "size", 0) == 0:
            return None
        try:
            return self._card_detector.identify_card_at(
                frame, rx, ry, scope_units=self._scope(), use_full_library=True
            )
        except Exception:
            logger.debug("CardDetector.identify_card_at failed", exc_info=True)
            return None

    def _card_consumed(self, unit: str) -> bool | None:
        try:
            return self._verifier.target_card_consumed(self._get_frame_fn(), unit, scope_units=self._scope())
        except Exception:
            logger.debug("target_card_consumed failed for %s", unit, exc_info=True)
            return None

    def _nearest_tile(self, rx: float, ry: float, *, side: bool) -> str | None:
        proj = self._projector_fn()
        if proj is None:
            return None
        hit = proj.nearest_pos(rx, ry, side=side)
        return hit[0] if hit is not None else None

    def _bullet_now(self) -> bool | None:
        """最新画面是不是子弹时间；倍速键看不清返回 None。"""
        hud = self._state_store.hud()
        return bool(hud.bullet) if hud.speed_drawn else None

    def _frame_xy(self, rx: float, ry: float, frame: np.ndarray) -> tuple[float, float]:
        h, w = frame.shape[:2]
        return rx * w, ry * h

    def _look_panel(self, frame: np.ndarray | None) -> UnitPanel | None:
        if frame is None or getattr(frame, "size", 0) == 0:
            return None
        try:
            return find_unit_panel(frame)
        except Exception:
            logger.warning("录轴：看选中干员的面板出错", exc_info=True)
            return None

    def _press_on_panel(self, rx: float, ry: float) -> _ButtonPress | None:
        """选中干员（子弹时间）时按下鼠标：看画面，按在撤退 / 技能按钮上就记下来。"""
        bullet = self._bullet_now()
        if bullet is not True:
            return None
        frame = self._get_frame_fn()
        panel = self._look_panel(frame)
        if panel is None or frame is None:
            return None
        x, y = self._frame_xy(rx, ry, frame)
        if panel.retreat_hit(x, y):
            return _ButtonPress("retreat", bullet, panel, frame)
        if panel.skill_hit(x, y):
            if not panel.can_activate:
                logger.warning(
                    "录轴：点了技能按钮的位置，但没看到 READY / STOP（第 %d 帧），不记",
                    max(0, int(self._state_store.clock().frame)),
                )
                return None
            return _ButtonPress("skill", bullet, panel, frame)
        return None

    def _emit(self, action: AxisAction) -> AxisAction:
        try:
            self._on_action(action)
        except Exception:
            logger.exception("on_action callback failed for recorded action %s", action.id)
        return action

    def _spawn_judge(self, target: Callable[..., None], *args: object) -> None:
        t = threading.Thread(target=target, args=args, name="wwr-record-judge", daemon=True)
        with self._lock:
            self._judges = [j for j in self._judges if j.is_alive()]
            self._judges.append(t)
        t.start()

    def _record_deploy_locked(
        self, frame: int, unit: str, pos: str | None, direction: Direction | None
    ) -> AxisAction:
        action = AxisAction(frame=frame, kind="deploy", unit=unit, pos=pos, dir=direction)
        if pos:
            self._deployed_map[pos] = unit
        self._recorded_count += 1
        return action

    def process_event(self, evt: RawInputEvent) -> AxisAction | None:
        """Process a single `RawInputEvent` synchronously (returns emitted `AxisAction` or None).

        部署、技能、撤退都要看画面判成败，结果由后台线程通过 ``on_action`` 送出，这里返回 None。
        """
        emitted: AxisAction | None = None

        if evt.kind == "key_down":
            unit_key = int(evt.vk) in (VK_E, VK_Q)
            bullet = self._bullet_now() if unit_key else None
            frame = self._get_frame_fn() if unit_key and bullet is True else None
            with self._lock:
                self._handle_key_down_locked(evt.vk, bullet, frame)
            return None

        mapped = self._screen_to_ratio(evt.x, evt.y)
        if mapped is None:
            # Clicks outside the game content viewport are strictly ignored
            return None
        rx, ry, geom = mapped

        if evt.kind == "rbutton_down":
            with self._lock:
                if self._state in ("DRAGGING_CARD", "AWAITING_ORIENT"):
                    self._reset_gesture_locked()
                else:
                    self._idle_down_px = None
                    self._clear_selection_locked()
            return None

        if evt.kind == "lbutton_down":
            state_now = self.state
            if state_now in ("IDLE", "AWAITING_ORIENT") and _is_card_bar(ry, geom):
                # Identify card outside the state lock so OpenCV matching never stalls readers
                unit = self._identify_card(rx, ry)
                with self._lock:
                    if self._state == "IDLE" or (self._state == "AWAITING_ORIENT" and unit is not None):
                        if self._state == "AWAITING_ORIENT":
                            logger.info(
                                "录轴：等划方向时又在卡牌栏拿了 %s，上一次拖卡（%s→%s）没等到结果，不记",
                                unit, self._pending_unit, self._pending_pos,
                            )
                        self._reset_gesture_locked()
                        self._state = "DRAGGING_CARD"
                        self._drag_start_px = (int(evt.x), int(evt.y))
                        self._pending_unit = unit
                        self._idle_down_px = None
                        self._clear_selection_locked()
                        return None

            press: _ButtonPress | None = None
            if state_now == "IDLE" and not _is_card_bar(ry, geom):
                press = self._press_on_panel(rx, ry)
            with self._lock:
                self._handle_lbutton_down_locked(evt.x, evt.y, rx, ry, geom)
                if self._state == "IDLE":
                    self._button_press = press
            return None

        if evt.kind == "lbutton_up":
            with self._lock:
                emitted = self._handle_lbutton_up_locked(evt.x, evt.y, rx, ry, geom)
            return self._emit(emitted) if emitted is not None else None

        return None

    def _handle_key_down_locked(self, vk: int, bullet: bool | None, frame: np.ndarray | None) -> None:
        code = int(vk)
        if code == VK_ESC:
            if self._state in ("DRAGGING_CARD", "AWAITING_ORIENT"):
                self._reset_gesture_locked()
            else:
                self._idle_down_px = None
                self._button_press = None
                self._clear_selection_locked()
            return

        if self._state != "IDLE":
            return
        if code == VK_E:
            self._start_unit_action_locked("skill", "按 E", bullet, image=frame)
        elif code == VK_Q:
            self._start_unit_action_locked("retreat", "按 Q", bullet, image=frame)

    def _start_unit_action_locked(
        self,
        kind: UnitButton,
        via: str,
        bullet: bool | None,
        *,
        image: np.ndarray | None = None,
        panel: UnitPanel | None = None,
    ) -> None:
        """选中干员后按了 E / Q 或点了按钮：先当候选，后台看画面判生没生效。

        ``image`` 是按下那一刻的画面（认名字用）；``panel`` 是鼠标点按钮时已经看到的面板。
        """
        unit = self._selected_unit
        pos = self._selected_pos
        self._clear_selection_locked()
        what = _ACTION_LABEL[kind]
        frame = max(0, int(self._state_store.clock().frame))
        if bullet is not True:
            why = "看不清倍速键" if bullet is None else "没在子弹时间（没选中干员）"
            logger.warning("录轴：%s %s（%s，第 %d 帧）时%s，不记", what, unit or pos or "没认出是谁", via, frame, why)
            return
        seq = int(self._state_store.hud().pkt_seq)
        self._spawn_judge(self._judge_unit_action, kind, via, unit, pos, frame, seq, image, panel)

    def _handle_lbutton_down_locked(
        self,
        x: int,
        y: int,
        rx: float,
        ry: float,
        geom: ViewportGeometry,
    ) -> None:
        if self._state == "IDLE":
            if not _is_card_bar(ry, geom):
                self._idle_down_px = (int(x), int(y))
            return

        if self._state == "DRAGGING_CARD":
            if _is_top_cancel(rx, ry):
                self._reset_gesture_locked()
            return

        if self._state == "AWAITING_ORIENT":
            if _is_top_cancel(rx, ry):
                self._reset_gesture_locked()
            else:
                self._orient_down_px = (int(x), int(y))
            return

    def _handle_lbutton_up_locked(
        self,
        x: int,
        y: int,
        rx: float,
        ry: float,
        geom: ViewportGeometry,
    ) -> AxisAction | None:
        if self._state == "DRAGGING_CARD":
            start_px = self._drag_start_px
            if _is_top_cancel(rx, ry) or start_px is None:
                self._reset_gesture_locked()
                return None
            dist_px = math.hypot(int(x) - start_px[0], int(y) - start_px[1])
            if dist_px < DRAG_MIN_PX or _is_card_bar(ry, geom):
                self._reset_gesture_locked()
                return None
            self._pending_pos = self._nearest_tile(rx, ry, side=True)
            self._state = "AWAITING_ORIENT"
            self._orient_down_px = None
            release_frame = max(0, int(self._state_store.clock().frame))
            release_seq = int(self._state_store.hud().pkt_seq)
            self._spawn_judge(
                self._watch_drop,
                self._gesture_id, self._pending_unit, self._pending_pos, release_frame, release_seq,
            )
            return None

        if self._state == "AWAITING_ORIENT":
            if _is_top_cancel(rx, ry):
                self._reset_gesture_locked()
                return None
            orient_start = self._orient_down_px
            self._orient_down_px = None
            if orient_start is None:
                return None
            dx = float(int(x) - orient_start[0])
            dy = float(int(y) - orient_start[1])
            if math.hypot(dx, dy) < DRAG_MIN_PX:
                return None

            direction = _swipe_direction(dx, dy)
            frame = max(0, int(self._state_store.clock().frame))
            unit = self._pending_unit
            pos = self._pending_pos
            self._reset_gesture_locked()
            if not unit:
                logger.warning("录轴：没认出拖的是哪张卡（%s，朝%s，第 %d 帧），这次部署不记", pos, direction, frame)
                return None
            self._spawn_judge(self._judge_swipe, unit, pos, direction, frame)
            return None

        # IDLE state: map click selects deployed operator context for E / Q
        down_px = self._idle_down_px
        self._idle_down_px = None
        press = self._button_press
        self._button_press = None
        if down_px is None or _is_card_bar(ry, geom):
            return None
        if _is_top_cancel(rx, ry):
            self._clear_selection_locked()
            return None
        if math.hypot(int(x) - down_px[0], int(y) - down_px[1]) >= DRAG_MIN_PX:
            return None

        # 选中干员后点在技能 / 撤退按钮上：按下、松手都在同一个按钮上（面板用按下时看到的）
        if press is not None:
            ux, uy = self._frame_xy(rx, ry, press.frame)
            hit = press.panel.retreat_hit(ux, uy) if press.kind == "retreat" else press.panel.skill_hit(ux, uy)
            if hit:
                via = "点撤退按钮" if press.kind == "retreat" else (
                    "点技能按钮关技能" if press.panel.stop else "点技能按钮"
                )
                self._start_unit_action_locked(
                    press.kind, via, press.bullet, image=press.frame, panel=press.panel
                )
                return None

        pos = self._nearest_tile(rx, ry, side=False)
        fallback = self._lookup_deployed_unit(pos)
        self._select_seq += 1
        self._selected_pos = pos
        self._selected_unit = None
        self._spawn_selection_identify(self._select_seq, fallback)
        return None

    # ---- 看画面判部署（后台线程） ----
    def _gesture_alive(self, gid: int) -> bool:
        with self._lock:
            return self._gesture_id == gid and self._state == "AWAITING_ORIENT"

    def _fresh_bullet(self, after_seq: int) -> bool | None:
        """松手之后的新画面里是不是子弹时间；还没新画面 / 倍速键看不清返回 None。"""
        hud = self._state_store.hud()
        if int(hud.pkt_seq) <= after_seq or not hud.speed_drawn:
            return None
        return bool(hud.bullet)

    def _judge_swipe(self, unit: str, pos: str | None, direction: Direction, frame: int) -> None:
        """划完方向：最多看 card_timeout_s，卡用掉了才记。"""
        deadline = time.monotonic() + self._card_timeout_s
        while True:
            if self._card_consumed(unit) is True:
                with self._lock:
                    action = self._record_deploy_locked(frame, unit, pos, direction)
                self._emit(action)
                return
            if time.monotonic() >= deadline:
                logger.warning(
                    "录轴：%s 划完方向（%s，朝%s，第 %d 帧）后卡还亮着，判部署没成，不记",
                    unit, pos, direction, frame,
                )
                return
            self._wake.wait(self._poll_s)

    def _watch_drop(
        self, gid: int, unit: str | None, pos: str | None, release_frame: int, release_seq: int
    ) -> None:
        """松手后：等子弹时间结束（要调朝向的单位会一直在子弹时间里，等划方向那边接手）。

        子弹时间结束时还没划方向：卡用掉了 = 不用调朝向的单位放好了；卡还亮着 = 没放成或取消了。
        """
        while self._gesture_alive(gid):
            if self._fresh_bullet(release_seq) is False:
                verdict = self._judge_after_bullet(gid, unit, release_seq)
                if verdict == "gone":
                    return
                if verdict == "consumed" and unit:
                    with self._lock:
                        if self._gesture_id != gid:
                            return
                        action = self._record_deploy_locked(release_frame, unit, pos, None)
                        self._reset_gesture_locked()
                    self._emit(action)
                    return
                if verdict == "bright":
                    with self._lock:
                        if self._gesture_id != gid:
                            return
                        self._reset_gesture_locked()
                    logger.warning(
                        "录轴：%s 拖到 %s（第 %d 帧）后退出子弹时间但卡还亮着，判没放成或取消了，不记",
                        unit, pos, release_frame,
                    )
                    return
                if verdict == "unknown_unit":
                    with self._lock:
                        if self._gesture_id != gid:
                            return
                        self._reset_gesture_locked()
                    logger.warning(
                        "录轴：没认出拖的是哪张卡（%s，第 %d 帧），退出子弹时间后判不了成败，不记",
                        pos, release_frame,
                    )
                    return
                # verdict == "bullet_again"：又回到子弹时间（在调朝向），接着等
            self._wake.wait(self._poll_s)

    def _judge_after_bullet(self, gid: int, unit: str | None, release_seq: int) -> str:
        if not unit:
            return "unknown_unit"
        deadline = time.monotonic() + self._card_timeout_s
        while True:
            if not self._gesture_alive(gid):
                return "gone"
            if self._fresh_bullet(release_seq) is True:
                return "bullet_again"
            if self._card_consumed(unit) is True:
                return "consumed"
            if time.monotonic() >= deadline:
                return "bright"
            self._wake.wait(self._poll_s)

    def _known_names(self) -> list[str]:
        with self._lock:
            names = list(self._deployed_map.values())
        names += [d.unit for d in self._state_store.deployed() if d.unit]
        names += self._scope() or []
        return list(dict.fromkeys(n for n in names if n))

    def _read_panel_name(self, image: np.ndarray | None, panel: UnitPanel | None) -> str | None:
        """读左边面板上的干员名；和已部署 / 轴里用到的干员最多差 1 个字就当是他。"""
        if image is None or self._ocr_service is None:
            return None
        if panel is None:
            panel = self._look_panel(image)
        if panel is None:
            return None
        crop = panel.name_crop(image)
        if crop is None:
            return None
        try:
            read = _panel_name_line(self._ocr_service.read_line(crop))
        except Exception:
            logger.debug("read_line failed for panel name", exc_info=True)
            return None
        if not read:
            return None
        for known in self._known_names():
            if name_matches(read, known):
                return known
        return read

    def _skill_toggled(self, before: UnitPanel | None) -> bool:
        """点技能按钮后：按钮从 READY 变成 STOP、或从 STOP 变回 READY（面板没关也算点成了）。"""
        if before is None:
            return False
        now = self._look_panel(self._get_frame_fn())
        if now is None or now.button is None:
            return False
        return (before.ready and now.stop) or (before.stop and now.ready)

    def _judge_unit_action(
        self,
        kind: UnitButton,
        via: str,
        unit: str | None,
        pos: str | None,
        frame: int,
        seq: int,
        image: np.ndarray | None = None,
        panel: UnitPanel | None = None,
    ) -> None:
        """技能 / 撤退：KEY_CONFIRM 内退出子弹时间才算生效。"""
        what = _ACTION_LABEL[kind]
        if not unit:
            unit = (
                self._read_panel_name(image, panel)
                or self._current_ocr_name()
                or self._lookup_deployed_unit(pos)
            )
        who = unit or pos or "没认出是谁"
        deadline = time.monotonic() + KEY_CONFIRM
        while self._fresh_bullet(seq) is not False:
            if time.monotonic() >= deadline:
                if kind == "skill" and self._skill_toggled(panel):
                    break
                logger.warning(
                    "录轴：%s %s（%s，第 %d 帧）后 %.1f 秒内没退出子弹时间，判没生效，不记",
                    what, who, via, frame, KEY_CONFIRM,
                )
                return
            self._wake.wait(self._poll_s)

        if not unit and not pos:
            logger.warning(
                "录轴：%s（%s，第 %d 帧）生效了，但认不出是哪个干员（面板上的名字没读出来），不记",
                what, via, frame,
            )
            return

        with self._lock:
            action = AxisAction(frame=frame, kind=kind, unit=unit, pos=pos)
            if kind == "retreat":
                if pos and pos in self._deployed_map:
                    self._deployed_map.pop(pos, None)
                elif unit:
                    for k in [k for k, v in self._deployed_map.items() if v == unit]:
                        self._deployed_map.pop(k, None)
            self._recorded_count += 1
        logger.info("录轴：记下 %s %s（%s，第 %d 帧）", what, who, via, frame)
        self._emit(action)

