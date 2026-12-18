"""Unit & integration tests for automatic axis recording:
- MapProjector.nearest_pos (inverse projection)
- CardDetector.identify_card_at
- LowLevelInputListener event filtering & offline feed_event
- AxisRecorder state machine (deploy/cancel/skill/retreat/out-of-bounds)
- WwrRuntime start_recording / record_op / stop_recording integration
"""

from __future__ import annotations

import json
import logging
import queue
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from wwr.domain.axis import AxisAction
from wwr.domain.geometry import ViewportGeometry
from wwr.domain.state import (
    ClockSnapshot,
    DeployedUnit,
    FramePacket,
    HudSnapshot,
    OcrSnapshot,
    RoiTick,
)
from wwr.engine import AxisRecorder, BattleStateStore, WwrRuntime
from wwr.engine import recorder as recorder_mod
from wwr.engine import runtime_recording as runtime_recording_mod
from wwr.perception.card_detector import (
    FLAG_TEMPLATE_PATH,
    OPER_AVATAR_MOVE,
    OPER_CLICK_MOVE,
    CardDetector,
)
from wwr.perception.map_projector import MapProjector
from wwr.perception.unit_panel import UnitPanel
from wwr.platform.input_listener import (
    LLKHF_INJECTED,
    LLMHF_INJECTED,
    VK_E,
    VK_ESC,
    VK_Q,
    WM_KEYDOWN,
    WM_LBUTTONDOWN,
    WM_LBUTTONUP,
    WM_RBUTTONDOWN,
    LowLevelInputListener,
    RawInputEvent,
    filter_keyboard_event,
    filter_mouse_event,
)


def _make_sample_level(code: str = "1-7") -> dict[str, Any]:
    width, height = 10, 7
    tiles = []
    for i in range(height):
        row = []
        for j in range(width):
            if i == 0 or i == height - 1:
                tile = {"tileKey": "tile_wall", "heightType": 1, "buildableType": 2}
            elif i == 3 and j == 1:
                tile = {"tileKey": "tile_road", "heightType": 0, "buildableType": 1}
            else:
                tile = {"tileKey": "tile_floor", "heightType": 0, "buildableType": 0}
            row.append(tile)
        tiles.append(row)
    return {
        "code": code,
        "name": "暴君",
        "width": width,
        "height": height,
        "view": [
            [0.0, -5.0, -10.5],
            [1.0, -5.0, -10.5],
        ],
        "tiles": tiles,
    }


def _make_distinct_pattern(seed: int, size: int = 60) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(30, 220, size=(size, size, 3), dtype=np.uint8)
    cv2.circle(base, (size // 3, size // 3), size // 5, (240, 240, 240), -1)
    cv2.rectangle(base, (size // 2, size // 2), (size - 4, size - 4), (20, 20, 20), -1)
    return base


def _build_synthetic_card_frame(
    patterns: list[np.ndarray],
    *,
    width: int = 1280,
    height: int = 720,
) -> tuple[np.ndarray, list[tuple[float, float]]]:
    """Build a read-only frame with MAA-flagged cards in the bottom row."""
    flag_tpl = cv2.imread(FLAG_TEMPLATE_PATH, cv2.IMREAD_GRAYSCALE)
    assert flag_tpl is not None
    fh, fw = flag_tpl.shape[:2]

    # Build in 1280x720 bottom-aligned space first, then pad top if 16:10
    scaled_h = int(round(height * 1280.0 / float(width)))
    off_y = max(0, scaled_h - 720)
    canvas = np.full((max(720, scaled_h), 1280, 3), 20, dtype=np.uint8)

    click_ratios: list[tuple[float, float]] = []
    start_x = 800
    pitch = 119
    fy_std = 592
    for idx, pat in enumerate(patterns):
        fx = start_x + idx * pitch
        fy = fy_std + off_y
        canvas[fy : fy + fh, fx : fx + fw] = cv2.cvtColor(flag_tpl, cv2.COLOR_GRAY2BGR)
        cx0 = fx + OPER_CLICK_MOVE[0]
        cy0 = fy + OPER_CLICK_MOVE[1]
        cw = OPER_CLICK_MOVE[2]
        ch = OPER_CLICK_MOVE[3]
        ax = int(round(cx0 + OPER_AVATAR_MOVE[0]))
        ay = int(round(cy0 + OPER_AVATAR_MOVE[1]))
        canvas[ay : ay + 60, ax : ax + 60] = pat
        click_ratios.append(((cx0 + cw / 2.0) / 1280.0, (cy0 + ch / 2.0) / float(canvas.shape[0])))

    if (canvas.shape[1], canvas.shape[0]) != (width, height):
        frame = cv2.resize(canvas, (width, height), interpolation=cv2.INTER_CUBIC)
    else:
        frame = canvas
    frame.setflags(write=False)
    return frame, click_ratios


def _default_hud(seq: int = 1) -> HudSnapshot:
    return HudSnapshot(
        pkt_seq=seq,
        sample_ts=1.0,
        running=True,
        pause_drawn=True,
        speed_m=1.0,
        bullet=False,
        speed_drawn=True,
    )


def _set_frame(store: BattleStateStore, frame: int, *, seq: int = 1) -> None:
    store.update_tick(
        _default_hud(seq),
        ClockSnapshot(pkt_seq=seq, sample_ts=1.0, frame=frame, in_battle=True, running=True),
    )


def _set_hud(store: BattleStateStore, frame: int, *, seq: int, bullet: bool) -> None:
    """新的一张画面：帧号 + 倍速键是不是子弹时间。"""
    store.update_tick(
        HudSnapshot(
            pkt_seq=seq,
            sample_ts=float(seq),
            running=True,
            pause_drawn=True,
            speed_m=0.2 if bullet else 1.0,
            bullet=bullet,
            speed_drawn=True,
        ),
        ClockSnapshot(pkt_seq=seq, sample_ts=float(seq), frame=frame, in_battle=True, running=True),
    )


def _wait_until(pred: Any, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.005)
    return bool(pred())


class _FakeVerifier:
    """假的看卡：consumed=True 卡用掉了，False 还亮着，None 看不清；present=卡在不在待部署区。"""

    def __init__(self) -> None:
        self.consumed: bool | None = False
        self.present: bool | None = None

    def target_card_consumed(self, _frame: Any, _unit: Any, scope_units: Any = None) -> bool | None:
        return self.consumed

    def target_card_present(self, _frame: Any, _unit: Any, scope_units: Any = None) -> bool | None:
        return self.present


class _FakeLineOcr:
    """假的认字：read_line 固定返回 text，记下读过的图。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[np.ndarray] = []

    def read_line(self, img: np.ndarray) -> str:
        self.calls.append(img)
        return self.text

    def latest(self) -> OcrSnapshot:
        return OcrSnapshot()


PANEL_FIX = Path(__file__).resolve().parents[1] / "fixtures" / "unit_panel"


@pytest.fixture(autouse=True)
def _record_log_in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """录轴日志别写进真的 out/logs：记下开 / 关了几次。"""
    calls: list[str] = []

    def _start(prefix: str = "run") -> str:
        calls.append("start:" + prefix)
        return str(tmp_path / f"{prefix}.log")

    monkeypatch.setattr(runtime_recording_mod, "start_session_log", _start)
    monkeypatch.setattr(runtime_recording_mod, "stop_session_log", lambda: calls.append("stop"))
    return calls


class _FakeCaptureBus:
    def __init__(self, frame: np.ndarray, geom: ViewportGeometry) -> None:
        self.hwnd = 12345
        self.closed = False
        self._pkt = FramePacket(seq=1, timespan_s=1.0, mono_s=1.0, bgr=frame, geom=geom)
        self._queues: list[queue.Queue[RoiTick]] = []

    def latest(self) -> FramePacket:
        return self._pkt

    def set_frame(self, frame: np.ndarray) -> None:
        self._pkt = FramePacket(seq=self._pkt.seq + 1, timespan_s=1.0, mono_s=1.0, bgr=frame, geom=self._pkt.geom)

    def subscribe_ticks(self, maxsize: int = 256) -> queue.Queue[RoiTick]:
        q: queue.Queue[RoiTick] = queue.Queue(maxsize=maxsize)
        self._queues.append(q)
        return q

    def unsubscribe_ticks(self, q: queue.Queue[RoiTick]) -> None:
        if q in self._queues:
            self._queues.remove(q)

    def set_in_battle(self, _flag: bool) -> None:
        pass


# ---------------------------------------------------------------------------
# 1. MapProjector.nearest_pos tests
# ---------------------------------------------------------------------------
class TestMapProjectorNearestPos:
    def test_roundtrip_front_and_side_multiple_tiles(self) -> None:
        proj = MapProjector(_make_sample_level())
        for label in ("A1", "D2", "C5", "E8", "G10", "B3"):
            tile_pos, vf, vs = proj.query(label)

            hit_front = proj.nearest_pos(vf[0], vf[1], side=False)
            assert hit_front is not None
            assert hit_front[0] == label
            assert hit_front[1] == tile_pos
            assert hit_front[2] < 1e-6

            hit_side = proj.nearest_pos(vs[0], vs[1], side=True)
            assert hit_side is not None
            assert hit_side[0] == label
            assert hit_side[1] == tile_pos
            assert hit_side[2] < 1e-6

            # Small jitter still snaps to the same tile
            jitter_hit = proj.nearest_pos(vs[0] + 0.005, vs[1] - 0.004, side=True)
            assert jitter_hit is not None
            assert jitter_hit[0] == label

    def test_out_of_max_dist_returns_none(self) -> None:
        proj = MapProjector(_make_sample_level())
        assert proj.nearest_pos(0.0, 0.0, side=False, max_dist=0.05) is None
        assert proj.nearest_pos(2.5, 2.5, side=True) is None


# ---------------------------------------------------------------------------
# 2. CardDetector.identify_card_at tests
# ---------------------------------------------------------------------------
class TestCardDetectorIdentifyAt:
    def test_identifies_clicked_card_with_custom_bindings(self) -> None:
        pat_a = _make_distinct_pattern(11, 60)
        pat_b = _make_distinct_pattern(22, 60)
        frame, clicks = _build_synthetic_card_frame([pat_a, pat_b], width=1280, height=720)

        det = CardDetector(mapping={})
        det.bind_custom_template("桃金娘", pat_a)
        det.bind_custom_template("银灰", pat_b)

        assert det.identify_card_at(frame, clicks[0][0], clicks[0][1]) == "桃金娘"
        assert det.identify_card_at(frame, clicks[1][0], clicks[1][1]) == "银灰"
        # Slight offset within card bounds still matches
        assert det.identify_card_at(frame, clicks[0][0] + 0.01, clicks[0][1] - 0.02) == "桃金娘"
        # Clicking far away from cards returns None
        assert det.identify_card_at(frame, 0.10, 0.90) is None
        assert det.identify_card_at(frame, clicks[0][0], 0.30) is None

    def test_bind_card_at_click_crops_that_card(self) -> None:
        # _make_distinct_pattern 生成的图结构一样（白圆 + 黑方块），互相能配到 0.9，这里换两张明显不同的
        pat_a = np.zeros((60, 60, 3), np.uint8)
        pat_a[:, :30] = 230
        pat_b = np.zeros((60, 60, 3), np.uint8)
        pat_b[::10] = 230
        pat_b[:, ::10] = 230
        frame, clicks = _build_synthetic_card_frame([pat_a, pat_b], width=1920, height=1080)

        det = CardDetector(mapping={}, cache_path="")
        # 点卡上偏一点也算这张
        info = det.bind_card_at("新皮肤", frame, clicks[1][0] + 0.005, clicks[1][1] - 0.01)
        assert (info["index"], info["count"], info["other_index"]) == (2, 2, 1)
        assert info["own_score"] > 0.95
        assert info["other_score"] < 0.78
        assert info["similar"] is False
        assert det.list_custom_bindings() == ["新皮肤"]
        # 绑上的是第 2 张：认得出第 2 张，第 1 张不会认成它
        assert det.identify_card_at(frame, clicks[1][0], clicks[1][1]) == "新皮肤"
        assert det.identify_card_at(frame, clicks[0][0], clicks[0][1]) is None

    def test_bind_card_at_two_identical_cards_warns_but_still_binds(self) -> None:
        pat = np.zeros((60, 60, 3), np.uint8)
        pat[:, :30] = 230
        frame, clicks = _build_synthetic_card_frame([pat, pat])
        det = CardDetector(mapping={}, cache_path="")
        info = det.bind_card_at("棋子", frame, clicks[0][0], clicks[0][1])
        assert info["similar"] is True
        assert info["other_index"] == 2
        assert det.list_custom_bindings() == ["棋子"]

    def test_bind_card_at_single_card_has_no_other(self) -> None:
        frame, clicks = _build_synthetic_card_frame([_make_distinct_pattern(11, 60)])
        det = CardDetector(mapping={}, cache_path="")
        info = det.bind_card_at("新皮肤", frame, clicks[0][0], clicks[0][1])
        assert info["count"] == 1
        assert info["other_score"] is None and info["other_index"] is None
        assert info["similar"] is False

    def test_bind_card_at_off_card_raises_and_binds_nothing(self) -> None:
        frame, clicks = _build_synthetic_card_frame([_make_distinct_pattern(11, 60)])
        det = CardDetector(mapping={}, cache_path="")
        with pytest.raises(ValueError, match="没认出"):
            det.bind_card_at("新皮肤", frame, 0.10, 0.90)
        with pytest.raises(ValueError, match="没认出"):
            det.bind_card_at("新皮肤", frame, clicks[0][0], 0.30)
        assert det.list_custom_bindings() == []

    def test_16_10_frame_and_empty_templates_safe(self) -> None:
        pat_a = _make_distinct_pattern(33, 60)
        frame_16_10, clicks = _build_synthetic_card_frame([pat_a], width=1920, height=1200)

        # Empty detector with no custom bindings and non-existent cache must not crash
        empty_det = CardDetector(mapping={}, cache_path="")
        assert empty_det.identify_card_at(frame_16_10, clicks[0][0], clicks[0][1]) is None

        empty_det.bind_custom_template("玛恩纳", pat_a)
        assert empty_det.identify_card_at(frame_16_10, clicks[0][0], clicks[0][1]) == "玛恩纳"


# ---------------------------------------------------------------------------
# 3. LowLevelInputListener filtering & offline feed tests
# ---------------------------------------------------------------------------
class TestInputListenerFilter:
    def test_skips_injected_events_and_filters_vks(self) -> None:
        # Non-injected mouse events pass
        ev = filter_mouse_event(WM_LBUTTONDOWN, 100, 200, 0, 1.5)
        assert ev == RawInputEvent(kind="lbutton_down", x=100, y=200, vk=0, ts=1.5)
        assert filter_mouse_event(WM_LBUTTONUP, 120, 210, 0, 1.6) == RawInputEvent(
            kind="lbutton_up", x=120, y=210, vk=0, ts=1.6
        )
        assert filter_mouse_event(WM_RBUTTONDOWN, 130, 220, 0, 1.7) == RawInputEvent(
            kind="rbutton_down", x=130, y=220, vk=0, ts=1.7
        )
        # Injected mouse event must be ignored
        assert filter_mouse_event(WM_LBUTTONDOWN, 100, 200, LLMHF_INJECTED, 1.5) is None
        # Unrelated mouse message (WM_MOUSEMOVE=0x0200) ignored
        assert filter_mouse_event(0x0200, 100, 200, 0, 1.5) is None

        # Observed keys pass
        assert filter_keyboard_event(WM_KEYDOWN, VK_E, 0, 2.0) == RawInputEvent(
            kind="key_down", vk=VK_E, ts=2.0
        )
        assert filter_keyboard_event(WM_KEYDOWN, VK_Q, 0, 2.0) == RawInputEvent(
            kind="key_down", vk=VK_Q, ts=2.0
        )
        assert filter_keyboard_event(WM_KEYDOWN, VK_ESC, 0, 2.0) == RawInputEvent(
            kind="key_down", vk=VK_ESC, ts=2.0
        )
        # Injected key must be ignored
        assert filter_keyboard_event(WM_KEYDOWN, VK_E, LLKHF_INJECTED, 2.0) is None
        # Unobserved key ignored
        assert filter_keyboard_event(WM_KEYDOWN, ord("A"), 0, 2.0) is None
        # Key-up ignored
        assert filter_keyboard_event(0x0101, VK_E, 0, 2.0) is None

    def test_offline_listener_feed_event(self) -> None:
        seen: list[RawInputEvent] = []
        listener = LowLevelInputListener(on_event=seen.append, install_hooks=False)
        assert listener.start() is True
        assert listener.running is True
        sample = RawInputEvent(kind="lbutton_up", x=50, y=60, ts=3.0)
        listener.feed_event(sample)
        assert seen == [sample]
        listener.stop()
        assert listener.running is False


# ---------------------------------------------------------------------------
# 4. AxisRecorder state machine tests
# ---------------------------------------------------------------------------
class TestAxisRecorderStateMachine:
    def _make_harness(
        self, *, left: int = 100, top: int = 50, with_projector: bool = True, ocr_service: Any = None
    ) -> dict[str, Any]:
        pat_myrtle = _make_distinct_pattern(101, 60)
        pat_silver = _make_distinct_pattern(202, 60)
        frame, clicks = _build_synthetic_card_frame([pat_myrtle, pat_silver], width=1280, height=720)
        geom = ViewportGeometry.from_16_9(1280, 720, left=left, top=top)
        proj = MapProjector(_make_sample_level())

        det = CardDetector(mapping={}, cache_path="")
        det.bind_custom_template("桃金娘", pat_myrtle)
        det.bind_custom_template("银灰", pat_silver)

        store = BattleStateStore()
        _set_frame(store, 120)

        emitted: list[AxisAction] = []
        verifier = _FakeVerifier()
        frame_ref = [frame]
        recorder = AxisRecorder(
            state_store=store,
            get_frame_fn=lambda: frame_ref[0],
            get_geom_fn=lambda: geom,
            card_detector=det,
            projector_fn=(lambda: proj) if with_projector else (lambda: None),
            ocr_service=ocr_service,
            on_action=emitted.append,
            verifier=verifier,  # type: ignore[arg-type]
            card_timeout_s=0.15,
            poll_s=0.005,
        )
        return {
            "verifier": verifier,
            "recorder": recorder,
            "store": store,
            "geom": geom,
            "proj": proj,
            "clicks": clicks,
            "emitted": emitted,
            "frame_ref": frame_ref,
        }

    @pytest.mark.parametrize(
        ("dx", "dy", "expected_dir"),
        [
            (90, 5, "right"),
            (-5, -90, "up"),
            (-90, 10, "left"),
            (5, 90, "down"),
        ],
    )
    def test_deploy_four_directions(self, dx: int, dy: int, expected_dir: str) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        geom: ViewportGeometry = h["geom"]
        proj: MapProjector = h["proj"]
        card_rx, card_ry = h["clicks"][0]

        _, _, vs = proj.query("D2")
        cx, cy = geom.map_ratio_to_screen(card_rx, card_ry)
        tx, ty = geom.map_ratio_to_screen(vs[0], vs[1])

        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        assert rec.state == "DRAGGING_CARD"

        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"

        h["verifier"].consumed = True
        rec.process_event(RawInputEvent("lbutton_down", x=tx, y=ty))
        assert rec.process_event(RawInputEvent("lbutton_up", x=tx + dx, y=ty + dy)) is None
        assert rec.state == "IDLE"
        assert rec.wait_judges()

        assert len(h["emitted"]) == 1
        action = h["emitted"][0]
        assert action.kind == "deploy"
        assert action.frame == 120
        assert action.unit == "桃金娘"
        assert action.pos == "D2"
        assert action.dir == expected_dir
        assert rec.recorded_count == 1
        assert rec.deployed_map["D2"] == "桃金娘"
        assert len(h["emitted"]) == 1

    def test_cancel_during_orient_by_rclick_esc_and_top_cancel(self) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        geom: ViewportGeometry = h["geom"]
        proj: MapProjector = h["proj"]
        card_rx, card_ry = h["clicks"][1]
        _, _, vs = proj.query("C5")
        cx, cy = geom.map_ratio_to_screen(card_rx, card_ry)
        tx, ty = geom.map_ratio_to_screen(vs[0], vs[1])
        cancel_x, cancel_y = geom.map_ratio_to_screen(0.636, 0.045)

        # 1. Cancel via right-click
        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"
        rec.process_event(RawInputEvent("rbutton_down", x=tx, y=ty))
        assert rec.state == "IDLE"

        # 2. Cancel via ESC
        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"
        rec.process_event(RawInputEvent("key_down", vk=VK_ESC))
        assert rec.state == "IDLE"

        # 3. Cancel via top cancel zone click
        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"
        rec.process_event(RawInputEvent("lbutton_down", x=cancel_x, y=cancel_y))
        rec.process_event(RawInputEvent("lbutton_up", x=cancel_x, y=cancel_y))
        assert rec.state == "IDLE"

        assert h["emitted"] == []
        assert rec.recorded_count == 0

    def test_skill_and_retreat_from_deployed_tile(self) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        store: BattleStateStore = h["store"]
        geom: ViewportGeometry = h["geom"]
        proj: MapProjector = h["proj"]

        # Deploy 桃金娘 on D2 at frame 120
        card_rx, card_ry = h["clicks"][0]
        _, vf, vs = proj.query("D2")
        cx, cy = geom.map_ratio_to_screen(card_rx, card_ry)
        tx_side, ty_side = geom.map_ratio_to_screen(vs[0], vs[1])
        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        rec.process_event(RawInputEvent("lbutton_up", x=tx_side, y=ty_side))
        h["verifier"].consumed = True
        rec.process_event(RawInputEvent("lbutton_down", x=tx_side, y=ty_side))
        rec.process_event(RawInputEvent("lbutton_up", x=tx_side + 80, y=ty_side))
        assert rec.wait_judges()

        # 第 300 帧：点 D2 选中（进子弹时间）再按 E，之后退出子弹时间 -> 记技能
        tx_front, ty_front = geom.map_ratio_to_screen(vf[0], vf[1])
        rec.process_event(RawInputEvent("lbutton_down", x=tx_front, y=ty_front))
        rec.process_event(RawInputEvent("lbutton_up", x=tx_front + 3, y=ty_front - 2))
        _set_hud(store, 300, seq=10, bullet=True)
        assert rec.process_event(RawInputEvent("key_down", vk=VK_E)) is None
        _set_hud(store, 301, seq=11, bullet=False)
        assert rec.wait_judges()

        skill_act = h["emitted"][-1]
        assert (skill_act.kind, skill_act.frame, skill_act.unit, skill_act.pos) == ("skill", 300, "桃金娘", "D2")

        # 没重新选中就再按 E：不记
        rec.process_event(RawInputEvent("key_down", vk=VK_E))
        assert rec.wait_judges()
        assert len(h["emitted"]) == 2

        # 第 450 帧：点 D2 再按 Q，退出子弹时间、卡回到待部署区 -> 记撤退
        rec.process_event(RawInputEvent("lbutton_down", x=tx_front, y=ty_front))
        rec.process_event(RawInputEvent("lbutton_up", x=tx_front, y=ty_front))
        _set_hud(store, 450, seq=12, bullet=True)
        h["verifier"].present = True
        rec.process_event(RawInputEvent("key_down", vk=VK_Q))
        _set_hud(store, 451, seq=13, bullet=False)
        assert rec.wait_judges()

        retreat_act = h["emitted"][-1]
        assert (retreat_act.kind, retreat_act.frame, retreat_act.unit, retreat_act.pos) == (
            "retreat", 450, "桃金娘", "D2",
        )
        assert "D2" not in rec.deployed_map
        assert rec.recorded_count == 3

    def test_ocr_fallback_and_outside_window_clicks_ignored(self) -> None:
        h = self._make_harness(left=200, top=100)
        rec: AxisRecorder = h["recorder"]
        store: BattleStateStore = h["store"]

        # Clicks outside [200..1480) x [100..820) must be completely ignored
        rec.process_event(RawInputEvent("lbutton_down", x=50, y=50))
        rec.process_event(RawInputEvent("lbutton_up", x=50, y=50))
        rec.process_event(RawInputEvent("lbutton_down", x=1600, y=900))
        rec.process_event(RawInputEvent("lbutton_up", x=1600, y=900))
        assert rec.state == "IDLE"
        assert rec.process_event(RawInputEvent("key_down", vk=VK_E)) is None
        assert rec.wait_judges()
        assert h["emitted"] == []

        # OCR name fallback allows E even without prior deploy in deployed_map
        store.update_ocr(OcrSnapshot(seq=1, name="能天使"))
        _set_hud(store, 200, seq=5, bullet=True)
        rec.process_event(RawInputEvent("key_down", vk=VK_E))
        _set_hud(store, 201, seq=6, bullet=False)
        assert rec.wait_judges()
        act = h["emitted"][-1]
        assert act.kind == "skill"
        assert act.unit == "能天使"


# ---------------------------------------------------------------------------
# 4a. 录轴：鼠标点技能 / 撤退按钮、E / Q 都看画面判（用户 2026-12-17 定）
# ---------------------------------------------------------------------------
class TestAxisRecorderUnitButtons:
    """按钮位置在画面上找（unit_panel）；测试图是 1-7 选中望（READY）/ 选中 Castle-3（没技能），缩到 1280x720。"""

    _make_harness = TestAxisRecorderStateMachine._make_harness
    # wang_ready_1920.png 缩到 1280x720 后：撤退图标、技能按钮的中心（内容区像素）
    RETREAT = (596, 212)
    SKILL = (882, 428)

    def _harness(self, fixture: str = "wang_ready_1920.png", **kw: Any) -> dict[str, Any]:
        h = self._make_harness(**kw)
        img = cv2.imdecode(np.fromfile(str(PANEL_FIX / fixture), np.uint8), cv2.IMREAD_COLOR)
        img = cv2.resize(img, (1280, 720), interpolation=cv2.INTER_AREA)
        img.setflags(write=False)
        h["frame_ref"][0] = img
        return h

    def _select(self, h: dict[str, Any], tile: str = "D2", *, frame: int = 300, seq: int = 10) -> None:
        """点地图选中格子上的干员；之后画面进子弹时间。"""
        rec: AxisRecorder = h["recorder"]
        _, vf, _ = h["proj"].query(tile)
        x, y = h["geom"].map_ratio_to_screen(vf[0], vf[1])
        _set_hud(h["store"], frame - 1, seq=seq - 1, bullet=False)
        rec.process_event(RawInputEvent("lbutton_down", x=x, y=y))
        rec.process_event(RawInputEvent("lbutton_up", x=x, y=y))
        _set_hud(h["store"], frame, seq=seq, bullet=True)

    def _click(self, h: dict[str, Any], px: tuple[int, int]) -> None:
        rec: AxisRecorder = h["recorder"]
        x, y = h["geom"].content_px_to_screen(*px)
        rec.process_event(RawInputEvent("lbutton_down", x=x, y=y))
        rec.process_event(RawInputEvent("lbutton_up", x=x + 2, y=y + 1))

    def _with_deployed(self, h: dict[str, Any]) -> None:
        h["recorder"]._deployed_map["D2"] = "桃金娘"

    def test_click_skill_button_with_ready_then_bullet_exit_records_skill(self) -> None:
        h = self._harness()
        self._with_deployed(h)
        self._select(h)
        self._click(h, self.SKILL)
        _set_hud(h["store"], 301, seq=11, bullet=False)
        assert h["recorder"].wait_judges()
        act = h["emitted"][-1]
        assert (act.kind, act.frame, act.unit, act.pos) == ("skill", 300, "桃金娘", "D2")
        assert h["recorder"].recorded_count == 1

    def test_click_skill_button_but_bullet_stays_not_recorded(self, caplog: pytest.LogCaptureFixture) -> None:
        h = self._harness()
        self._with_deployed(h)
        self._select(h)
        with caplog.at_level(logging.WARNING, logger="wwr.engine.recorder"):
            self._click(h, self.SKILL)
            _set_hud(h["store"], 301, seq=11, bullet=True)  # 还在子弹时间：没生效
            assert h["recorder"].wait_judges()
        assert h["emitted"] == []
        assert "没退出子弹时间" in caplog.text

    def test_skill_button_turning_stop_counts_even_if_panel_stays(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 点完技能面板没关（还在子弹时间），但按钮从 READY 变成了 STOP：也算开了技能
        h = self._harness()
        self._with_deployed(h)
        self._select(h)
        self._click(h, self.SKILL)
        stop_panel = UnitPanel(
            scale=1.23, origin=0.0, bar=334.0, width=1280, height=720,
            retreat=(596.0, 212.0), button=(878.0, 424.0), stop=True,
        )
        monkeypatch.setattr(recorder_mod, "find_unit_panel", lambda _f: stop_panel)
        _set_hud(h["store"], 301, seq=11, bullet=True)
        assert h["recorder"].wait_judges()
        assert [(a.kind, a.unit) for a in h["emitted"]] == [("skill", "桃金娘")]

    def test_click_skill_spot_of_unit_without_skill_not_recorded(self, caplog: pytest.LogCaptureFixture) -> None:
        # Castle-3 没技能：那个位置是空地，点了不记
        h = self._harness("castle3_no_skill_1278.png")
        self._with_deployed(h)
        self._select(h)
        with caplog.at_level(logging.WARNING, logger="wwr.engine.recorder"):
            self._click(h, (int(829 * 1280 / 1278), 395))
            _set_hud(h["store"], 301, seq=11, bullet=False)
            assert h["recorder"].wait_judges()
        assert h["emitted"] == []
        assert "READY / STOP" in caplog.text

    def test_click_button_spot_when_nothing_selected_is_plain_click(self) -> None:
        h = self._harness()
        self._with_deployed(h)
        _set_hud(h["store"], 300, seq=10, bullet=False)  # 没在子弹时间 = 没选中干员
        self._click(h, self.SKILL)
        _set_hud(h["store"], 301, seq=11, bullet=False)
        assert h["recorder"].wait_judges()
        assert h["emitted"] == []

    def test_drag_off_button_or_attack_range_button_not_recorded(self) -> None:
        h = self._harness()
        self._with_deployed(h)
        self._select(h)
        rec: AxisRecorder = h["recorder"]
        x, y = h["geom"].content_px_to_screen(*self.SKILL)
        rec.process_event(RawInputEvent("lbutton_down", x=x, y=y))
        rec.process_event(RawInputEvent("lbutton_up", x=x + 100, y=y + 60))  # 按在按钮上拖走了
        # 技能按钮右边的"显示攻击范围"方格按钮（1920 宽下约 (1510,614)）
        gx, gy = h["geom"].content_px_to_screen(1007, 409)
        rec.process_event(RawInputEvent("lbutton_down", x=gx, y=gy))
        rec.process_event(RawInputEvent("lbutton_up", x=gx, y=gy))
        _set_hud(h["store"], 301, seq=11, bullet=False)
        assert rec.wait_judges()
        assert h["emitted"] == []

    def test_click_retreat_button_records_without_card_back(self) -> None:
        h = self._harness()
        self._with_deployed(h)
        self._select(h, frame=450)
        self._click(h, self.RETREAT)
        _set_hud(h["store"], 451, seq=11, bullet=False)
        assert h["recorder"].wait_judges()
        act = h["emitted"][-1]
        assert (act.kind, act.frame, act.unit, act.pos) == ("retreat", 450, "桃金娘", "D2")
        assert "D2" not in h["recorder"].deployed_map

    def test_retreat_does_not_require_card_back(self, caplog: pytest.LogCaptureFixture) -> None:
        h = self._harness()
        self._with_deployed(h)
        self._select(h, frame=450)
        h["verifier"].present = False
        with caplog.at_level(logging.WARNING, logger="wwr.engine.recorder"):
            self._click(h, self.RETREAT)
            _set_hud(h["store"], 451, seq=11, bullet=False)
            assert h["recorder"].wait_judges()
        assert [(a.kind, a.unit) for a in h["emitted"]] == [("retreat", "桃金娘")]
        assert "D2" not in h["recorder"].deployed_map
        assert "卡回到待部署区" not in caplog.text

    def test_selected_unit_identified_at_selection_not_when_pressing_key(self) -> None:
        # 没地图时：点选进子弹时间就读面板名字；之后按 Q 不再临时认字
        ocr = _FakeLineOcr("桃金娘")
        h = self._harness(with_projector=False, ocr_service=ocr)
        h["store"].add_deployed(DeployedUnit(unit="桃金娘"))
        _set_hud(h["store"], 299, seq=9, bullet=False)
        x, y = h["geom"].content_px_to_screen(400, 400)
        rec: AxisRecorder = h["recorder"]
        rec.process_event(RawInputEvent("lbutton_down", x=x, y=y))
        rec.process_event(RawInputEvent("lbutton_up", x=x, y=y))
        _set_hud(h["store"], 300, seq=10, bullet=True)
        assert _wait_until(lambda: rec._selected_unit == "桃金娘")
        assert len(ocr.calls) == 1
        ocr.calls.clear()
        rec.process_event(RawInputEvent("key_down", vk=VK_Q))
        _set_hud(h["store"], 301, seq=11, bullet=False)
        assert rec.wait_judges()
        assert [(a.kind, a.unit) for a in h["emitted"]] == [("retreat", "桃金娘")]
        assert ocr.calls == []

    def test_selected_unit_prefers_ocr_over_deployed_map(self) -> None:
        # 先 OCR 读面板名字：面板上认出来的人优先于已部署表里的记录
        ocr = _FakeLineOcr("银灰")
        h = self._harness(ocr_service=ocr)
        h["recorder"]._deployed_map["D2"] = "桃金娘"
        self._select(h)
        rec: AxisRecorder = h["recorder"]
        assert _wait_until(lambda: rec._selected_unit == "银灰")
        assert len(ocr.calls) >= 1
        ocr.calls.clear()
        rec.process_event(RawInputEvent("key_down", vk=VK_Q))
        _set_hud(h["store"], 301, seq=11, bullet=False)
        assert rec.wait_judges()
        assert [(a.kind, a.unit, a.pos) for a in h["emitted"]] == [("retreat", "银灰", "D2")]
        assert ocr.calls == []

    def test_selected_unit_falls_back_to_deployed_map_when_ocr_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # OCR 读不出名字时退回已部署表
        monkeypatch.setattr(recorder_mod, "SELECT_IDENTIFY_TIMEOUT_S", 0.1)
        ocr = _FakeLineOcr("")
        h = self._harness(ocr_service=ocr)
        h["recorder"]._deployed_map["D2"] = "桃金娘"
        self._select(h)
        rec: AxisRecorder = h["recorder"]
        assert _wait_until(lambda: rec._selected_unit == "桃金娘")
        rec.process_event(RawInputEvent("key_down", vk=VK_Q))
        _set_hud(h["store"], 301, seq=11, bullet=False)
        assert rec.wait_judges()
        assert [(a.kind, a.unit, a.pos) for a in h["emitted"]] == [("retreat", "桃金娘", "D2")]

    def test_without_map_reads_name_from_panel(self) -> None:
        # 没关卡地图：点地图认不出格子，改读左边面板上的名字；读歪一个字也对得上已部署的干员
        ocr = _FakeLineOcr("桃金螂")
        h = self._harness(with_projector=False, ocr_service=ocr)
        h["store"].add_deployed(DeployedUnit(unit="桃金娘"))
        _set_hud(h["store"], 299, seq=9, bullet=False)
        x, y = h["geom"].content_px_to_screen(400, 400)
        h["recorder"].process_event(RawInputEvent("lbutton_down", x=x, y=y))
        h["recorder"].process_event(RawInputEvent("lbutton_up", x=x, y=y))
        _set_hud(h["store"], 300, seq=10, bullet=True)
        h["verifier"].present = True
        self._click(h, self.RETREAT)
        _set_hud(h["store"], 301, seq=11, bullet=False)
        assert h["recorder"].wait_judges()
        act = h["emitted"][-1]
        assert (act.kind, act.unit, act.pos) == ("retreat", "桃金娘", None)
        assert ocr.calls and ocr.calls[0].shape[0] >= 20  # 读的是名字那一行

    @pytest.mark.parametrize("read", ["望", " 望。", "W"])
    def test_without_map_single_char_name_is_kept(self, read: str) -> None:
        # 单字名（望、W）：panel_name 要求至少 2 个字，读面板名字那一行时要放行
        h = self._harness(with_projector=False, ocr_service=_FakeLineOcr(read))
        _set_hud(h["store"], 300, seq=10, bullet=True)
        self._click(h, self.SKILL)
        _set_hud(h["store"], 301, seq=11, bullet=False)
        assert h["recorder"].wait_judges()
        assert [(a.kind, a.unit) for a in h["emitted"]] == [("skill", read.strip(" 。"))]

    @pytest.mark.parametrize("read", ["5", "。"])
    def test_without_map_single_digit_or_noise_is_not_a_name(
        self, read: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        h = self._harness(with_projector=False, ocr_service=_FakeLineOcr(read))
        _set_hud(h["store"], 300, seq=10, bullet=True)
        with caplog.at_level(logging.WARNING, logger="wwr.engine.recorder"):
            self._click(h, self.SKILL)
            _set_hud(h["store"], 301, seq=11, bullet=False)
            assert h["recorder"].wait_judges()
        assert h["emitted"] == []
        assert "认不出是哪个干员" in caplog.text

    def test_without_map_and_unreadable_name_logs_reason(self, caplog: pytest.LogCaptureFixture) -> None:
        h = self._harness(with_projector=False, ocr_service=_FakeLineOcr(""))
        _set_hud(h["store"], 300, seq=10, bullet=True)
        with caplog.at_level(logging.WARNING, logger="wwr.engine.recorder"):
            self._click(h, self.SKILL)
            _set_hud(h["store"], 301, seq=11, bullet=False)
            assert h["recorder"].wait_judges()
        assert h["emitted"] == []
        assert "认不出是哪个干员" in caplog.text

    def test_press_e_without_bullet_not_recorded(self, caplog: pytest.LogCaptureFixture) -> None:
        h = self._make_harness()
        self._with_deployed(h)
        rec: AxisRecorder = h["recorder"]
        _, vf, _ = h["proj"].query("D2")
        x, y = h["geom"].map_ratio_to_screen(vf[0], vf[1])
        rec.process_event(RawInputEvent("lbutton_down", x=x, y=y))
        rec.process_event(RawInputEvent("lbutton_up", x=x, y=y))
        _set_hud(h["store"], 300, seq=10, bullet=False)  # 点了但游戏没选中
        with caplog.at_level(logging.WARNING, logger="wwr.engine.recorder"):
            rec.process_event(RawInputEvent("key_down", vk=VK_E))
            assert rec.wait_judges()
        assert h["emitted"] == []
        assert "没在子弹时间" in caplog.text


# ---------------------------------------------------------------------------
# 4b. 录轴看画面判部署（用户 2026-12-15 定）
# ---------------------------------------------------------------------------
class TestAxisRecorderDeployJudge:
    _make_harness = TestAxisRecorderStateMachine._make_harness

    def _drop(self, h: dict[str, Any], tile: str = "D2", card: int = 0) -> tuple[int, int]:
        """拖卡到格子上松手，返回格子在屏幕上的坐标。"""
        rec: AxisRecorder = h["recorder"]
        geom: ViewportGeometry = h["geom"]
        _, _, vs = h["proj"].query(tile)
        cx, cy = geom.map_ratio_to_screen(*h["clicks"][card])
        tx, ty = geom.map_ratio_to_screen(vs[0], vs[1])
        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"
        return tx, ty

    def test_swipe_but_card_still_bright_not_recorded(self, caplog: pytest.LogCaptureFixture) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        tx, ty = self._drop(h)
        h["verifier"].consumed = False
        with caplog.at_level(logging.WARNING, logger="wwr.engine.recorder"):
            rec.process_event(RawInputEvent("lbutton_down", x=tx, y=ty))
            rec.process_event(RawInputEvent("lbutton_up", x=tx + 90, y=ty))
            assert rec.wait_judges()
        assert h["emitted"] == []
        assert rec.recorded_count == 0
        assert rec.deployed_map == {}
        assert "判部署没成" in caplog.text

    def test_no_orient_unit_recorded_at_release_frame_without_dir(self) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        store: BattleStateStore = h["store"]
        self._drop(h)  # 第 120 帧松手
        h["verifier"].consumed = True
        _set_hud(store, 126, seq=2, bullet=False)  # 松手后退出子弹时间、卡用掉了
        assert _wait_until(lambda: len(h["emitted"]) == 1)
        act = h["emitted"][0]
        assert (act.frame, act.kind, act.unit, act.pos, act.dir) == (120, "deploy", "桃金娘", "D2", None)
        assert rec.state == "IDLE"
        assert rec.recorded_count == 1
        assert rec.deployed_map["D2"] == "桃金娘"

    def test_drop_failed_card_bright_after_bullet_not_recorded(self, caplog: pytest.LogCaptureFixture) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        store: BattleStateStore = h["store"]
        self._drop(h)
        h["verifier"].consumed = False
        with caplog.at_level(logging.WARNING, logger="wwr.engine.recorder"):
            _set_hud(store, 125, seq=2, bullet=False)
            assert _wait_until(lambda: rec.state == "IDLE")
            assert rec.wait_judges()
        assert h["emitted"] == []
        assert "没放成或取消了" in caplog.text

    def test_stale_hud_before_release_does_not_judge(self) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        self._drop(h)  # 松手时最新画面 seq=1、不是子弹时间：是旧画面，不能拿来判
        h["verifier"].consumed = False
        time.sleep(0.3)
        assert rec.state == "AWAITING_ORIENT"
        assert h["emitted"] == []

    def test_orient_unit_waits_in_bullet_then_swipe(self) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        store: BattleStateStore = h["store"]
        tx, ty = self._drop(h)
        h["verifier"].consumed = False  # 调朝向时卡还在
        _set_hud(store, 121, seq=2, bullet=True)
        time.sleep(0.3)
        assert rec.state == "AWAITING_ORIENT"
        assert h["emitted"] == []

        _set_hud(store, 122, seq=3, bullet=True)
        rec.process_event(RawInputEvent("lbutton_down", x=tx, y=ty))
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty - 90))
        h["verifier"].consumed = True
        assert rec.wait_judges()
        act = h["emitted"][0]
        assert (act.frame, act.unit, act.pos, act.dir) == (122, "桃金娘", "D2", "up")

    def test_cancel_orient_by_tapping_elsewhere(self, caplog: pytest.LogCaptureFixture) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        store: BattleStateStore = h["store"]
        tx, ty = self._drop(h)
        h["verifier"].consumed = False
        _set_hud(store, 121, seq=2, bullet=True)
        # 点地图别处（没拖开）：游戏取消部署、卡回到待部署区、退出子弹时间
        rec.process_event(RawInputEvent("lbutton_down", x=tx + 200, y=ty))
        rec.process_event(RawInputEvent("lbutton_up", x=tx + 200, y=ty))
        assert rec.state == "AWAITING_ORIENT"
        with caplog.at_level(logging.WARNING, logger="wwr.engine.recorder"):
            _set_hud(store, 123, seq=3, bullet=False)
            assert _wait_until(lambda: rec.state == "IDLE")
            assert rec.wait_judges()
        assert h["emitted"] == []
        assert "没放成或取消了" in caplog.text

    def test_last_counted_summon_card_gone_but_still_needs_orient(self) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        store: BattleStateStore = h["store"]
        tx, ty = self._drop(h)
        h["verifier"].consumed = True  # 次数用完，一松手卡就没了
        _set_hud(store, 121, seq=2, bullet=True)  # 但还在子弹时间里等调朝向
        time.sleep(0.3)
        assert rec.state == "AWAITING_ORIENT"
        assert h["emitted"] == []

        _set_hud(store, 124, seq=3, bullet=True)
        rec.process_event(RawInputEvent("lbutton_down", x=tx, y=ty))
        rec.process_event(RawInputEvent("lbutton_up", x=tx - 90, y=ty))
        assert rec.wait_judges()
        act = h["emitted"][0]
        assert (act.frame, act.dir) == (124, "left")
        assert rec.recorded_count == 1

    def test_bullet_ends_then_returns_keeps_waiting(self) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        store: BattleStateStore = h["store"]
        self._drop(h)
        h["verifier"].consumed = False
        _set_hud(store, 121, seq=2, bullet=False)  # 松手瞬间还没进调朝向的子弹时间
        _set_hud(store, 121, seq=3, bullet=True)
        time.sleep(0.3)
        assert rec.state == "AWAITING_ORIENT"
        assert h["emitted"] == []

    def test_repickup_card_while_awaiting_orient(self) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        geom: ViewportGeometry = h["geom"]
        self._drop(h, card=0)
        cx, cy = geom.map_ratio_to_screen(*h["clicks"][1])
        rec.process_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        assert rec.state == "DRAGGING_CARD"
        _, _, vs = h["proj"].query("C5")
        tx, ty = geom.map_ratio_to_screen(vs[0], vs[1])
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"
        h["verifier"].consumed = True
        rec.process_event(RawInputEvent("lbutton_down", x=tx, y=ty))
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty + 90))
        assert rec.wait_judges()
        assert [(a.unit, a.pos, a.dir) for a in h["emitted"]] == [("银灰", "C5", "down")]

    def test_unknown_card_not_recorded(self, caplog: pytest.LogCaptureFixture) -> None:
        h = self._make_harness()
        rec: AxisRecorder = h["recorder"]
        geom: ViewportGeometry = h["geom"]
        _, _, vs = h["proj"].query("D2")
        bx, by = geom.map_ratio_to_screen(0.10, 0.92)  # 卡牌栏高度、但那儿没有卡
        tx, ty = geom.map_ratio_to_screen(vs[0], vs[1])
        rec.process_event(RawInputEvent("lbutton_down", x=bx, y=by))
        rec.process_event(RawInputEvent("lbutton_up", x=tx, y=ty))
        assert rec.state == "AWAITING_ORIENT"
        h["verifier"].consumed = True
        with caplog.at_level(logging.WARNING, logger="wwr.engine.recorder"):
            rec.process_event(RawInputEvent("lbutton_down", x=tx, y=ty))
            rec.process_event(RawInputEvent("lbutton_up", x=tx + 90, y=ty))
            assert rec.wait_judges()
        assert h["emitted"] == []
        assert rec.state == "IDLE"
        assert "没认出" in caplog.text


# ---------------------------------------------------------------------------
# 5. WwrRuntime recording integration tests
# ---------------------------------------------------------------------------
class TestWwrRuntimeRecordingIntegration:
    def test_full_recording_lifecycle_and_events(self, tmp_path: Path) -> None:
        levels_file = tmp_path / "levels.json"
        levels_file.write_text(json.dumps([_make_sample_level("1-7")]), encoding="utf-8")

        pat_myrtle = _make_distinct_pattern(501, 60)
        frame, clicks = _build_synthetic_card_frame([pat_myrtle], width=1280, height=720)
        geom = ViewportGeometry.from_16_9(1280, 720, left=0, top=0)
        bus = _FakeCaptureBus(frame, geom)
        det = CardDetector(mapping={}, cache_path="")
        det.bind_custom_template("桃金娘", pat_myrtle)
        listener = LowLevelInputListener(install_hooks=False)

        rt = WwrRuntime(
            axes_dir=str(tmp_path / "axes"),
            levels_path=str(levels_file),
            capture_bus=bus,  # type: ignore[arg-type]
            card_detector=det,
            input_listener=listener,
            enable_hotkeys=False,
            auto_discover_window=False,
        )

        events: list[tuple[str, dict[str, Any]]] = []
        rt.event_bus.subscribe(lambda ev: events.append((ev.kind, dict(ev.data))))

        # Create axis for stage 1-7 so projector is resolved
        rt.new_axis("录轴测试", "1-7")
        _set_frame(rt.state_store, 90, seq=1)

        # Start recording
        start_res = rt.start_recording()
        assert start_res == {"recording": True, "recorded_count": 0}
        assert rt.get_state_dict()["recording"] is True
        assert rt.get_state_dict()["recorded_count"] == 0
        assert any(kind == "record_start" for kind, _ in events)

        # Feed a full deploy gesture for 桃金娘 -> D2 facing right
        proj = MapProjector(_make_sample_level("1-7"))
        _, vf, vs = proj.query("D2")
        cx, cy = geom.map_ratio_to_screen(clicks[0][0], clicks[0][1])
        tx_side, ty_side = geom.map_ratio_to_screen(vs[0], vs[1])
        listener.feed_event(RawInputEvent("lbutton_down", x=cx, y=cy))
        listener.feed_event(RawInputEvent("lbutton_up", x=tx_side, y=ty_side))
        listener.feed_event(RawInputEvent("lbutton_down", x=tx_side, y=ty_side))
        listener.feed_event(RawInputEvent("lbutton_up", x=tx_side + 85, y=ty_side))
        # 部署成功：卡牌栏里只剩别的卡
        other_frame, _ = _build_synthetic_card_frame([255 - pat_myrtle], width=1280, height=720)
        bus.set_frame(other_frame)
        recorder = rt.axis_recorder
        assert recorder is not None
        assert recorder.wait_judges()

        # 第 210 帧：点 D2 选中（进子弹时间）+ E，之后退出子弹时间 -> 技能
        tx_front, ty_front = geom.map_ratio_to_screen(vf[0], vf[1])
        listener.feed_event(RawInputEvent("lbutton_down", x=tx_front, y=ty_front))
        listener.feed_event(RawInputEvent("lbutton_up", x=tx_front, y=ty_front))
        _set_hud(rt.state_store, 210, seq=2, bullet=True)
        listener.feed_event(RawInputEvent("key_down", vk=VK_E))
        _set_hud(rt.state_store, 211, seq=3, bullet=False)
        assert recorder.wait_judges()

        # 第 350 帧：点 D2 + Q，退出子弹时间、桃金娘的卡回到卡牌栏 -> 撤退
        listener.feed_event(RawInputEvent("lbutton_down", x=tx_front, y=ty_front))
        listener.feed_event(RawInputEvent("lbutton_up", x=tx_front, y=ty_front))
        _set_hud(rt.state_store, 350, seq=4, bullet=True)
        listener.feed_event(RawInputEvent("key_down", vk=VK_Q))
        bus.set_frame(frame)
        _set_hud(rt.state_store, 351, seq=5, bullet=False)
        assert recorder.wait_judges()

        state = rt.get_state_dict()
        assert state["recording"] is True
        assert state["recorded_count"] == 3
        actions = state["axis"]["actions"]
        assert [(a["frame"], a["kind"], a["unit"], a["pos"], a["dir"]) for a in actions] == [
            (90, "deploy", "桃金娘", "D2", "right"),
            (210, "skill", "桃金娘", "D2", None),
            (350, "retreat", "桃金娘", "D2", None),
        ]
        # After retreat, deployed list in BattleStateStore is empty again
        assert state["deployed"] == []

        record_ops = [data for kind, data in events if kind == "record_op"]
        assert len(record_ops) == 3
        assert [op["recorded_count"] for op in record_ops] == [1, 2, 3]
        assert record_ops[0]["action"]["kind"] == "deploy"

        # Stop recording
        stop_res = rt.stop_recording()
        assert stop_res == {"recording": False, "recorded_count": 3}
        assert rt.get_state_dict()["recording"] is False
        assert any(kind == "record_stop" for kind, _ in events)

        # Events arriving after stop must be ignored
        listener.feed_event(RawInputEvent("key_down", vk=VK_E))
        assert rt.get_state_dict()["recorded_count"] == 3

        rt.shutdown()

    def test_start_recording_reloads_map_and_writes_log(
        self, tmp_path: Path, _record_log_in_tmp: list[str]
    ) -> None:
        # 启动时的资源检查会把 _current_projector 清成 None：开始录轴要按关卡代号重新加载
        levels_file = tmp_path / "levels.json"
        levels_file.write_text(json.dumps([_make_sample_level("1-7")]), encoding="utf-8")
        rt = WwrRuntime(
            axes_dir=str(tmp_path / "axes"),
            levels_path=str(levels_file),
            input_listener=LowLevelInputListener(install_hooks=False),
            enable_hotkeys=False,
            auto_discover_window=False,
        )
        rt.new_axis("录轴测试", "1-7")
        rt._current_projector = None
        rt.start_recording()
        assert rt._axis_recorder is not None
        assert rt._axis_recorder._projector_fn() is not None
        rt.stop_recording()
        assert _record_log_in_tmp == ["start:record", "stop"]
        rt.shutdown()

    def test_start_recording_auto_creates_axis_and_blocks_while_running(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        listener = LowLevelInputListener(install_hooks=False)
        rt = WwrRuntime(
            axes_dir=str(tmp_path / "axes"),
            input_listener=listener,
            enable_hotkeys=False,
            auto_discover_window=False,
        )
        # Auto-create axis if none loaded
        res = rt.start_recording()
        assert res["recording"] is True
        assert rt.get_state_dict()["axis"] is not None
        rt.shutdown()
        assert rt.is_recording is False

        # Reject start_recording while axis is running
        monkeypatch.setattr(WwrRuntime, "is_running", property(lambda _self: True))
        with pytest.raises(RuntimeError, match="轴正在运行中"):
            rt.start_recording()


def test_record_cap_strip_saves_early_refill_frames_once(tmp_path) -> None:
    """开局 10 圈回费前后几帧的费用条原图存成 PNG；同一张不重复存，别的帧不存。"""
    from dataclasses import replace as _replace

    import numpy as np

    from tests.unit.test_clocks import make_bar_strip, make_tick
    from wwr.domain.state import ClockSnapshot
    from wwr.io.run_recorder import RunRecorder

    rec = RunRecorder(str(tmp_path / "run"))
    base = ClockSnapshot(pkt_seq=1, sample_ts=1.0, frame=60, in_battle=True, running=False,
                         bullet=True, bar_width=0, cap_diff=-5.1)
    strip = make_bar_strip(0)
    rec.record_cap_strip(make_tick(1, 1.0, bar_strip=strip), base)
    rec.record_cap_strip(make_tick(2, 1.1, bar_strip=strip), _replace(base, pkt_seq=2))  # 同一张
    rec.record_cap_strip(make_tick(3, 1.2, bar_strip=make_bar_strip(5)), _replace(base, frame=62))
    rec.record_cap_strip(make_tick(4, 1.3, bar_strip=make_bar_strip(80)), _replace(base, frame=75))
    rec.record_cap_strip(make_tick(5, 1.4, bar_strip=make_bar_strip(0)), _replace(base, frame=360))
    rec.close()
    files = sorted(p.name for p in (tmp_path / "run" / "cap_strips").iterdir())
    assert len(files) == 2
    assert files[0].startswith("0001_seq1_f60_w0_run0_bul1_x1_cap-5.1")
    import cv2

    img = cv2.imdecode(np.fromfile(str(tmp_path / "run" / "cap_strips" / files[0]), np.uint8),
                       cv2.IMREAD_UNCHANGED)
    assert img.shape == strip.shape and np.array_equal(img, strip)
