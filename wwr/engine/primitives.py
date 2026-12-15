"""Battle-tested action execution primitives with injectable I/O and 手动暂停中断 safety.

Preserves all field-verified invariants from legacy `wwr/core/executor.py`:
- Multi-anchor `ViewportGeometry` coordinate conversion (16:9 & 16:10, top/bottom/map).
- Visual HUD pause/resume with `PAUSE_TRUST_S=1.5` trust window preventing visual-lag double toggle.
- Rightmost-card-first bullet-time entry (recording `entry_card_is_target`) and fresh-sample-guarded exit.
- Two-stage deploy drag with 手动暂停中断 defense:
  * During card drag -> lift finger in-place (`"f6"`).
  * During direction drag -> NEVER lift mid-drag; reverse-drag along visited points back to start, then lift (`"f6"`).
- Real Win32 mouse click for Squad "Start Operation" button (`click_start_operation`) and cursor parking (`park_cursor`).
- All waits use `wwr.platform.timing.hybrid_sleep` (no long pure-Python busy-spin loops).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from typing import Any

import numpy as np

from wwr.domain.axis import parse_direction
from wwr.domain.geometry import REF_HEIGHT, REF_WIDTH, ViewportGeometry
from wwr.domain.state import DeployedUnit, FramePacket
from wwr.platform import input_win32 as _default_input_win32
from wwr.platform.input_gate import note_next_input, note_state
from wwr.platform.timing import hybrid_sleep, wait_until

from .event_bus import EventBus
from .state_store import BattleStateStore
from .verifier import ActionVerifier

logger = logging.getLogger("wwr.engine.primitives")

# ---- Normalized 16:9 Reference Coordinates ----
PAUSE_RATIO: tuple[float, float] = (0.945, 0.075)
PAUSE_LEFT_RATIO: tuple[float, float] = (0.9400, 0.0700)
PAUSE_RIGHT_RATIO: tuple[float, float] = (0.9650, 0.0700)
PAUSE_BUTTON_CENTER: tuple[float, float] = (1200 / 1280, 50 / 720)
SPEED_BUTTON_RATIO: tuple[float, float] = (0.860, 0.067)
RETREAT_BUTTON_RATIO: tuple[float, float] = (572 / 1280, 225 / 720)
CANCEL_SELECTION_RATIO: tuple[float, float] = (640 / 1280, 10 / 720)
CANCEL_PENDING_DEPLOY_RATIO: tuple[float, float] = (0.636, 0.045)
BULLET_OPER_RATIO: tuple[float, float] = (0.95, 0.90)
DEPLOY_CARD_RATIO: tuple[float, float] = (15 / 16, 9 / 10)
EXIT_BULLET_POINT_RATIO: tuple[float, float] = (15 / 16, 0.5)

NEUTRAL_MAP_CANDIDATES: tuple[tuple[float, float], ...] = (
    (0.50, 0.22),
    (0.18, 0.45),
    (0.82, 0.45),
    (0.50, 0.72),
    (0.25, 0.30),
    (0.75, 0.30),
)

DIRECTION_DX: float = 0.20
DIRECTION_DY: float = 0.20

# ---- Battle-tested Timing Constants (seconds) ----
# 部署拖拽：点卡后等 0.1s，拖到中间等 0.1s，10 步 × 20ms 匀速拖到落点，
# 落点停 0.08s 再抬手，松手后等 0.1s。
# （2026-11-09 用户要求把两个 0.4s 改成 0.2s；2026-12-04 用户同意三个 0.2s 再缩到 0.1s，
# 都在子弹时间里，不影响帧号。）
DEPLOY_DRAG_STEPS: int = 10
# 每步 20ms：比游戏帧（16.7ms）略长，保证每个中间点都被处理一次。
# 12ms 时相邻移动会被合并，落点容易取到中间值。
DEPLOY_DRAG_STEP: float = 0.02
CARD_CLICK_WAIT: float = 0.1
DRAG_MIDDLE_WAIT: float = 0.1
DROP_WAIT: float = 0.1
# 到达落点后、抬手前的停顿：移动和抬起挨太近时，游戏可能按上一个中间点判定落点。
DROP_HOLD: float = 0.08
BULLET_STEP_PERIOD: float = 5 * 69905 / (2**21)
BULLET_PAUSE_SETTLE: float = BULLET_STEP_PERIOD
PAUSE_LATENCY_MARGIN: float = 0.0
PAUSE_TRUST_S: float = 1.5
STEP_ATTEMPTS: int = 5
# 快速过帧：暂停那一下点完，等这么久画面和帧号才算停稳（点击到停下最多约 0.1 秒）
HOP_SETTLE_S: float = 0.13
HOP_MAX_FRAMES: int = 5  # 一次最多走几帧：实机只测过 1~5
BULLET_CONFIRM: float = 0.3
EXIT_CONFIRM: float = 0.02
EXIT_CONFIRM_GRACE: float = 0.04
EXIT_FRESH_MIN: float = 0.03
KEY_CONFIRM: float = 0.3  # 按 E/Q 后等退出子弹时间；生效的实机都 ≤0.1 秒
SETTLE_TIMEOUT: float = 0.5
CLICK_DELAY: float = 0.05
W_SETTLE: float = 0.2
# 出子弹时间后镜头回正：点下去到不动 0.17~0.19 秒（实机 20 次），这里从最后一张子弹画面算
CAMERA_BACK_S: float = 0.15

# ---- Virtual Keys ----
SKILL_KEY: int = 0x45  # E
RETREAT_KEY: int = 0x51  # Q
VK_ESCAPE: int = 0x1B
VK_SPACE: int = 0x20
VK_D: int = 0x44  # 倍速键


class StopRequested(RuntimeError):
    """Raised when ``stop_event`` is set during a primitive operation."""


def _extract_bgr(pkt_or_bgr: Any) -> np.ndarray | None:
    if pkt_or_bgr is None:
        return None
    if isinstance(pkt_or_bgr, FramePacket):
        return pkt_or_bgr.bgr
    return pkt_or_bgr


def clamp_direction_swipe(
    origin: tuple[int, int],
    dx: int,
    dy: int,
    bounds: tuple[int, int, int, int],
    *,
    margin_px: int = 12,
    max_shift_px: int | None = None,
) -> tuple[tuple[int, int], tuple[int, int]]:
    """Keep a direction swipe inside ``bounds`` by shifting ``(origin, end)`` inward.

    Derived from MAA ``BattleHelper::fix_swipe_out_of_limit``: when ``origin + (dx, dy)``
    would leave the safe inset region of ``bounds = (left, top, right, bottom)``, both
    endpoints are shifted inward together (capped by ``max_shift_px``, defaulting to
    8% of content width) to preserve swipe orientation and travel distance, then hard-
    clamped to the safe region so no touch point ever leaves the viewport.
    """
    left, top, right, bottom = (
        int(bounds[0]),
        int(bounds[1]),
        int(bounds[2]),
        int(bounds[3]),
    )
    margin = max(0, int(margin_px))
    safe_left = left + margin
    safe_right = right - margin
    if safe_left > safe_right:
        mid_x = (left + right) // 2
        safe_left = safe_right = mid_x
    safe_top = top + margin
    safe_bottom = bottom - margin
    if safe_top > safe_bottom:
        mid_y = (top + bottom) // 2
        safe_top = safe_bottom = mid_y

    width = max(0, right - left)
    max_shift = (
        int(round(0.08 * width))
        if max_shift_px is None
        else max(0, int(max_shift_px))
    )

    ox, oy = int(origin[0]), int(origin[1])
    ex, ey = ox + int(dx), oy + int(dy)

    shift_x = 0
    if ex > safe_right:
        shift_x = max(-max_shift, safe_right - ex)
    elif ex < safe_left:
        shift_x = min(max_shift, safe_left - ex)

    shift_y = 0
    if ey > safe_bottom:
        shift_y = max(-max_shift, safe_bottom - ey)
    elif ey < safe_top:
        shift_y = min(max_shift, safe_top - ey)

    sx = max(safe_left, min(safe_right, ox + shift_x))
    sy = max(safe_top, min(safe_bottom, oy + shift_y))
    tx = max(safe_left, min(safe_right, ex + shift_x))
    ty = max(safe_top, min(safe_bottom, ey + shift_y))
    return (sx, sy), (tx, ty)



class ActionPrimitives:
    """Low-level battle action primitives with injectable hardware/bus/state dependencies."""

    def __init__(
        self,
        *,
        touch: Any,
        input_win32: Any = None,
        frame_provider: Any = None,
        state_store: BattleStateStore | None = None,
        card_detector: Any = None,
        verifier: ActionVerifier | None = None,
        manual_pause_event: threading.Event | None = None,
        stop_event: threading.Event | None = None,
        geometry: ViewportGeometry | None = None,
        refresh_origin_fn: Callable[[ViewportGeometry], ViewportGeometry] | None = None,
        origin_refresh_min_gap_s: float = 0.3,
        pause_method: str = "esc",
        step_method: str = "touch",
        speed_method: str = "key",
        select_pause_mode: str = "hold",
        event_bus: EventBus | None = None,
        on_manual_pause: Callable[[], float | None] | None = None,
    ) -> None:
        self.touch = touch
        self.input_win32 = input_win32 if input_win32 is not None else _default_input_win32
        self.frame_provider = frame_provider
        self.state_store = state_store if state_store is not None else BattleStateStore()
        self.card_detector = card_detector
        self.verifier = (
            verifier if verifier is not None else ActionVerifier(card_detector=card_detector)
        )
        self.manual_pause_event = (
            manual_pause_event if manual_pause_event is not None else threading.Event()
        )
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self.event_bus = event_bus
        self.on_manual_pause = on_manual_pause

        self._fallback_geom: ViewportGeometry = (
            geometry if geometry is not None else ViewportGeometry.from_16_9()
        )
        self._refresh_origin_fn = refresh_origin_fn
        self._origin_refresh_min_gap_s = max(0.0, float(origin_refresh_min_gap_s))
        self._last_origin_refresh_mono: float = 0.0

        self.pause_method: str = pause_method
        # 步进用哪条路：touch = 点左/右两个位置（实测 37/37 走 1 帧）；esc = 同一个键按两次（未实测）
        self.step_method: str = step_method
        self.speed_method: str = speed_method
        self.select_pause_mode: str = select_pause_mode
        self.speed_override: int | None = None

        # 暂停键按一下停、再按一下走：F5 线程和调度器不能同时按，否则两下抵消
        self.pause_lock = threading.RLock()
        self.paused: bool = True
        self._noted_state = ""
        self._paused_at: float = 0.0
        self._last_running: bool | None = None
        self._esc_held: bool = False

        # Invariant #1: while True, 热键处理器把手动暂停延后到 to the deploy drag flow.
        self.deploy_active: bool = False

        # Bullet-time entry card tracking (Invariant #7)
        self.entry_card_is_target: bool = False
        self.entry_cards_before: int | None = None
        self.last_deploy_card_screen: tuple[int, int] | None = None
        self.bullet_entry_card_screen: tuple[int, int] | None = None

    # ---- Frame & Geometry Accessors ----
    def latest_packet(self) -> FramePacket | None:
        provider = self.frame_provider
        if provider is None:
            return None
        if hasattr(provider, "latest") and callable(provider.latest):
            res = provider.latest()
        elif callable(provider):
            res = provider()
        else:
            return None
        return res if isinstance(res, FramePacket) else None

    def latest_bgr(self) -> np.ndarray | None:
        provider = self.frame_provider
        if provider is None:
            return None
        if hasattr(provider, "latest") and callable(provider.latest):
            res = provider.latest()
        elif callable(provider):
            res = provider()
        else:
            res = None
        return _extract_bgr(res)

    def geometry(self, *, refresh: bool = False, force_refresh: bool = False) -> ViewportGeometry:
        """Return the latest ``ViewportGeometry``, optionally refreshing client origin."""
        geom: ViewportGeometry | None = None
        provider = self.frame_provider

        if refresh and provider is not None and hasattr(provider, "refresh_geometry"):
            now = time.monotonic()
            if force_refresh or (now - self._last_origin_refresh_mono) >= self._origin_refresh_min_gap_s:
                self._last_origin_refresh_mono = now
                try:
                    geom = provider.refresh_geometry()
                except Exception:
                    logger.debug("frame_provider.refresh_geometry() failed", exc_info=True)

        if geom is None and provider is not None:
            if hasattr(provider, "geometry") and callable(provider.geometry):
                try:
                    geom = provider.geometry()
                except Exception:
                    geom = None
            if geom is None:
                pkt = self.latest_packet()
                if pkt is not None:
                    geom = pkt.geom

        if geom is None:
            geom = self._fallback_geom

        if refresh and self._refresh_origin_fn is not None:
            now = time.monotonic()
            if force_refresh or (now - self._last_origin_refresh_mono) >= self._origin_refresh_min_gap_s:
                self._last_origin_refresh_mono = now
                try:
                    updated = self._refresh_origin_fn(geom)
                    if updated is not None:
                        geom = updated
                        self._fallback_geom = updated
                except Exception:
                    logger.debug("refresh_origin_fn failed", exc_info=True)

        return geom

    def map_to_screen(self, rx: float, ry: float, *, refresh: bool = True) -> tuple[int, int]:
        """Map normalized battlefield ratio ``(rx, ry)`` to physical screen pixels."""
        return self.geometry(refresh=refresh).map_ratio_to_screen(rx, ry)

    def ui_bottom_to_screen(self, rx: float, ry: float, *, refresh: bool = True) -> tuple[int, int]:
        """Map 16:9 bottom-anchored UI ratio ``(rx, ry)`` to screen pixels."""
        return self.geometry(refresh=refresh).ui_bottom_ratio_to_screen(rx, ry)

    def ui_top_to_screen(self, rx: float, ry: float, *, refresh: bool = True) -> tuple[int, int]:
        """Map 16:9 top-anchored UI ratio ``(rx, ry)`` via ``ui_top_ref_to_content_px``."""
        geom = self.geometry(refresh=refresh)
        cx, cy = geom.ui_top_ref_to_content_px(rx * REF_WIDTH, ry * REF_HEIGHT)
        return geom.content_px_to_screen(cx, cy)

    def deploy_card_point(self, *, refresh: bool = True) -> tuple[int, int]:
        """Fixed bottom-anchored screen coordinates for the rightmost deployment card."""
        return self.ui_bottom_to_screen(*DEPLOY_CARD_RATIO, refresh=refresh)

    # ---- Runtime State Helpers ----
    def _raise_if_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("Stop requested")

    def current_frame(self) -> int:
        return int(self.state_store.clock().frame)

    def _sample_ts(self) -> float | None:
        hud = self.state_store.hud()
        clk = self.state_store.clock()
        if hud.pkt_seq == 0 and clk.pkt_seq == 0:
            return None
        return hud.sample_ts if hud.pkt_seq >= clk.pkt_seq else clk.sample_ts

    def _read_running(self) -> bool | None:
        running = self.state_store.hud().running
        if running is not None:
            self._last_running = running
        return running

    def read_running(self) -> bool | None:
        """画面上现在是运行 / 暂停；认不出返回 None（不像 ``is_running`` 会沿用上一次的）。"""
        return self._read_running()

    def is_running(self) -> bool:
        running = self._read_running()
        if running is None:
            return True if self._last_running is None else self._last_running
        return running

    def is_paused(self) -> bool:
        return not self.is_running()

    def bullet_state(self) -> bool | None:
        hud = self.state_store.hud()
        clk = self.state_store.clock()
        if hud.pkt_seq == 0 and clk.pkt_seq == 0:
            return None
        if hud.pkt_seq >= clk.pkt_seq:
            return bool(hud.bullet)
        return bool(clk.bullet)

    def _read_running_stable(self, gap_s: float = 0.02) -> bool | None:
        first = self._read_running()
        if first is None:
            return None
        hybrid_sleep(gap_s)
        second = self._read_running()
        return first if first == second else None

    def _advancing(self, wait_s: float = 0.12) -> bool:
        before = self.current_frame()
        hybrid_sleep(wait_s)
        return self.current_frame() > before

    def _wait_pause_state(self, want_running: bool, timeout_s: float = 0.15) -> bool:
        deadline = time.perf_counter() + max(0.0, float(timeout_s))
        while True:
            running = self._read_running()
            if running is not None and running == want_running:
                return True
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                return False
            seq = self.state_store.clock().pkt_seq
            self.state_store.wait_clock_seq(seq + 1, timeout_s=min(0.008, remaining))

    def _wait_speed_state(self, want: int, timeout_s: float = 0.15) -> bool:
        """等 HUD 上的倍速变成 ``want``；和暂停一样：每帧看一眼，最多等 0.15 秒。"""
        deadline = time.perf_counter() + max(0.0, float(timeout_s))
        while True:
            m = self._current_speed_m()
            if m is not None and abs(m - want) < 0.5:
                return True
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                return False
            seq = self.state_store.clock().pkt_seq
            self.state_store.wait_clock_seq(seq + 1, timeout_s=min(0.008, remaining))

    def _wait_bullet(self, want: bool, timeout_s: float = 0.6) -> bool:
        deadline = time.perf_counter() + max(0.0, float(timeout_s))
        state: bool | None = None
        while True:
            state = self.bullet_state()
            if state is not None and state == want:
                return True
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                return state == want
            seq = self.state_store.clock().pkt_seq
            self.state_store.wait_clock_seq(seq + 1, timeout_s=min(0.03, remaining))

    def _wait_bullet_exit(
        self,
        since_ts: float | None,
        confirm_s: float = EXIT_CONFIRM,
    ) -> bool:
        """Wait for bullet-time exit with fresh-sample guard preventing premature double-click."""
        soft = time.perf_counter() + max(0.0, float(confirm_s))
        hard = soft + EXIT_CONFIRM_GRACE
        while True:
            if self.bullet_state() is not True:
                return True
            now = time.perf_counter()
            if now >= hard:
                return False
            if now >= soft:
                cur_ts = self._sample_ts()
                if since_ts is None or cur_ts is None:
                    return False
                if (cur_ts - since_ts) >= EXIT_FRESH_MIN:
                    return False
            hybrid_sleep(0.005)

    # ---- Basic Key & Pause Primitives ----
    def _press_vk(self, vk: int, *, hold_s: float = 0.05) -> None:
        self.input_win32.key_down(vk)
        hybrid_sleep(hold_s)
        self.input_win32.key_up(vk)

    def tap_esc(self) -> None:
        self._press_vk(VK_ESCAPE, hold_s=0.05)

    def _step_tap(self, side: str) -> None:
        """步进的那一下：继续 = 左/同一个键，暂停 = 右/同一个键。"""
        if self.step_method == "esc":
            self._press_vk(VK_ESCAPE, hold_s=0.03)
            return
        ratio = PAUSE_LEFT_RATIO if side == "continue" else PAUSE_RIGHT_RATIO
        self.touch.tap(*self.ui_top_to_screen(*ratio))

    def tap_speed(self) -> None:
        """按 D 切倍速：和 Esc 暂停一样的手法（按下、按住 50 毫秒、松开）。"""
        self._press_vk(VK_D, hold_s=0.05)

    def tap_space(self, *, hold_s: float = 0.008) -> None:
        """Send Space (AFA pauseBattle key) once without confirmation."""
        self._press_vk(VK_SPACE, hold_s=float(hold_s))
        self.paused = True
        self._paused_at = time.monotonic()
        self._note_state("paused")

    def tap_entry_pause(self) -> None:
        """开局抢暂停专用：按一次 Esc、按住 50ms，不确认、不补按（同 main 的 quick_pause）。

        进图期游戏只有 20~30fps，8ms 的按键会整个落在两帧之间被吞。
        按键时刻用 perf_counter，和 clock.csv 的 sample_ts 是同一个时钟，可直接相减。
        """
        t_down = time.perf_counter()
        self._press_vk(VK_ESCAPE, hold_s=0.05)
        self.paused = True
        self._paused_at = time.monotonic()
        self._note_state("paused")
        logger.info("开局抢暂停按键：Esc 按住 50ms，key_down=%.4f", t_down)

    def _click_pause(self) -> None:
        if self.pause_method == "esc":
            self.tap_esc()
            return
        self.touch.tap(*self.ui_top_to_screen(*PAUSE_RATIO))

    def _note_state(self, state: str) -> None:
        """程序对「运行 / 暂停」的判断变了就记一行；同一个状态连着记只留一次。"""
        if getattr(self, "_noted_state", "") == state:
            return
        self._noted_state = state
        note_state(state)

    def mark_paused_trusted(self) -> None:
        """Record a freshly confirmed pause timestamp for the ``PAUSE_TRUST_S`` window."""
        self.paused = True
        self._paused_at = time.monotonic()
        self._note_state("paused")

    def pause_immediate(self) -> bool:
        """Pause immediately while honoring ``PAUSE_TRUST_S`` to avoid visual-lag double toggle."""
        with self.pause_lock:
            if self.paused:
                if (time.monotonic() - self._paused_at) < PAUSE_TRUST_S:
                    return True
                running = self._read_running_stable()
                if running is not True:
                    self.mark_paused_trusted()
                    return True
            elif not self.is_running():
                self.mark_paused_trusted()
                return True

            note_next_input("暂停")
            self._click_pause()
            if self._wait_pause_state(False, 0.2):
                self.mark_paused_trusted()
                return True
            return self.pause(assume_running=True)

    def pause_now(self, timeout_s: float = 0.6) -> bool:
        """F5 用：游戏在跑就立刻按一次暂停，看到停住才返回 True；已经停着就不按。

        只按这一次，不补按：补按会把刚停住的游戏又放开。
        """
        with self.pause_lock:
            running = self._read_running()
            if running is None:
                return False
            if running:
                note_next_input("暂停")
                self._click_pause()
                if not self._wait_pause_state(False, timeout_s):
                    return False
            self.mark_paused_trusted()
            return True

    def pause(self, *, assume_running: bool = False, retries: int = 4) -> bool:
        """Ensure battle is paused based on visual HUD state (with ``PAUSE_TRUST_S`` guard)."""
        with self.pause_lock:
            if (
                not assume_running
                and self.paused
                and self._paused_at > 0.0
                and (time.monotonic() - self._paused_at) < PAUSE_TRUST_S
            ):
                return True

            for _ in range(max(1, int(retries))):
                running = self._read_running()
                if running is None:
                    hybrid_sleep(0.1)
                    continue
                if not running:
                    self.mark_paused_trusted()
                    return True
                note_next_input("暂停")
                self._click_pause()
                if self._wait_pause_state(False, 0.15):
                    self.mark_paused_trusted()
                    return True

            if not self._advancing():
                self.mark_paused_trusted()
                return True
            logger.warning("pause failed: battle still appears to be running")
            return False

    def resume(self, *, assume_paused: bool = False, retries: int = 4) -> bool:
        """Ensure battle is running based on visual HUD state; never clicks when HUD unreadable."""
        with self.pause_lock:
            _ = assume_paused
            for _ in range(max(1, int(retries))):
                running = self._read_running()
                if running is None:
                    hybrid_sleep(0.1)
                    continue
                if running:
                    self.paused = False
                    self._paused_at = 0.0
                    self._note_state("running")
                    return True
                note_next_input("继续")
                self._click_pause()
                if self._wait_pause_state(True, 0.15):
                    self.paused = False
                    self._paused_at = 0.0
                    self._note_state("running")
                    return True

            if self._advancing():
                self.paused = False
                self._paused_at = 0.0
                self._note_state("running")
                return True
            logger.warning("resume failed: battle still appears to be paused")
            return False

    def _current_speed_m(self) -> float | None:
        hud = self.state_store.hud()
        if hud.speed_drawn:
            return float(hud.speed_m)
        clk = self.state_store.clock()
        if clk.pkt_seq > 0:
            return float(clk.speed_m)
        return None

    def ensure_speed(self, target: int = 2, *, retries: int = 4) -> bool:
        """Switch game speed to ``target`` (1 or 2) and confirm via visual HUD state."""
        want = int(target)
        for attempt in range(max(1, int(retries))):
            cur = self._current_speed_m()
            if cur is not None and abs(cur - want) < 0.5:
                self.speed_override = want
                return True
            note_next_input(f"倍速→{want}")
            if self.speed_method == "key":
                self.tap_speed()
            else:
                self.touch.click(*self.ui_top_to_screen(*SPEED_BUTTON_RATIO), hold_ms=30)
            # 和暂停一样：不等固定时长，看到 HUD 变成目标倍速就走（最多 0.15 秒），没变再按一次
            if self._wait_speed_state(want, 0.15):
                self.speed_override = want
                return True
            logger.debug(
                "ensure_speed 第 %d 次没生效：before=%s after=%s target=%d",
                attempt + 1,
                cur,
                self._current_speed_m(),
                want,
            )
        final_m = self._current_speed_m()
        ok = final_m is not None and abs(final_m - want) < 0.5
        if ok:
            self.speed_override = want
        else:
            logger.warning("Failed to switch speed to %dX (current=%s)", want, final_m)
        return ok

    # ---- Bullet-time Entry & Exit ----
    def _rightmost_card_screen(self) -> tuple[tuple[int, int] | None, dict[str, Any] | None]:
        frame = self.latest_bgr()
        if frame is None or self.card_detector is None:
            return None, None
        try:
            card = self.card_detector.rightmost_card_info(frame)
        except Exception as exc:
            logger.warning("Flag-based rightmost card detection failed: %r", exc)
            return None, None
        if card is None:
            return None, None
        ax, ay = card["avatar_center"]
        rx, ry = self.card_detector.to_frame_ratio(ax, ay, frame)
        return self.map_to_screen(rx, ry), card

    def _click_rightmost_deploy_card(self) -> tuple[int, int]:
        pt, _card = self._rightmost_card_screen()
        if pt is None:
            pt = self.ui_bottom_to_screen(*BULLET_OPER_RATIO)
        self.last_deploy_card_screen = pt
        self.touch.click(*pt, hold_ms=30)
        return pt

    def _click_exit_bullet_point(self) -> tuple[int, int]:
        pt = self.map_to_screen(*EXIT_BULLET_POINT_RATIO)
        self.touch.click(*pt, hold_ms=30)
        return pt

    def _check_target_at_rightmost(
        self,
        unit: str,
        *,
        tries: int = 1,
        scope_units: Iterable[str] | None = None,
    ) -> bool:
        geom = self.geometry(refresh=False)
        for _ in range(max(1, int(tries))):
            frame = self.latest_bgr()
            if frame is None:
                return False
            if self.verifier.target_at_rightmost(
                frame, unit, geom=geom, scope_units=scope_units
            ):
                return True
            hybrid_sleep(0.08)
        return False

    def enter_bullet_chain(
        self,
        action: Any = None,
        *,
        deployed: Sequence[DeployedUnit] | None = None,
        scope_units: Iterable[str] | None = None,
    ) -> bool:
        """Enter bullet time: fixed rightmost card -> flag rightmost card -> field units -> deselect retry."""
        if self.bullet_state() is True:
            return True

        self.state_store.set_phase("进入子弹时间")
        action_kind = str(getattr(action, "kind", "") or "")
        action_unit = getattr(action, "unit", None) or getattr(action, "oper", None)

        if action is not None and action_kind in ("deploy", "部署") and action_unit:
            if self.card_detector is not None:
                pre_cnt = self.verifier.card_count(self.latest_bgr())
                if pre_cnt is not None and pre_cnt > 0:
                    self.entry_cards_before = pre_cnt
            # 暂停中画面不变，看一次就够（以前看 3 次、每次隔 0.08 秒，白花约 0.25 秒）；
            # 看漏了只是后面多点一下卡，不影响成败。
            self.entry_card_is_target = self._check_target_at_rightmost(
                str(action_unit), scope_units=scope_units
            )
        else:
            self.entry_card_is_target = False

        # 1. Fixed bottom-anchored rightmost card point
        fixed = self.deploy_card_point()
        self.last_deploy_card_screen = fixed
        self.touch.click(*fixed, hold_ms=30)
        if self._wait_bullet(True, BULLET_CONFIRM):
            self.bullet_entry_card_screen = fixed
            return True

        # 2. Fallback: flag-based rightmost card detection
        flag_pt = self._click_rightmost_deploy_card()
        if self._wait_bullet(True, BULLET_CONFIRM):
            self.bullet_entry_card_screen = flag_pt
            return True
        self.bullet_entry_card_screen = None

        # 2.5 Late confirmation guard: never click battlefield if card is already held
        if self._wait_bullet(True, 0.15):
            self.bullet_entry_card_screen = self.last_deploy_card_screen
            return True

        # 3. Fallback: target field unit, then deployed stack in reverse order
        targets: list[tuple[str | None, tuple[float, float]]] = []
        action_view_front = getattr(action, "view_front", None)
        if (
            action is not None
            and action_kind in ("skill", "retreat", "技能", "撤退")
            and action_view_front is not None
        ):
            targets.append((action_unit, action_view_front))

        stack = list(deployed) if deployed is not None else list(self.state_store.deployed())
        for rec in reversed(stack):
            if rec.view_front is None:
                continue
            if any(name == rec.unit for name, _ in targets):
                continue
            targets.append((rec.unit, rec.view_front))

        for name, view in targets:
            if self.is_running():
                self.pause(assume_running=True)
            pt = self.map_to_screen(*view)
            self.select_while_paused(pt, pause_mode="direct")
            self.select_while_paused(pt, pause_mode=self.select_pause_mode)
            if self._wait_bullet(True, BULLET_CONFIRM):
                self.state_store.set_selected_unit(name)
                return True
            if self.is_running():
                self.pause()

        # 4. Last resort: clear lingering unit panel and retry fixed card once
        self.deselect_unit(deployed=stack)
        if self.bullet_state() is not True:
            fixed = self.deploy_card_point()
            self.last_deploy_card_screen = fixed
            self.touch.click(*fixed, hold_ms=30)
            if self._wait_bullet(True, BULLET_CONFIRM):
                self.bullet_entry_card_screen = fixed
                return True

        logger.warning("All bullet-time entry fallbacks failed")
        return False

    def exit_bullet_chain(self) -> bool:
        """Exit bullet time cleanly using cached entry card / exit point with fresh-sample guard."""
        self.state_store.set_phase("退出子弹时间")

        def exited() -> bool:
            return self.bullet_state() is not True

        if exited():
            self.bullet_entry_card_screen = None
            return True

        hybrid_sleep(0.15)
        current_pt, _current_card = self._rightmost_card_screen()
        if self.last_deploy_card_screen is not None:
            first_pt = self.last_deploy_card_screen
        elif current_pt is not None:
            first_pt = current_pt
        else:
            first_pt = self.ui_bottom_to_screen(*BULLET_OPER_RATIO)

        def attempt(fixed: bool) -> bool:
            card_pt = first_pt
            order = (
                ("card", "exit", "card")
                if self.bullet_entry_card_screen is not None
                else ("exit", "card", "card")
            )
            for step in order:
                if exited():
                    return True
                since_ts = self._sample_ts()
                if step == "exit":
                    note_next_input("点空白（出子弹时间）")
                    self._click_exit_bullet_point()
                else:
                    note_next_input("点卡（出子弹时间）")
                    if not fixed:
                        now_pt, _now_card = self._rightmost_card_screen()
                        if now_pt is not None:
                            card_pt = now_pt
                    self.touch.click(*card_pt, hold_ms=30)
                if self._wait_bullet_exit(
                    since_ts,
                    confirm_s=0.08 if step == "exit" else 0.12,
                ):
                    return True
            return exited()

        if attempt(fixed=True) or attempt(fixed=False):
            self.bullet_entry_card_screen = None
            return True
        logger.warning("Failed to exit bullet time after 6 attempts")
        return exited()

    # ---- 快速过帧 ----
    def drawn_speed(self) -> float | None:
        """画面上现在写着的倍速；子弹时间里或认不出返回 None。"""
        hud = self.state_store.hud()
        return float(hud.speed_m) if hud.speed_drawn and not hud.bullet else None

    def hop_frames(self, frames: int, speed: float) -> int:
        """暂停中不进子弹时间，「继续 → 隔 frames 帧的时间 → 暂停」，返回记帧实际走了几帧。

        游戏按运行时长走帧，两下点击的延迟互相抵消，所以间隔就是帧数 × 一帧时长。
        2026-12-14 实机 1097 次：差 ±1 帧约 2%，没有差 2 帧的；CPU 占满时会多走。
        """
        before = self.current_frame()
        with self.pause_lock:  # 继续、暂停这一对中间不能插进 F5
            note_next_input("快速过帧：继续")
            self._note_state("running")
            t0 = time.perf_counter()
            self._step_tap("continue")
            wait_until(t0 + frames / (30.0 * speed))
            note_next_input("快速过帧：暂停")
            self._step_tap("pause")
            self._note_state("paused")
            hybrid_sleep(HOP_SETTLE_S)
            if not self._wait_pause_state(False, 0.15):
                self.pause(assume_running=True)
            self.state_store.wait_clock_seq(self.state_store.clock().pkt_seq + 1, timeout_s=0.05)
        return self.current_frame() - before

    # ---- Single-frame Bullet Stepping ----
    def step_one_frame(
        self,
        *,
        require_bullet: bool = False,
        allow_blind: bool = False,
        allow_overshoot: bool = False,
        advance_blind_fn: Callable[[int], None] | None = None,
        period: float = BULLET_STEP_PERIOD,
    ) -> int:
        """Step forward by 1 logic frame in bullet time via left-tap -> wait -> right-tap."""
        before = self.current_frame()
        fallback = max(0.04, float(period) - PAUSE_LATENCY_MARGIN)

        for _ in range(STEP_ATTEMPTS):
            self._raise_if_stop()
            if self.manual_pause_event.is_set():
                if self.on_manual_pause is not None:
                    self.on_manual_pause()
                    self._raise_if_stop()
                else:
                    return self.current_frame() - before

            if require_bullet and self.bullet_state() is not True:
                return self.current_frame() - before

            with self.pause_lock:  # 继续、暂停这一对中间不能插进 F5
                note_next_input("步进：继续")
                self._note_state("running")
                self._step_tap("continue")
                wait_deadline = time.perf_counter() + fallback
                while time.perf_counter() < wait_deadline:
                    if self.current_frame() != before:
                        break
                    remaining = wait_deadline - time.perf_counter()
                    hybrid_sleep(min(0.004, max(0.0, remaining)))

                seq_before_settle = self.state_store.clock().pkt_seq
                note_next_input("步进：暂停")
                self._step_tap("pause")
                self._note_state("paused")
                hybrid_sleep(BULLET_PAUSE_SETTLE)
                self.state_store.wait_clock_seq(seq_before_settle + 1, timeout_s=0.12)

                if not self.is_paused():
                    p_deadline = time.perf_counter() + 0.1
                    while time.perf_counter() < p_deadline:
                        if self.is_paused():
                            break
                        hybrid_sleep(0.01)

            after = self.current_frame()
            delta = after - before
            if delta == 1:
                return 1
            if delta > 1:
                logger.warning("step_one_frame overshot %d frames (%d->%d)", delta, before, after)
                if allow_overshoot:
                    return delta
                raise RuntimeError(f"过帧过冲：{before}->{after}（{delta} 帧）")
            if (
                delta == 0
                and allow_blind
                and self.is_paused()
                and (not require_bullet or self.bullet_state() is True)
                and advance_blind_fn is not None
            ):
                advance_blind_fn(1)
                return 1

        raise RuntimeError(f"过帧失败：{before} 连续 {STEP_ATTEMPTS} 次没有进入下一帧")

    # ---- Two-stage Deploy Drag with 手动暂停中断保护 (Invariant #1) ----
    def _wait_drag_or_f6(self, seconds: float, pos: tuple[int, int]) -> bool:
        """Sleep during card drag; 如果手动暂停触发, lift finger in-place and return True."""
        end = time.perf_counter() + max(0.0, float(seconds))
        while time.perf_counter() < end:
            if self.manual_pause_event.is_set():
                try:
                    self.touch.touch_up(*pos)
                except Exception:
                    pass
                logger.info("手动暂停中断ed card drag: lifted touch in-place at %s", pos)
                return True
            remaining = end - time.perf_counter()
            hybrid_sleep(min(0.005, max(0.0, remaining)))
        if self.manual_pause_event.is_set():
            try:
                self.touch.touch_up(*pos)
            except Exception:
                pass
            logger.info("手动暂停中断ed card drag: lifted touch in-place at %s", pos)
            return True
        return False

    def _wait_f6(self, seconds: float) -> bool:
        """Sleep during direction drag without lifting touch; 手动暂停触发时返回 True."""
        end = time.perf_counter() + max(0.0, float(seconds))
        while time.perf_counter() < end:
            if self.manual_pause_event.is_set():
                return True
            remaining = end - time.perf_counter()
            hybrid_sleep(min(0.005, max(0.0, remaining)))
        return self.manual_pause_event.is_set()

    def drag_card_to_tile(
        self,
        card_screen: tuple[int, int],
        tile_screen: tuple[int, int],
        *,
        middle_screen: tuple[int, int] | None = None,
        drop_screen: tuple[int, int] | None = None,
        check_bullet_loss: bool = True,
    ) -> str:
        """Stage 1 deploy drag: card -> middle -> tile drop point.

        Sets ``deploy_active=True`` during the drag. If F6 (``manual_pause_event``) fires
        mid-drag, immediately lifts touch at the current position and returns ``"f6"``.
        Returns ``"ok"``, ``"f6"``, or ``"invalid"`` (bullet time lost mid-drag).
        """
        geom = self.geometry(refresh=False)
        card = (int(card_screen[0]), int(card_screen[1]))
        tile = (int(tile_screen[0]), int(tile_screen[1]))
        drop = (
            (int(drop_screen[0]), int(drop_screen[1]))
            if drop_screen is not None
            else (tile[0], tile[1] + int(0.02 * geom.content_h))
        )
        middle = (
            (int(middle_screen[0]), int(middle_screen[1]))
            if middle_screen is not None
            else (card[0], card[1] - int(0.03 * geom.content_h))
        )

        # 与 main 一致：中间点 -> 落点匀速 DEPLOY_DRAG_STEPS 步，每步 DEPLOY_DRAG_STEP。
        trajectory = [
            (
                int(middle[0] + (drop[0] - middle[0]) * i / DEPLOY_DRAG_STEPS),
                int(middle[1] + (drop[1] - middle[1]) * i / DEPLOY_DRAG_STEPS),
            )
            for i in range(1, DEPLOY_DRAG_STEPS + 1)
        ]

        self.deploy_active = True
        try:
            self.touch.touch_down(*card)
            t0 = time.perf_counter()
            if self._wait_drag_or_f6(0.05, card):
                return "f6"

            self.touch.touch_move(*middle)
            if self._wait_drag_or_f6(DRAG_MIDDLE_WAIT, middle):
                return "f6"

            last = middle
            for p in trajectory:
                last = p
                self.touch.touch_move(*p)
                if self._wait_drag_or_f6(DEPLOY_DRAG_STEP, p):
                    return "f6"
                if (
                    check_bullet_loss
                    and (time.perf_counter() - t0) >= 0.1
                    and self.bullet_state() is not True
                ):
                    try:
                        self.touch.touch_up(*p)
                    except Exception:
                        pass
                    return "invalid"

            if (
                check_bullet_loss
                and (time.perf_counter() - t0) >= 0.1
                and self.bullet_state() is not True
            ):
                try:
                    self.touch.touch_up(*last)
                except Exception:
                    pass
                return "invalid"

            if self._wait_drag_or_f6(DROP_HOLD, drop):
                return "f6"
            self.touch.touch_up(*drop)
            return "ok"
        finally:
            self.deploy_active = False

    def drag_direction(
        self,
        tile_screen: tuple[int, int],
        direction: str | None,
        *,
        hold_end_s: float = 0.05,
    ) -> str:
        """Stage 2 deploy drag: swipe orientation from ``tile_screen``.

        Sets ``deploy_active=True`` during the drag. If F6 (``manual_pause_event``) fires
        mid-drag, **NEVER** lifts finger at the midway point — reverse-drags along
        ``reversed(points[:-1])`` back to ``tile_screen`` at the same step cadence and only
        calls ``touch_up(*tile_screen)`` at the origin, returning ``"f6"``.
        """
        canon = parse_direction(direction)
        if canon is None:
            return "ok"

        geom = self.geometry(refresh=False)
        dx = dy = 0
        if canon == "right":
            dx = int(DIRECTION_DX * geom.content_w)
        elif canon == "left":
            dx = -int(DIRECTION_DX * geom.content_w)
        elif canon == "up":
            dy = -int(DIRECTION_DY * geom.content_h)
        elif canon == "down":
            dy = int(DIRECTION_DY * geom.content_h)
        if not (dx or dy):
            return "ok"

        left = geom.client_left + geom.content_x
        top = geom.client_top + geom.content_y
        bounds = (left, top, left + geom.content_w, top + geom.content_h)
        origin, end = clamp_direction_swipe(
            (int(tile_screen[0]), int(tile_screen[1])),
            dx,
            dy,
            bounds,
        )
        eff_dx = end[0] - origin[0]
        eff_dy = end[1] - origin[1]
        points: list[tuple[int, int]] = [origin]

        def return_to_start() -> None:
            for p in reversed(points[:-1]):
                self.touch.touch_move(*p)
                hybrid_sleep(DEPLOY_DRAG_STEP)
            self.touch.touch_up(*points[0])
            logger.info("手动暂停中断ed direction drag: reverse-dragged to origin %s", points[0])

        self.deploy_active = True
        try:
            self.touch.touch_down(*origin)
            if self.manual_pause_event.is_set():
                return_to_start()
                return "f6"

            for i in range(1, DEPLOY_DRAG_STEPS + 1):
                p = (
                    int(origin[0] + eff_dx * i / DEPLOY_DRAG_STEPS),
                    int(origin[1] + eff_dy * i / DEPLOY_DRAG_STEPS),
                )
                self.touch.touch_move(*p)
                points.append(p)
                if self._wait_f6(DEPLOY_DRAG_STEP):
                    return_to_start()
                    return "f6"

            if self._wait_f6(hold_end_s):
                return_to_start()
                return "f6"

            if self.manual_pause_event.is_set():
                return_to_start()
                return "f6"

            self.touch.touch_up(*points[-1])
            return "ok"
        finally:
            self.deploy_active = False

    # ---- Selection, Action Keys & Cancellation ----
    def select_while_paused(
        self,
        target_screen: tuple[int, int],
        *,
        pause_mode: str | None = None,
    ) -> None:
        """AFA 3-tap selection while paused: left-resume -> target -> right-pause."""
        mode = self.select_pause_mode if pause_mode is None else pause_mode
        target = (int(target_screen[0]), int(target_screen[1]))

        since = self.state_store.since_bullet()
        if since is not None and 0.0 < since < CAMERA_BACK_S:
            hybrid_sleep(CAMERA_BACK_S - since)

        if mode == "direct":
            self.touch.tap(*target)
            hybrid_sleep(W_SETTLE)
            return

        left = self.ui_top_to_screen(*PAUSE_LEFT_RATIO)
        right = self.ui_top_to_screen(*PAUSE_RIGHT_RATIO)
        with self.pause_lock:  # 继续、点干员、暂停中间不能插进 F5
            note_next_input("选中干员（进子弹时间）")
            self._note_state("running")
            self.touch.tap(*left)
            self.touch.tap(*target)

            if mode == "hold":
                self.touch.tap(*right)
            elif mode == "tap":
                self.touch.tap(*right)
                hybrid_sleep(1.5 / 30.0)
            elif mode == "center":
                self._click_pause()
                hybrid_sleep(0.05)
            elif mode == "key_first":
                hybrid_sleep(0.03)
            elif mode == "settle":
                hybrid_sleep(0.05)
                self._click_pause()
                hybrid_sleep(0.05)
            elif mode == "esc":
                self.input_win32.key_down(VK_ESCAPE)
                hybrid_sleep(0.05)
                self._esc_held = True
            else:
                raise ValueError(f"Unknown pause_mode: {mode!r}")

            self._note_state("paused")  # 选完卡回到暂停
            hybrid_sleep(CLICK_DELAY)

    def send_action_key(
        self,
        vk: int,
        *,
        verify_bullet_exit: bool = True,
        label: str = "",
    ) -> bool:
        """按 E（技能）或 Q（撤退）一次，KEY_CONFIRM 内没退出子弹时间就算没生效。

        只按一次：实机 71 次 E、21 次 Q，生效的都是第 1 下（≤0.1 秒），第 2~4 下从没救回来过；
        技能其实开了却没看出来时，再按 E 还可能把开关型技能关掉。
        """
        self._press_vk(vk, hold_s=0.05)
        if not verify_bullet_exit:
            return True
        if self._wait_bullet(False, KEY_CONFIRM):
            return True

        self._click_exit_bullet_point()
        hybrid_sleep(0.2)
        self._wait_bullet(False, 0.6)
        logger.warning("%s 没生效", label or f"0x{vk:x}")
        return False

    def deselect_unit(
        self,
        deployed: Sequence[DeployedUnit] | None = None,
    ) -> tuple[int, int] | None:
        """Click the map point farthest from all deployed units to dismiss the unit panel."""
        if self.bullet_state() is True:
            return None

        stack = list(deployed) if deployed is not None else list(self.state_store.deployed())
        units = [rec.view_front for rec in stack if rec.view_front is not None]
        if units:
            def _min_sq_dist(cand: tuple[float, float]) -> float:
                return min((cand[0] - u[0]) ** 2 + (cand[1] - u[1]) ** 2 for u in units)

            best = max(NEUTRAL_MAP_CANDIDATES, key=_min_sq_dist)
        else:
            best = NEUTRAL_MAP_CANDIDATES[0]

        pt = self.map_to_screen(*best)
        try:
            self.touch.click(*pt, hold_ms=30)
            hybrid_sleep(0.12)
        except Exception:
            logger.debug("deselect_unit click failed", exc_info=True)
        self.state_store.set_selected_unit(None)
        return pt

    def cancel_bullet_time(self) -> tuple[int, int]:
        """Click top-center cancel-selection coordinate."""
        pt = self.ui_top_to_screen(*CANCEL_SELECTION_RATIO)
        self.touch.click(*pt, hold_ms=30)
        return pt

    def cancel_pending_deploy(self) -> tuple[int, int]:
        """Click top-right cancel button ``(0.636, 0.045)`` to exit a stuck orientation wheel."""
        pt = self.ui_top_to_screen(*CANCEL_PENDING_DEPLOY_RATIO)
        self.touch.tap(*pt)
        hybrid_sleep(0.18)
        if self.bullet_state() is True:
            self.touch.tap(*pt)
            hybrid_sleep(0.15)
        return pt

    def settle_paused(self) -> bool:
        """Ensure bullet time is exited and game is paused."""
        if self.bullet_state() is True and not self.exit_bullet_chain():
            return False
        if self.is_running():
            self.pause(assume_running=True)
        return True

    # ---- Squad Screen Real Mouse & Cursor Parking (Invariant #9) ----
    def click_start_operation(self, ratio: tuple[float, float]) -> tuple[int, int]:
        """Click Squad 'Start Operation' using real Win32 mouse input (never synthetic touch)."""
        pt = self.map_to_screen(float(ratio[0]), float(ratio[1]))
        self.input_win32.mouse_click(pt[0], pt[1])
        return pt

    def park_cursor(self) -> tuple[int, int]:
        """Park the mouse cursor in the bottom-left client corner to avoid hovering top-right HUD."""
        geom = self.geometry(refresh=False)
        x = int(geom.client_left + 20)
        y = int(geom.client_top + max(20, geom.client_h) - 20)
        try:
            self.input_win32.set_cursor(x, y)
        except Exception:
            logger.debug("park_cursor set_cursor failed", exc_info=True)
        return (x, y)
