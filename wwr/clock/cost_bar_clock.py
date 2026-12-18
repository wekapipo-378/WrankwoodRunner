"""Cost-bar visual frame clock (fp24 DP accumulator + adaptive strip measurement).

Consumes compact Channel-A `RoiTick.bar_strip` (10x195 uint8, reference x=1725..1920,
y=809..819) and `RoiTick.sign_roi` (11x85 uint8). Zero full-frame resizing, zero
module-level mutable scale globals, and strictly read-only on all input buffers.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from wwr.domain.axis import RateEvent
from wwr.domain.state import ClockSnapshot, HudSnapshot, RoiTick

from .cost_calib import infer_rate, split_cycles
from .cost_model import BAR_W, EPS, SCALE, SPEED, measured_width, raw_width
from .cost_sign import read_sign_roi
from .lifecycle import BattleLifecycleTracker

logger = logging.getLogger("wwr.clock.cost_bar")

# Reference coordinates inside CaptureBus bar_strip (10x195, origin at ref x=1725, y=809)
STRIP_X_OFFSET = 1725
STRIP_Y_OFFSET = 809
STRIP_W = 195
STRIP_H = 10

STRIP_BODY_Y0 = 2   # ref y=811
STRIP_BODY_Y1 = 8   # ref y=817 (6 rows)

STRIP_REF_X0, STRIP_REF_X1 = 3, 8      # ref x=1728..1733
STRIP_CAP_X0, STRIP_CAP_X1 = 12, 14    # ref x=1737..1739
STRIP_BAR_X0, STRIP_BAR_X1 = 15, 195   # ref x=1740..1920 (180px slot)

# Empirical 100% DP bar widths for phases 2/30..29/30
FILL_WIDTHS: tuple[int, ...] = (
    5, 12, 18, 24, 30, 37, 43, 49, 55, 62,
    68, 74, 80, 86, 93, 99, 105, 111, 118, 124,
    130, 136, 143, 149, 155, 161, 168, 174,
)

FULL_MIN = 178
FULL_BRIGHT = 230.0
# 选方向时底部 UI 调暗约 0.6 倍：满条门槛按费用图标白度等比降（图标平常 255 → 门槛 230 不变）。
# 图标读不到或太暗（画面切走 / 被挡）就照旧用 230，门槛只会比原来低、不会比原来高。
ICON_WHITE_MIN = 120


def _full_bright(white: float | None) -> float:
    if white is None or white < ICON_WHITE_MIN:
        return FULL_BRIGHT
    return FULL_BRIGHT * min(255.0, float(white)) / 255.0
# 费用满 99 时整条是均匀的灰（实测 146，图标白 255），中间盖着「MAX」三个白字。
# 空条约 0.27 倍白、满条 1 倍白，灰条约 0.57 倍，三者分得开。
MAX_SIDE_LEFT = (20, 76)  # 字左边那段灰（bar_strip 内的列）
MAX_SIDE_RIGHT = (150, 191)  # 字右边那段灰
MAX_TEXT = (97, 126)  # 「MAX」三个字
MAX_SIDE_TOL = 8.0
MAX_TEXT_GAP = 0.2  # 字的中位亮度至少比灰条亮这么多倍白
MAX_GRAY_RANGE = (0.42, 0.75)  # 灰条是图标白的多少倍
# 条帽只有两档：两帧清零的第 1 帧（0/30）「暗」，其余（清零最后一帧、单帧清零、条在长）「不暗」。
# 暂停 / 子弹时间整屏按比例变暗，「条帽 − 底色」跟着变（0/30 在子弹停住时只有 −5，过了旧门槛 −6.5），
# 所以看「条帽 ÷ 底色」：2026-12-17 1-7 实机两把 489 张，0/30 在运行、暂停、子弹运行、子弹停住
# 都是 0.78~0.87，1/30 和条在长都 ≥0.96。门槛取中间；比值 >= CAP_DARK_RATIO 算「不暗」= cap_bright。
CAP_DARK_RATIO = 0.91
# 进出子弹时间那一下底色和条帽不同步变暗 / 变亮，会有一张条帽假亮（进：标志变后第 2~3 张；
# 出：第 1 张，都是暂停图标还显示停着的时候）。标志变后这么久里、图标是停着、条宽 0 的张
# 不拿来推帧号；这时游戏停着（WWR 都在暂停里进出），步进从按「继续」到走帧实测至少 90ms。
BULLET_FLIP_SKIP_S = 0.07
# 白条约 1 倍图标白，满费灰条约 0.57 倍，空槽约 0.27 倍（后面有敌人也不超过 70/255）。
FILL_WHITE_RATIO = 0.78
ADAPTIVE_MIN_GAP = 12.0
ADAPTIVE_MIN_ROWS = 4


@dataclass(frozen=True)
class BarMeasurement:
    """Single-tick visual measurement of the DP cost bar strip."""

    cap_diff: float
    width: int
    cap_bright: bool
    phase: int | None
    kind: str  # "0/30" | "1/30" | "fill" | "full"


def _to_gray_2d(arr: np.ndarray) -> np.ndarray:
    """Convert BGR/BGRA/gray array to a 2D float/uint8 view without mutating input."""
    if arr.ndim == 2:
        return arr
    return (
        0.114 * arr[:, :, 0]
        + 0.587 * arr[:, :, 1]
        + 0.299 * arr[:, :, 2]
    )


def _extract_strip_body(bar_strip: np.ndarray | None) -> np.ndarray:
    """Slice the 6-row bar body (rows 2..8 of the 10x195 strip) without mutation."""
    if bar_strip is None or getattr(bar_strip, "size", 0) == 0:
        return np.empty((0, 0), dtype=np.uint8)
    arr = np.asarray(bar_strip)
    if arr.ndim < 2 or arr.shape[0] <= 0 or arr.shape[1] < STRIP_BAR_X1:
        return np.empty((0, 0), dtype=np.uint8)
    gray = _to_gray_2d(arr)
    if gray.shape[0] >= STRIP_BODY_Y1:
        return gray[STRIP_BODY_Y0:STRIP_BODY_Y1, :]
    return gray


def _run_from_slot_start(
    body: np.ndarray,
    threshold: float,
    min_rows: int = 3,
) -> int:
    """Measure contiguous bright run starting within the left 3 columns of the slot."""
    sub = body[:, STRIP_BAR_X0:STRIP_BAR_X1]
    if sub.size == 0:
        return 0
    eff_min_rows = min(min_rows, max(1, int(sub.shape[0])))
    cols = (sub > threshold).sum(axis=0) >= eff_min_rows
    n = len(cols)
    start: int | None = None
    for i in range(min(3, n)):
        if cols[i]:
            start = i
            break
    if start is None:
        return 0
    end = start
    while end + 1 < n and cols[end + 1]:
        end += 1
    return end + 1


def _track_level_strip(body: np.ndarray) -> float:
    """Robust empty-slot luminance estimate from the median of the rightmost 6 columns."""
    sub = body[:, STRIP_BAR_X0:STRIP_BAR_X1]
    if sub.size == 0:
        return 0.0
    cm = sub.mean(axis=0)
    return float(np.median(cm[-6:]))


def _otsu_threshold(values: np.ndarray) -> int:
    """1D Otsu threshold over [0, 255] values."""
    vals = np.clip(np.rint(np.asarray(values, dtype=np.float32)), 0, 255).astype(np.int32)
    if vals.size == 0:
        return 128
    hist = np.bincount(vals, minlength=256).astype(np.float64)
    total = float(hist.sum())
    if total <= 0.0:
        return 128
    prob = hist / total
    omega = np.cumsum(prob)
    mu = np.cumsum(prob * np.arange(256, dtype=np.float64))
    mu_total = float(mu[-1])
    denom = omega * (1.0 - omega)
    sigma = np.zeros(256, dtype=np.float64)
    valid = denom > 1e-12
    sigma[valid] = ((mu_total * omega[valid] - mu[valid]) ** 2) / denom[valid]
    return int(np.argmax(sigma[1:255]) + 1)


def _adaptive_levels_strip(
    body: np.ndarray,
    white: float | None = None,
) -> tuple[float | None, float, float, float, bool]:
    """Dual-level adaptive threshold returning (threshold, track, low, high, is_full)."""
    sub = body[:, STRIP_BAR_X0:STRIP_BAR_X1]
    if sub.size == 0:
        return None, 0.0, 0.0, 0.0, False
    cm = sub.mean(axis=0).astype(np.float32)
    track = float(np.median(cm[-6:]))

    full_width = _run_from_slot_start(body, _full_bright(white), min_rows=ADAPTIVE_MIN_ROWS)
    if full_width >= FULL_MIN:
        med = float(np.median(cm))
        return None, track, med, med, True

    if track < 20.0:
        return None, track, track, track, False

    cut = _otsu_threshold(cm)
    low = cm[cm <= cut]
    high = cm[cm > cut]
    if low.size == 0 or high.size == 0:
        return None, track, track, track, False
    lo = float(np.median(low))
    hi = float(np.median(high))
    if hi - lo < ADAPTIVE_MIN_GAP:
        return None, track, lo, hi, False

    threshold = lo + 0.5 * (hi - lo)
    threshold = max(lo + 2.0, min(hi - 2.0, threshold))
    return threshold, track, lo, hi, False


def _adaptive_width_strip(body: np.ndarray, white: float | None = None) -> int:
    """Measure cost bar fill width.

    读得到费用图标白度时只认「够白」的列（FILL_WHITE_RATIO × 图标白）：白条不透明，
    空槽半透明、后面走过的敌人会透出来，自动分界线会被带歪、把条量成 0（2026-12-17 1-7 录屏）。
    图标白度读不到时照旧用自动分界线。
    """
    threshold, _track, _lo, _hi, full = _adaptive_levels_strip(body, white)
    if full:
        return STRIP_BAR_X1 - STRIP_BAR_X0
    if white is not None and white >= ICON_WHITE_MIN:
        fill_min = FILL_WHITE_RATIO * min(255.0, float(white))
        return _run_from_slot_start(body, fill_min, min_rows=ADAPTIVE_MIN_ROWS)
    if threshold is None:
        return 0
    return _run_from_slot_start(body, threshold, min_rows=ADAPTIVE_MIN_ROWS)


def measure_bar_strip(
    bar_strip: np.ndarray | None, white: float | None = None
) -> tuple[int, bool, float]:
    """Measure `(width, cap_bright, cap_diff)` from a 10x195 `bar_strip` ROI.

    ``cap_bright`` 看条帽 ÷ 底色（见 ``CAP_DARK_RATIO``）；``cap_diff`` = 条帽 − 底色，只记录。
    """
    body = _extract_strip_body(bar_strip)
    if body.size == 0:
        return 0, False, 0.0
    ref = float(body[:, STRIP_REF_X0:STRIP_REF_X1].mean())
    cap = float(body[:, STRIP_CAP_X0:STRIP_CAP_X1].mean())
    cap_diff = cap - ref
    width = _adaptive_width_strip(body, white)
    cap_bright = ref > 0.0 and cap / ref >= CAP_DARK_RATIO
    return width, cap_bright, cap_diff


def classify_bar_strip(bar_strip: np.ndarray | None, white: float | None = None) -> BarMeasurement:
    """Classify a 10x195 `bar_strip` ROI into 100%-rate phase/kind（white = 费用图标白度）."""
    width, cap_bright, cap_diff = measure_bar_strip(bar_strip, white)
    if width >= FULL_MIN:
        return BarMeasurement(cap_diff, BAR_W, cap_bright, 30, "full")
    if width >= 4:
        idx = min(range(len(FILL_WIDTHS)), key=lambda i: abs(FILL_WIDTHS[i] - width))
        return BarMeasurement(cap_diff, width, cap_bright, idx + 2, "fill")
    if not cap_bright:
        return BarMeasurement(cap_diff, width, False, 0, "0/30")
    return BarMeasurement(cap_diff, width, True, 1, "1/30")


def bar_strip_has_detail(bar_strip: np.ndarray | None) -> bool:
    """Return True if the bar strip has luminance variance (not a solid-color screen)."""
    body = _extract_strip_body(bar_strip)
    if body.size == 0:
        return False
    return float(body.max()) - float(body.min()) >= 5.0


def is_cost_full_strip(bar_strip: np.ndarray | None, white: float | None = None) -> bool:
    """费用满 99：整条均匀灰 + 中间「MAX」。这时费用条不动，宽度和条帽都不能拿来推帧号。"""
    body = _extract_strip_body(bar_strip)
    if body.shape[0] < 6 or body.shape[1] < STRIP_BAR_X1:
        return False
    cols = np.median(body, axis=0)
    left, right = cols[slice(*MAX_SIDE_LEFT)], cols[slice(*MAX_SIDE_RIGHT)]
    sides = np.concatenate([left, right])
    if float(sides.max() - sides.min()) > MAX_SIDE_TOL:
        return False  # 正常回费的条：左亮右暗
    gray = float(np.median(sides))
    known = white is not None and white >= ICON_WHITE_MIN
    full = float(white) if known else 255.0  # type: ignore[arg-type]
    if known and not MAX_GRAY_RANGE[0] <= gray / full <= MAX_GRAY_RANGE[1]:
        return False
    has_text = float(np.median(cols[slice(*MAX_TEXT)])) - gray >= MAX_TEXT_GAP * full
    return has_text or known


def looks_like_cost_bar_strip(bar_strip: np.ndarray | None, white: float | None = None) -> bool:
    """Heuristic check for whether `bar_strip` resembles an in-battle cost bar."""
    body = _extract_strip_body(bar_strip)
    if body.shape[0] < 6 or body.shape[1] < STRIP_BAR_X1:
        return False
    width, _cap_bright, _cap_diff = measure_bar_strip(bar_strip, white)
    if width >= FULL_MIN or width >= 174:
        return True
    track = _track_level_strip(body)
    if not (25.0 <= track <= 235.0):
        return False
    right = body[:, STRIP_BAR_X1 - 6 : STRIP_BAR_X1]
    return 25.0 <= float(right.mean()) <= 240.0 and float(right.std()) < 35.0


class CostBarClock:
    """Master battle frame clock driven by the DP cost bar fp24 visual state machine.

    Implements `RateAwareClock`. Thread-safe for concurrent `snapshot()`,
    `wait_settled()`, `advance_blind()`, `arm()`, `resync()`, and `set_rate_events()`.
    """

    MAX_JUMP = 12
    MATCH_TOL = 1
    MAX_JUMP_CAP = 120
    FRAME_RATE_MAX = 60.0
    FAIL_RELOCK_COUNT = 3
    # 跟丢期间按时间推算帧数的余量：抓屏时间匀速段实测 1083 帧差不到 1 帧（2026-12-14）
    LOST_RATE_TOL = 0.03
    LOST_FRAME_TOL = 2
    # 减号一变当张就按新速度对条（2026-12-17 对照 CostBarRulerPlus：它每张都直接信减号）。
    # 减号认错一张：按错的速度对不上条就冻结这一张，不会把帧号算错。
    NEG_CONFIRM_FRAMES = 1
    # 进 / 出负费后分不清的相位最多跟这么多张（约一圈）
    NEG_ALT_TICKS = 30
    # 暂停图标稳定这么久没见过「运行」，就认定游戏停着、帧号不往前推。
    # 实机：按暂停 / 子弹步进停下后，游戏最多再走帧 0.15 秒；
    # 误读（回费那一帧空条、进子弹时间时条帽闪亮被认成下一帧）都在暂停 0.38 秒以后。
    PAUSED_HOLD_S = 0.3

    def __init__(
        self,
        rate_percent: float = 100.0,
        *,
        neg_override: bool | None = None,
        neg_speed: int | None = None,
        neg_declared: bool = True,
        rate_candidates: list[float] | None = None,
        auto_detect: bool = True,
        require_hud: bool = True,
        lifecycle: BattleLifecycleTracker | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

        self._base_rate_percent = float(rate_percent)
        self._rate_percent = float(rate_percent)
        self._neg_override = neg_override
        self._base_neg_declared = bool(neg_declared)
        self._neg_declared = bool(neg_declared)

        self._rate_candidates = self._normalize_candidates(rate_candidates, self._rate_percent)
        self._auto_detect = bool(auto_detect and self._rate_candidates)

        self._required = SCALE
        self._eps = EPS
        self._base_normal_speed = (
            max(1, int(round(SPEED * self._base_rate_percent / 100.0)))
            if self._base_rate_percent > 0.0
            else 0
        )
        self._base_neg_speed = (
            int(neg_speed)
            if neg_speed is not None and int(neg_speed) > 0
            else (max(1, self._base_normal_speed // 2) if self._base_normal_speed > 0 else 0)
        )
        self._normal_speed = self._base_normal_speed
        self._neg_speed = self._base_neg_speed
        self._speed = self._normal_speed
        self._neg = False

        self._acc = 0
        self._since = 0
        self._frame = 0
        self._uncertainty = 0
        self._last_delta = 0
        self._manual_rate: float | None = None
        self._warn = ""

        self._need_anchor = True
        self._arm_pending = True
        self._armed = False
        self._reanchored_on_last_tick = False
        self._last_update_t: float | None = None
        self._fail_streak = 0
        # 跟丢（条被挡 / 对不上）期间帧号停在最后一次对上的地方，同时按暂停键、倍速键、
        # 子弹时间和时间累计这段时间游戏可能走了几帧（下限 / 上限）；重新看清时只在这个范围里找。
        self._lost = False
        self._lost_lo = 0.0
        self._lost_hi = 0.0
        self._lost_t: float | None = None
        self._lost_rate: tuple[float, float] = (0.0, self.FRAME_RATE_MAX)
        self._ok_t: float | None = None
        self._ok_rate: tuple[float, float] = (0.0, self.FRAME_RATE_MAX)
        self._tick_rate: tuple[float, float] = (0.0, self.FRAME_RATE_MAX)
        # 非空 = 帧号不可靠（跟丢后对得上的位置不止一处），一直挂到下一把开局 / resync
        self._unreliable = ""

        self._neg_pending: bool | None = None
        self._neg_hits = 0
        # 进 / 出负费后还分不清的其他相位 (acc, since)，见 _search_split / _search_hypotheses
        self._neg_alts: list[tuple[int, int]] = []
        self._pending_alts: list[tuple[int, int]] = []
        self._neg_alt_ticks = 0
        # 当前这一帧的减号有没有看清过（看清了，切换那张第一步一定按旧速度）
        self._sign_seen = False
        # 从上次帧号真的往前走起，按倍速游戏该走几帧（下限, 上限），见 _off_time
        self._exp_lo = 0.0
        self._exp_hi = 0.0

        self._pending_rate: float | None = None
        self._pending_hits = 0
        self._rate_samples: list[tuple[int, bool, bool | None]] = []
        self._cycle_pending_rate: float | None = None
        self._cycle_pending_hits = 0

        self._rate_events: list[RateEvent] = []
        self._rate_callback: Callable[[RateEvent], None] | None = None

        self._lifecycle = (
            lifecycle
            if lifecycle is not None
            else BattleLifecycleTracker(require_hud=require_hud)
        )
        self._running: bool | None = None
        self._last_running_t: float | None = None
        self._bullet: bool | None = None
        self._bullet_flip_t: float | None = None

        self._snapshot = ClockSnapshot(
            pkt_seq=0,
            sample_ts=0.0,
            frame=0,
            uncertainty=0,
            in_battle=False,
            out_of_battle_s=0.0,
            armed=False,
            running=None,
            speed_m=1.0,
            bullet=False,
            neg_cost=False,
            phase=None,
            cycle_len=None,
            rate_percent=self._rate_percent,
            bar_width=None,
            warn="",
            source="cost_bar",
        )

    @staticmethod
    def _normalize_candidates(
        values: list[float] | tuple[float, ...] | set[float] | float | None,
        fallback: float,
    ) -> list[float]:
        if values is None:
            raw_list: list[object] = []
        elif isinstance(values, (list, tuple, set)):
            raw_list = list(values)
        else:
            raw_list = [values]
        out: list[float] = []
        seen: set[float] = set()
        for v in [*raw_list, fallback]:
            try:
                rate = float(v)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if rate <= 0.0:
                continue
            rate = round(rate, 4)
            if rate in seen:
                continue
            seen.add(rate)
            out.append(rate)
        return sorted(out)

    # ---- Diagnostic properties ----
    @property
    def frame(self) -> int:
        with self._lock:
            return self._frame

    @property
    def frame_hi(self) -> int:
        with self._lock:
            return self._frame + self._uncertainty

    @property
    def last_delta(self) -> int:
        with self._lock:
            return self._last_delta

    @property
    def reanchored_on_last_tick(self) -> bool:
        with self._lock:
            return self._reanchored_on_last_tick

    # ---- FrameClock protocol ----
    def snapshot(self) -> ClockSnapshot:
        with self._lock:
            return self._snapshot

    def wait_settled(self, min_seq: int, timeout_s: float = 0.5) -> ClockSnapshot:
        target = int(min_seq)
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._cond:
            while self._snapshot.pkt_seq < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                self._cond.wait(timeout=remaining)
            return self._snapshot

    def arm(self, frame: int = 0) -> None:
        with self._cond:
            self._reset_counter_locked(max(0, int(frame)))
            self._arm_pending = True
            self._armed = False
            self._lifecycle.reset()
            self._snapshot = ClockSnapshot(
                pkt_seq=self._snapshot.pkt_seq,
                sample_ts=self._snapshot.sample_ts,
                frame=self._frame,
                uncertainty=0,
                in_battle=False,
                out_of_battle_s=0.0,
                armed=False,
                running=self._running,
                speed_m=self._snapshot.speed_m,
                bullet=self._snapshot.bullet,
                neg_cost=self._neg,
                phase=None,
                cycle_len=None,
                rate_percent=self._rate_percent,
                bar_width=None,
                warn="",
                source="cost_bar",
            )
            self._cond.notify_all()

    def start_battle(self) -> None:
        """看到开局帧 S：从第 0 帧、相位 0 起数。

        不走起锚：起锚只定相位、不加帧号，S 那一帧若已读到 1/30 就会少算 1 帧。
        """
        self.arm(0)  # arm 自己会拿锁（不可重入），不能放进 with 里
        with self._cond:
            # 淡入干扰可能已把回费自动认错（如 100% 认成 50%），恢复成轴里填的
            self._set_rate_override_locked(None)
            if self._speed > 0:
                self._need_anchor = False

    def handoff_ready(self) -> bool:
        """切记帧方式时能不能把帧号交出去。

        鼠标压条 / 条看不清、正在等接回时不能：帧号停着，接回才把这段补上，这时交出去就丢了。
        """
        with self._cond:
            return not self._lost

    def resync(self) -> None:
        with self._cond:
            self._need_anchor = True
            self._arm_pending = True
            self._armed = False
            self._clear_lost_locked()
            self._unreliable = ""
            self._fail_streak = 0
            self._uncertainty = 0
            self._last_update_t = None
            self._warn = ""
            self._cond.notify_all()

    def advance_blind(self, frames: int = 1) -> int:
        n = max(0, int(frames))
        with self._cond:
            if n > 0:
                if self._speed > 0:
                    for _ in range(n):
                        self._acc, self._since, _ = self._advance(
                            self._acc, self._since, self._speed
                        )
                        self._frame += 1
                else:
                    self._frame += n
                self._uncertainty = max(0, self._uncertainty - n)
                if self._lost:
                    self._lost_lo = max(0.0, self._lost_lo - n)
                    self._lost_hi = max(0.0, self._lost_hi - n)
                self._last_delta = n
                self._warn = ""
                self._last_update_t = None
                self._snapshot = ClockSnapshot(
                    pkt_seq=self._snapshot.pkt_seq,
                    sample_ts=self._snapshot.sample_ts,
                    frame=self._frame,
                    uncertainty=self._uncertainty,
                    in_battle=self._snapshot.in_battle,
                    out_of_battle_s=self._snapshot.out_of_battle_s,
                    armed=self._armed,
                    running=self._snapshot.running,
                    speed_m=self._snapshot.speed_m,
                    bullet=self._snapshot.bullet,
                    neg_cost=self._neg,
                    phase=self._since if self._armed else None,
                    cycle_len=self._current_cycle_len() if self._armed else None,
                    rate_percent=self._rate_percent,
                    bar_width=self._snapshot.bar_width,
                    warn="",
                    source="cost_bar",
                )
                self._cond.notify_all()
            return self._frame

    def rebase_frame(self, frame: int) -> ClockSnapshot:
        """Realign the integer frame count while keeping the locked fp24 phase.

        Used by `HybridClock` when recovering from a blind/zero-rate outage so
        frame numbers never jump backward and scheduled `RateEvent`s fire on time.
        """
        callbacks: list[RateEvent] = []
        with self._cond:
            self._frame = max(0, int(frame))
            callbacks = self._apply_rate_events_locked()
            self._snapshot = ClockSnapshot(
                pkt_seq=self._snapshot.pkt_seq,
                sample_ts=self._snapshot.sample_ts,
                frame=self._frame,
                uncertainty=self._uncertainty,
                in_battle=self._snapshot.in_battle,
                out_of_battle_s=self._snapshot.out_of_battle_s,
                armed=self._armed,
                running=self._snapshot.running,
                speed_m=self._snapshot.speed_m,
                bullet=self._snapshot.bullet,
                neg_cost=self._neg,
                phase=self._since if self._armed else None,
                cycle_len=self._current_cycle_len() if self._armed else None,
                rate_percent=self._rate_percent,
                bar_width=self._snapshot.bar_width,
                warn=self._warn,
                source="cost_bar",
            )
            snap = self._snapshot
            self._cond.notify_all()
        self._fire_rate_callbacks(callbacks)
        return snap

    # ---- RateAwareClock protocol ----
    def set_rate_events(self, events: list[RateEvent]) -> None:
        with self._lock:
            self._rate_events = sorted(events, key=lambda e: int(e.frame))
            self._set_rate_override_locked(None)

    def rate_events_done(self) -> bool:
        with self._lock:
            return not self._rate_events

    def set_rate_callback(self, cb: Callable[[RateEvent], None] | None) -> None:
        with self._lock:
            self._rate_callback = cb

    def _fire_rate_callbacks(self, events: list[RateEvent]) -> None:
        if not events:
            return
        with self._lock:
            cb = self._rate_callback
        if cb is None:
            return
        for ev in events:
            if ev.action_id is None:
                continue
            try:
                cb(ev)
            except Exception:
                logger.exception("Rate callback failed for %r", ev)

    # ---- Internal state resets & rate overrides ----
    def _reset_counter_locked(self, frame: int) -> None:
        self._frame = int(frame)
        self._acc = 0
        self._since = 0
        self._uncertainty = 0
        self._last_delta = 0
        self._neg = False
        self._speed = self._normal_speed
        self._pending_rate = None
        self._pending_hits = 0
        self._rate_samples.clear()
        self._cycle_pending_rate = None
        self._cycle_pending_hits = 0
        self._need_anchor = True
        self._reanchored_on_last_tick = False
        self._warn = ""
        self._last_update_t = None
        self._fail_streak = 0
        self._clear_lost_locked()
        self._unreliable = ""
        self._neg_pending = None
        self._neg_hits = 0
        self._neg_alts = []
        self._pending_alts = []
        self._exp_lo = self._exp_hi = 0.0
        self._sign_seen = False
        self._last_running_t = None

    # ---- 跟丢与接回 ----
    def _clear_lost_locked(self) -> None:
        self._lost = False
        self._lost_lo = 0.0
        self._lost_hi = 0.0
        self._lost_t = None
        self._ok_t = None

    def _tick_rate_locked(self, hud: HudSnapshot, ts: float) -> tuple[float, float]:
        """这一张画面时游戏每秒走几帧（下限, 上限）：停着 0；1/2 倍速 30/60；子弹时间、看不清就放宽。"""
        if self._held_paused(hud.running, ts):
            return (0.0, 0.0)
        m = 2.0 if float(hud.speed_m) >= 1.5 else 1.0
        if hud.running is None:
            return (0.0, self.FRAME_RATE_MAX)
        if hud.running is False or hud.bullet:
            # 刚按暂停游戏还可能走一会；子弹时间走多慢不固定
            return (0.0, 30.0 * m)
        if not getattr(hud, "speed_drawn", True):
            return (30.0, self.FRAME_RATE_MAX)
        return (30.0 * m, 30.0 * m)

    def _mark_ok_locked(self, ts: float) -> None:
        self._ok_t = ts
        self._ok_rate = self._tick_rate

    def _enter_lost_locked(self, ts: float) -> None:
        """从最后一次对上起累计：帧号、相位都停在那里。

        只在开局 / 起锚后至少对上过一次才进来；一次都没对上（半路接上）照旧起锚。
        """
        if self._lost:
            self._accumulate_lost_locked(ts)
            return
        self._lost = True
        self._lost_lo = 0.0
        self._lost_hi = 0.0
        if self._ok_t is None:
            self._lost_t = ts
            self._lost_rate = self._tick_rate
        else:
            self._lost_t = self._ok_t
            self._lost_rate = self._ok_rate
            self._accumulate_lost_locked(ts)

    def _accumulate_lost_locked(self, ts: float) -> None:
        if self._lost_t is None:
            self._lost_t = ts
        dt = max(0.0, ts - self._lost_t)
        lo = min(self._lost_rate[0], self._tick_rate[0])
        hi = max(self._lost_rate[1], self._tick_rate[1])
        self._lost_lo += dt * lo
        self._lost_hi += dt * hi
        self._lost_t = ts
        self._lost_rate = self._tick_rate

    def _lost_window(self) -> tuple[int, int]:
        lo = max(0, int(math.floor(self._lost_lo * (1.0 - self.LOST_RATE_TOL))) - self.LOST_FRAME_TOL)
        hi = int(math.ceil(self._lost_hi * (1.0 + self.LOST_RATE_TOL))) + self.LOST_FRAME_TOL
        return lo, hi

    def _relock_locked(self, width: int, cap_bright: bool, ts: float) -> None:
        """跟丢后重新看清条：只在累计的帧数范围里找条长对得上的位置。

        只有一处 → 接着数；一处都没有 → 还当被挡着；不止一处 → 帧号不可靠。
        """
        self._accumulate_lost_locked(ts)
        lo, hi = self._lost_window()
        speed = self._speed
        period = max(1, self._period(speed))
        if speed <= 0 or hi - lo >= period:
            self._set_unreliable_locked(
                f"看不清费用条太久（游戏可能走了 {lo}~{hi} 帧，超过一圈 {period} 帧）"
            )
            return
        acc, since = self._acc, self._since
        cands: list[tuple[int, int, int, int]] = []
        for k in range(hi + 1):
            if k >= lo:
                err = self._error(acc, width, cap_bright, speed)
                if err <= self.MATCH_TOL:
                    cands.append((k, acc, since, err))
            acc, since, _ = self._advance(acc, since, speed)
        if not cands:
            self._warn = (
                f"费用条对不上（width={width}）：帧号停在 {self._frame}，"
                f"等条重新看清（游戏可能已走 {lo}~{hi} 帧）"
            )
            self._last_delta = 0
            self._uncertainty = 0
            return
        groups = 1 + sum(1 for a, b in zip(cands, cands[1:]) if b[0] - a[0] > 1)
        if groups > 1:
            ks = ", ".join(str(c[0]) for c in cands)
            self._set_unreliable_locked(
                f"费用条重新看清后对得上的位置不止一处（往后 {ks} 帧都可能）"
            )
            return
        best_err = min(c[3] for c in cands)
        tied = [c for c in cands if c[3] == best_err]
        k, acc, since, _ = tied[0]
        self._reset_pending_locked()
        self._exp_lo = self._exp_hi = 0.0
        self._sign_seen = False
        self._acc = acc
        self._since = since
        self._uncertainty = tied[-1][0] - k
        self._frame += k
        self._last_delta = k
        self._warn = ""
        self._clear_lost_locked()
        self._mark_ok_locked(ts)

    def _set_unreliable_locked(self, why: str) -> None:
        self._unreliable = f"帧号不可靠：{why}；本把后面的动作不执行"
        logger.warning(self._unreliable)
        self._clear_lost_locked()
        # 费用条自己重新起锚（只为让混合记帧接上按键记帧），帧号本身已经不算数
        self._need_anchor = True
        self._warn = self._unreliable
        self._last_delta = 0
        self._uncertainty = 0

    def _held_paused(self, running: bool | None, ts: float) -> bool:
        """暂停图标是暂停，且已经 ``PAUSED_HOLD_S`` 秒没见过运行（没见过就不算）。"""
        return (
            running is False
            and self._last_running_t is not None
            and ts - self._last_running_t > self.PAUSED_HOLD_S
        )

    def _set_rate_override_locked(self, value: float | None) -> None:
        if value is None:
            self._rate_percent = self._base_rate_percent
            self._required = SCALE
            self._eps = EPS
            self._normal_speed = self._base_normal_speed
            self._neg_speed = self._base_neg_speed
            self._neg_declared = self._base_neg_declared
            self._manual_rate = None
            self._auto_detect = bool(self._rate_candidates)
        else:
            rate = float(value)
            self._rate_percent = rate
            self._required = SCALE
            self._eps = EPS
            if rate <= 0.0:
                self._normal_speed = 0
                self._neg_speed = 0
            else:
                normal = max(1, int(round(SPEED * rate / 100.0)))
                self._normal_speed = normal
                self._neg_speed = max(1, normal // 2)
            self._neg_declared = True
            self._manual_rate = rate
            self._auto_detect = False

        self._reset_pending_locked()
        self._rate_samples.clear()
        self._cycle_pending_rate = None
        self._cycle_pending_hits = 0
        self._speed = self._neg_speed if self._neg else self._normal_speed
        self._uncertainty = 0
        self._warn = ""
        if self._armed and self._speed > 0:
            self._need_anchor = False
        elif self._speed <= 0:
            self._need_anchor = True

    def _apply_rate_events_locked(self) -> list[RateEvent]:
        due: list[RateEvent] = []
        while self._rate_events and self._frame >= int(self._rate_events[0].frame):
            due.append(self._rate_events.pop(0))
        for ev in due:
            self._set_rate_override_locked(ev.rate_percent)
        return due

    # ---- fp24 state machine ----
    def _width_at(self, acc: int) -> int:
        if self._required <= 0:
            return 0
        return measured_width(raw_width(acc / float(self._required)))

    def _cap_at(self, acc: int, speed: int) -> bool:
        nxt = acc + speed
        if nxt + self._eps >= self._required:
            nxt -= self._required
        return self._width_at(nxt) > 0

    def _error(self, acc: int, width: int, cap_bright: bool, speed: int) -> int:
        model = self._width_at(acc)
        obs_full = width >= FULL_MIN
        if model >= FULL_MIN:
            return 0 if obs_full else 40 + abs(model - width)
        if obs_full:
            return 40 + abs(model - width)
        if model == 0:
            if width != 0:
                return 40 + width
            # 条帽亮暗只用来在连着几帧 0 宽里挑一帧，对不上不算匹配失败：
            # 实机亮帽以前常常过不了固定门槛，第 11 次回费以后清零只剩一帧、模型要它亮，
            # 记 30 分会冻结帧号、1 倍速下还会起错锚（2026-12-16 OR-8 录屏）。
            return 0 if self._cap_at(acc, speed) == cap_bright else 1
        return abs(model - width)

    def _state_ok(self, acc: int, width: int, cap_bright: bool, speed: int) -> bool:
        return self._error(acc, width, cap_bright, speed) <= self.MATCH_TOL

    def _advance(self, acc: int, since: int, speed: int) -> tuple[int, int, bool]:
        acc += speed
        grant = acc + self._eps >= self._required
        if grant:
            acc -= self._required
            since = 0
        else:
            since += 1
        return acc, since, grant

    def _search(
        self,
        width: int,
        cap_bright: bool,
        limit: int,
        speed: int,
        start: tuple[int, int] | None = None,
    ) -> tuple[int, int, int, int, int] | None:
        """Find minimum-error state in [0..limit] frames ahead.

        Returns `(k, acc, since, uncertainty, best_err)` or None if no state
        matches within `MATCH_TOL`. ``start`` = 从哪个 ``(acc, since)`` 开始找，默认当前状态。
        """
        if speed <= 0:
            return None
        acc, since = start if start is not None else (self._acc, self._since)
        states: list[tuple[int, int, int, int]] = []
        for k in range(limit + 1):
            err = self._error(acc, width, cap_bright, speed)
            states.append((k, acc, since, err))
            if k == limit:
                break
            acc, since, _ = self._advance(acc, since, speed)
        best_err = min(s[3] for s in states)
        if best_err > self.MATCH_TOL:
            return None
        tied = [s for s in states if s[3] == best_err]
        k, best_acc, best_since, _ = min(tied, key=lambda s: s[0])
        k_max = max(s[0] for s in tied)
        return (k, best_acc, best_since, k_max - k, best_err)

    def _search_split(
        self,
        width: int,
        cap_bright: bool,
        limit: int,
        old_speed: int,
        new_speed: int,
        first_old: bool,
    ) -> tuple[int, int, int, int, int] | None:
        """进 / 出负费那一张：走 k 帧，前 j 帧按旧速度、后 k-j 帧按新速度，每种分法都试。

        相邻两种分法的累加值正好差半步（CostBarRulerPlus 的半步修正，这里一次试全）。
        条宽吻合度第一。同样吻合时：先挑最接近"这段时间按倍速该走几帧"的 k，
        再挑帧数少的（"半速走两帧"和"全速走一帧"条宽完全一样），
        再按 ``first_old`` 挑：上一张看清了旧减号，就优先"第一步按旧速度"（j >= 1）——
        第 f 帧的减号管 f 到 f+1 这一步（2026-12-17 欠费录屏第 1999、2373 张都是这样；
        CostBarRulerPlus 出负费时偏向"往前挪半步"，在这里会挑错）。只当打平时的偏好，
        不当硬规定：减号认错一张时条宽对不上，还是听条宽的。最后挑旧速度帧少的。
        返回值和 ``_search`` 一样。
        """
        if old_speed <= 0 or new_speed <= 0:
            return None
        prefix = [(self._acc, self._since)]
        for _ in range(limit):
            acc, since, _ = self._advance(*prefix[-1], old_speed)
            prefix.append((acc, since))
        states: list[tuple[int, int, int, int, int]] = []
        for j in range(limit + 1):
            acc, since = prefix[j]
            for k in range(j, limit + 1):
                states.append((k, j, acc, since, self._error(acc, width, cap_bright, new_speed)))
                if k == limit:
                    break
                acc, since, _ = self._advance(acc, since, new_speed)
        best_err = min(s[4] for s in states)
        if best_err > self.MATCH_TOL:
            return None
        tied = [s for s in states if s[4] == best_err]
        jmin = 1 if first_old else 0
        k, _j, best_acc, best_since, _ = min(
            tied,
            key=lambda s: (self._off_time(s[0]), s[0], 0 if s[0] == 0 or s[1] >= jmin else 1, s[1]),
        )
        k_max = max(s[0] for s in tied)
        # 同样帧数、条宽也一样的其他分法（条宽 0 / 满格时常见）：先记着，后面几张再分
        self._pending_alts = sorted(
            {(s[2], s[3]) for s in tied if s[0] == k and s[2] != best_acc}
        )
        self._neg_alt_ticks = 0
        return (k, best_acc, best_since, k_max - k, best_err)

    def _off_time(self, k: int) -> float:
        """走 k 帧离"从上次往前走到现在，按倍速该走几帧"差多少（在范围内 = 0）。

        从上次帧号真的往前走那张算起，不是从上一张：条宽连着几张 0 时帧号会先停住，
        只看上一张就会少算。
        """
        # 取到 0.01 帧：该走 1.5 帧时 1、2 帧要打平，不能让浮点误差偏向一边
        return round(max(0.0, self._exp_lo - k, k - self._exp_hi), 2)

    def _search_hypotheses(
        self,
        width: int,
        cap_bright: bool,
        limit: int,
        alts: list[tuple[int, int]],
        dt: float | None,
    ) -> tuple[int, int, int, int, int] | None:
        """进 / 出负费后还分不清的几种相位一起往下找，条宽对得最好的留下。

        帧数不同的说明那种猜法帧号就不对，不留；还是分不清的继续记着，
        最多记一圈（``NEG_ALT_TICKS`` 张），再分不清就按当前这种走。
        """
        results = []
        for hyp in [(self._acc, self._since), *alts]:
            found = self._search(width, cap_bright, limit, self._speed, start=hyp)
            if found is not None:
                results.append(found)
        if not results:
            return None
        best = min(results, key=lambda f: (f[4], self._off_time(f[0]), f[0]))
        self._neg_alt_ticks += 1
        if self._neg_alt_ticks < self.NEG_ALT_TICKS:
            self._pending_alts = sorted(
                {(f[1], f[2]) for f in results if f is not best and f[0] == best[0] and f[4] == best[4]}
            )
        return best

    def _late_full_state(self, limit: int) -> tuple[int, int, int, int, int] | None:
        """看到满格、模型却说这一帧已经加费：真实相位比模型晚，这一帧是"满格还没加费"。

        半路接上时起锚只知道条宽，不知道零头攒了多少；第 11 次回费以后每圈会多一张满格。
        照常往前数到模型加费的那一帧，相位改成 ``required-eps-1``（满格、下一帧必加费）。
        """
        acc, since = self._acc, self._since
        for k in range(1, limit + 1):
            acc, since_next, grant = self._advance(acc, since, self._speed)
            if grant:
                return (k, self._required - self._eps - 1, since + 1, 0, 0)
            since = since_next
        return None

    def _candidate_speeds(self, negative: bool) -> list[tuple[float, int, int]]:
        out: list[tuple[float, int, int]] = []
        for rate in self._rate_candidates:
            normal = max(1, int(round(SPEED * rate / 100.0)))
            speed = max(1, normal // 2) if negative else normal
            out.append((float(rate), normal, speed))
        return out

    def _active_speeds(self, negative: bool) -> list[tuple[float, int, int]]:
        if self._auto_detect:
            return self._candidate_speeds(negative)
        speed = self._neg_speed if negative else self._normal_speed
        if speed <= 0:
            return []
        return [(float(self._rate_percent), int(self._normal_speed), int(speed))]

    def _apply_rate_locked(self, rate: float, negative: bool) -> None:
        old = float(self._rate_percent)
        rate = float(rate)
        normal = max(1, int(round(SPEED * rate / 100.0)))
        self._rate_percent = rate
        self._normal_speed = normal
        self._neg_speed = max(1, normal // 2)
        self._neg = bool(negative)
        self._speed = self._neg_speed if self._neg else self._normal_speed
        self._reset_pending_locked()
        self._rate_samples.clear()
        self._cycle_pending_rate = None
        self._cycle_pending_hits = 0
        if abs(old - rate) > 1e-9:
            logger.info(
                "Auto-switched DP rate: %g%% -> %g%%%s",
                old,
                rate,
                " (neg)" if negative else "",
            )

    def _best_candidate(
        self,
        width: int,
        cap_bright: bool,
        negative: bool,
        limit: int | None = None,
    ) -> tuple[float, int, int, tuple[int, int, int, int, int]] | None:
        win = self.MAX_JUMP if limit is None else int(limit)
        best: tuple[
            tuple[int, float, float],
            float,
            int,
            int,
            tuple[int, int, int, int, int],
        ] | None = None
        for rate, normal, speed in self._candidate_speeds(negative):
            if speed == self._speed:
                continue
            found = self._search(width, cap_bright, win, speed)
            if found is None:
                continue
            err = found[4]
            key = (err, abs(rate - self._rate_percent), rate)
            if best is None or key < best[0]:
                best = (key, rate, normal, speed, found)
        if best is None:
            return None
        return best[1], best[2], best[3], best[4]

    def _confirm_candidate_locked(self, rate: float) -> bool:
        if self._pending_rate is not None and abs(self._pending_rate - rate) < 1e-9:
            self._pending_hits += 1
        else:
            self._pending_rate = float(rate)
            self._pending_hits = 1
        return self._pending_hits >= 2

    def _reset_pending_locked(self) -> None:
        self._pending_rate = None
        self._pending_hits = 0

    def _feed_rate_samples_locked(
        self,
        width: int,
        cap_bright: bool,
        neg_obs: bool | None,
    ) -> None:
        if not self._auto_detect or len(self._rate_candidates) <= 1:
            self._rate_samples.clear()
            return
        self._rate_samples.append((int(width), bool(cap_bright), neg_obs))
        if len(self._rate_samples) > 2000:
            del self._rate_samples[:-1200]
        widths = [s[0] for s in self._rate_samples]
        caps = [s[1] for s in self._rate_samples]
        negs = [s[2] for s in self._rate_samples]
        cycles = split_cycles(widths, caps, negs)
        if not cycles:
            return
        seg, cneg, _seg_caps, _start, _end = cycles[-1]
        if cneg is None or len(seg) < 10 or int(seg[0]) > 12:
            return
        cands = infer_rate(seg, cneg, rates=self._rate_candidates)
        if not cands or not cands[0].ok or cands[0].extra > 0:
            return
        rate = float(cands[0].rate)
        if abs(rate - self._rate_percent) < 1e-9:
            self._cycle_pending_rate = None
            self._cycle_pending_hits = 0
            return
        if (
            self._cycle_pending_rate is not None
            and abs(self._cycle_pending_rate - rate) < 1e-9
        ):
            self._cycle_pending_hits += 1
        else:
            self._cycle_pending_rate = rate
            self._cycle_pending_hits = 1
        if self._cycle_pending_hits >= 2:
            self._apply_rate_locked(rate, cneg)

    def _period(self, speed: int) -> int:
        if self._required <= 0 or speed <= 0:
            return 0
        acc = 0
        for n in range(1, 10001):
            acc += speed
            if acc + self._eps >= self._required:
                return n
        return 10000

    def _frames_until_grant(self, speed: int) -> int:
        if self._required <= 0 or speed <= 0:
            return 0
        acc, since = self._acc, self._since
        for n in range(1, 10001):
            acc, since, grant = self._advance(acc, since, speed)
            if grant:
                return n
        return 0

    def _current_cycle_len(self) -> int | None:
        if self._speed <= 0:
            return None
        return self._since + self._frames_until_grant(self._speed)

    def _jump_limit(self, dt: float | None, speed: int) -> int:
        period = self._period(speed)
        cap = self.MAX_JUMP_CAP
        if period > 1:
            cap = min(cap, period - 1)
        cap = max(self.MAX_JUMP, cap)
        if dt is None or dt <= 0.0:
            return min(self.MAX_JUMP, cap)
        est = int(math.ceil(dt * self.FRAME_RATE_MAX)) + 2
        return max(self.MAX_JUMP, min(est, cap))

    def _gap_ambiguous(
        self,
        dt: float | None,
        k: int,
        limit: int,
        speed: int,
    ) -> bool:
        if dt is None or dt <= 0.0 or k <= 1:
            return False
        period = self._period(speed)
        if period <= 1:
            return False
        est = int(math.ceil(dt * self.FRAME_RATE_MAX)) + 2
        if est <= limit:
            return False
        return (est - k) >= period - 2

    def _confirmed_neg_locked(self, neg_obs: bool | None) -> bool | None:
        if neg_obs is None:
            return None
        obs = bool(neg_obs)
        if self._neg_pending is not None and obs == self._neg_pending:
            self._neg_hits += 1
        else:
            self._neg_pending = obs
            self._neg_hits = 1
        if self._neg_hits >= self.NEG_CONFIRM_FRAMES:
            return obs
        return None

    def _update_fp24_locked(
        self,
        width: int,
        cap_bright: bool,
        neg_raw: bool | None,
        ts: float,
    ) -> None:
        dt = None if self._last_update_t is None else max(0.0, ts - self._last_update_t)
        self._last_update_t = ts
        self._reanchored_on_last_tick = False
        if dt is not None:
            self._exp_lo += dt * self._tick_rate[0]
            self._exp_hi += dt * self._tick_rate[1]

        if self._rate_percent <= 0.0 or self._speed <= 0 or self._required <= 0:
            self._warn = "回费速度为 0：费用条不增长，帧号不可用；请检查回费速度设置"
            self._last_delta = 0
            self._uncertainty = 0
            return

        if self._neg_override is not None:
            neg_obs: bool | None = bool(self._neg_override)
        else:
            neg_obs = self._confirmed_neg_locked(neg_raw)

        self._feed_rate_samples_locked(width, cap_bright, neg_obs)

        if self._need_anchor:
            neg_state = self._neg if neg_obs is None else bool(neg_obs)
            best: tuple[
                tuple[int, float, float],
                float,
                int,
                tuple[int, int, int, int, int],
            ] | None = None
            for rate, _normal, speed in self._active_speeds(neg_state):
                period = max(1, self._period(speed))
                found = self._search(width, cap_bright, period, speed)
                if found is None and width >= FULL_MIN:
                    for start_acc in (self._required - 1, self._required - speed // 2):
                        if self._state_ok(start_acc, width, cap_bright, speed):
                            found = (0, start_acc, max(0, period - 1), 0, 0)
                            break
                if found is None:
                    continue
                err = found[4]
                key = (err, abs(rate - self._rate_percent), rate)
                if best is None or key < best[0]:
                    best = (key, rate, speed, found)
            if best is None:
                self._warn = (
                    f"费用条起锚失败（width={width}）：帧号不可用；"
                    "请检查费用条是否被遮挡、游戏 UI 是否为 100%"
                )
                self._last_delta = 0
                self._uncertainty = 0
                return
            _, rate, _speed, found = best
            self._apply_rate_locked(rate, neg_state)
            _, acc, since, unc, _ = found
            self._exp_lo = self._exp_hi = 0.0
            self._sign_seen = False
            self._acc = acc
            self._since = since
            self._uncertainty = unc
            self._need_anchor = False
            self._reanchored_on_last_tick = True
            self._fail_streak = 0
            self._warn = ""
            self._last_delta = 0
            self._mark_ok_locked(ts)
            return

        use_neg = self._neg if neg_obs is None else bool(neg_obs)
        # 上次进 / 出负费留下的、还分不清的相位；不走正常匹配就作废
        alts, self._neg_alts, self._pending_alts = self._neg_alts, [], []
        # 这一张减号刚变（进 / 出负费）
        neg_flip: bool | None = (
            bool(neg_obs) if neg_obs is not None and bool(neg_obs) != self._neg else None
        )
        switched = False
        limit = self._jump_limit(dt, self._speed)
        found: tuple[int, int, int, int, int] | None = None
        if neg_flip is not None:
            # 上一张到这一张之间哪一帧换的速度不知道：每种分法都试（半步修正）
            alt_speed = self._neg_speed if neg_obs else self._normal_speed
            if alt_speed > 0 and alt_speed != self._speed:
                found = self._search_split(
                    width,
                    cap_bright,
                    max(limit, self._jump_limit(dt, alt_speed)),
                    self._speed,
                    alt_speed,
                    self._sign_seen,
                )
                if found is not None:
                    self._apply_rate_locked(self._rate_percent, use_neg)
                    switched = True
        if found is None:
            if alts and neg_flip is None:
                found = self._search_hypotheses(width, cap_bright, limit, alts, dt)
            else:
                found = self._search(width, cap_bright, limit, self._speed)
        if found is None and width >= FULL_MIN:
            found = self._late_full_state(limit)

        if found is None and self._auto_detect:
            best_cand = self._best_candidate(width, cap_bright, use_neg, limit)
            if best_cand is not None:
                rate, _normal, _speed, candidate_found = best_cand
                if self._confirm_candidate_locked(rate):
                    self._apply_rate_locked(rate, use_neg)
                    found = candidate_found
                    switched = True
                else:
                    self._warn = f"检测到回费速度 {rate:g}%，确认中"
                    self._last_delta = 0
                    self._uncertainty = 0
                    return

        if found is None and self._armed and self._ok_t is not None:
            # 跟丢：帧号停在最后一次对上的地方，不重新起锚（起锚只定相位，帧号会错且不报警）
            self._reset_pending_locked()
            self._enter_lost_locked(ts)
            lo, hi = self._lost_window()
            self._warn = (
                f"费用条对不上（width={width}）：帧号停在 {self._frame}，"
                f"等条重新看清（游戏可能已走 {lo}~{hi} 帧）"
            )
            self._last_delta = 0
            self._uncertainty = 0
            return

        if found is None:
            self._reset_pending_locked()
            self._fail_streak += 1
            if self._fail_streak >= self.FAIL_RELOCK_COUNT:
                self._need_anchor = True
            self._warn = (
                f"费用条匹配失败（width={width}）：帧号暂时冻结；"
                f"窗口 {limit} 帧内没有对得上的状态（条被遮挡或画面切换）"
            )
            self._last_delta = 0
            self._uncertainty = 0
            return

        k, acc, since, unc, _err = found
        if self._gap_ambiguous(dt, k, limit, self._speed) and self._armed and self._ok_t is not None:
            # 漏采太久：按这段时间里的暂停 / 倍速推算范围，再用条长定位
            self._reset_pending_locked()
            self._enter_lost_locked(ts)
            self._relock_locked(width, cap_bright, ts)
            return
        if self._gap_ambiguous(dt, k, limit, self._speed):
            self._reset_pending_locked()
            self._need_anchor = True
            self._warn = (
                f"漏采 {(dt or 0.0) * 1000:.0f}ms 可能超过一个回费周期："
                f"无法唯一反推帧数，帧号冻结在 {self._frame}；请 resync 后重跑"
            )
            self._last_delta = 0
            self._uncertainty = 0
            return

        self._neg_alts = self._pending_alts
        # 现在这一帧的减号看清过没有（同一帧可能拍到好几张，有一张看清就算）
        self._sign_seen = (neg_obs is not None) or (k == 0 and self._sign_seen)

        self._reset_pending_locked()
        self._fail_streak = 0
        if unc == 0:
            if k > 0:
                self._exp_lo = self._exp_hi = 0.0
        else:
            # 条宽连着几张一样（如 0 宽）时帧号先取少的、可能落后：时间接着累计，不清零
            self._exp_lo = max(0.0, self._exp_lo - k)
            self._exp_hi = max(0.0, self._exp_hi - k)
        self._acc = acc
        self._since = since
        self._uncertainty = unc
        self._frame += k
        self._last_delta = k
        self._warn = ""
        self._mark_ok_locked(ts)
        if neg_obs is not None:
            neg_changed = use_neg != self._neg
            self._neg = use_neg
            if not switched:
                self._speed = self._neg_speed if self._neg else self._normal_speed
                if neg_changed and k == 0 and self._speed > 0:
                    refound = self._search(
                        width,
                        cap_bright,
                        self._jump_limit(dt, self._speed),
                        self._speed,
                    )
                    if refound is not None:
                        self._uncertainty = refound[3]

    # ---- Tick ingestion ----
    def on_tick(self, tick: RoiTick, hud: HudSnapshot) -> ClockSnapshot:
        ts = tick.timespan_s if tick.timespan_s > 0.0 else tick.mono_s
        icon_white = getattr(tick, "cost_icon_white", None)
        width, cap_bright, cap_diff = measure_bar_strip(tick.bar_strip, icon_white)
        bar_visible = looks_like_cost_bar_strip(tick.bar_strip, icon_white)
        has_detail = bar_strip_has_detail(tick.bar_strip)
        cost_full = is_cost_full_strip(tick.bar_strip, icon_white)
        neg_raw = (
            read_sign_roi(tick.sign_roi)
            if (self._neg_override is None and tick.sign_roi is not None)
            else None
        )

        due_events: list[RateEvent] = []
        with self._cond:
            if hud.running is not None:
                self._running = hud.running
            if hud.running is not False:
                self._last_running_t = ts
            self._tick_rate = self._tick_rate_locked(hud, ts)
            bullet = bool(hud.bullet)
            if self._bullet is not None and bullet != self._bullet:
                self._bullet_flip_t = ts
            self._bullet = bullet
            # 刚进出子弹时间、图标停着：条宽 0 时条帽可能是一张假亮的闪图，这张不看
            flip_blind = (
                width == 0
                and hud.running is False
                and self._bullet_flip_t is not None
                and ts - self._bullet_flip_t <= BULLET_FLIP_SKIP_S
            )
            # 鼠标压在费用条上：这张不看（2026-12-17，参考 CostBarRulerPlus 的做法）
            cursor_blocked = bool(getattr(tick, "cursor_on_bar", None))

            lc = self._lifecycle.update(
                hud,
                bar_visible=bar_visible,
                bar_has_detail=has_detail,
                bar_width=width if bar_visible else None,
                now_s=ts,
                armed=self._armed,
            )

            if lc.should_arm_zero:
                self._reset_counter_locked(0)
                self._arm_pending = True
                self._armed = False
            elif lc.should_resync:
                self._need_anchor = True
                self._arm_pending = True
                self._armed = False
                self._fail_streak = 0
                self._uncertainty = 0
                self._last_update_t = None

            if not lc.in_battle:
                self._last_delta = 0
                self._reanchored_on_last_tick = False
                eff_warn = self._warn
            else:
                if cost_full:
                    # 条停住了：帧号冻住；等花掉费用、条重新走起来再锚定
                    self._reset_pending_locked()
                    self._need_anchor = True
                    self._clear_lost_locked()
                    self._fail_streak = 0
                    self._uncertainty = 0
                    self._last_delta = 0
                    self._last_update_t = ts
                    self._reanchored_on_last_tick = False
                    self._warn = "费用已满（MAX）：费用条停住，帧号暂时冻结"
                elif self._arm_pending:
                    # Apply any carry-over rate events due at the starting frame before anchoring.
                    due_events.extend(self._apply_rate_events_locked())
                    if bar_visible and not cursor_blocked:
                        self._update_fp24_locked(width, cap_bright, neg_raw, ts)
                        if not self._need_anchor:
                            self._armed = True
                            self._arm_pending = False
                    else:
                        self._last_delta = 0
                        self._reanchored_on_last_tick = False
                else:
                    if not bar_visible or cursor_blocked:
                        self._reset_pending_locked()
                        why = "鼠标压在费用条上" if cursor_blocked else "费用条不可见（被遮挡或画面异常）"
                        if self._armed and not self._need_anchor and self._ok_t is not None:
                            self._enter_lost_locked(ts)
                            lo, hi = self._lost_window()
                            self._warn = (
                                f"{why}：帧号停在 {self._frame}，等条重新看清"
                                f"（游戏可能已走 {lo}~{hi} 帧）"
                            )
                        else:
                            self._fail_streak += 1
                            if self._fail_streak >= self.FAIL_RELOCK_COUNT:
                                self._need_anchor = True
                            self._warn = f"{why}：帧号暂时冻结"
                        self._last_delta = 0
                        self._uncertainty = 0
                        self._reanchored_on_last_tick = False
                    elif self._held_paused(hud.running, ts) or flip_blind:
                        # 游戏停着不会走帧 / 刚进出子弹时间：不拿条帽闪烁去推帧号，也不因此重锚
                        if self._lost:
                            self._accumulate_lost_locked(ts)
                        self._last_update_t = ts
                        self._last_delta = 0
                        self._reanchored_on_last_tick = False
                    elif self._lost:
                        self._last_update_t = ts
                        self._reanchored_on_last_tick = False
                        self._relock_locked(width, cap_bright, ts)
                    else:
                        self._update_fp24_locked(width, cap_bright, neg_raw, ts)
                        if not self._need_anchor:
                            self._armed = True

                due_events.extend(self._apply_rate_events_locked())
                eff_warn = self._unreliable or self._warn
                if lc.zero_width_warn and not eff_warn:
                    eff_warn = "费用条连续 2s 宽度为 0（疑似遮挡、0%回费或 UI 缩放非 100%）"

            snap = ClockSnapshot(
                pkt_seq=int(tick.seq),
                sample_ts=float(ts),
                frame=self._frame,
                uncertainty=self._uncertainty,
                in_battle=lc.in_battle,
                out_of_battle_s=lc.out_of_battle_s,
                armed=self._armed,
                running=self._running if lc.in_battle else hud.running,
                speed_m=float(hud.speed_m),
                bullet=bool(hud.bullet),
                neg_cost=self._neg,
                phase=self._since if self._armed else None,
                cycle_len=self._current_cycle_len() if self._armed else None,
                rate_percent=self._rate_percent,
                bar_width=width if lc.in_battle else None,
                cap_diff=round(float(cap_diff), 1) if lc.in_battle else None,
                warn=eff_warn,
                frame_unreliable=bool(self._unreliable),
                source="cost_bar",
            )
            self._snapshot = snap
            self._cond.notify_all()

        self._fire_rate_callbacks(due_events)
        return snap
