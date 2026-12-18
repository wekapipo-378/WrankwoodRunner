"""选中场上干员时的面板：在画面上找撤退按钮、技能按钮，看技能是 READY 还是 STOP。

不依赖关卡地图数据。改写自 Cost-bar Plus v1.0.0（明日方舟费用尺·星空计时版，馋老呸、基维鸡尾酒）
``source/Vision.cs`` 的 ``Pixels.Find`` / ``LocateControls`` / ``HasStopMarker`` / ``Correlate``，
以及 ``Observation.SkillHit`` / ``RetreatHit``。原包以 MIT 许可发布（Copyright (c) 2025 Z_06），
许可原文见 ``LICENSES/CostBarPlus-MIT.txt``。

改写时的取舍（用户 2026-12-17 定）：
- 只搬"看画面找按钮、判 READY / STOP"这部分；不读 READY / STOP / 蓄力 的字，不搬部署识别、
  多帧投票、朝向菱形（Facing）、鼠标附近找图标（local）这几块。
- 颜色判断、采样点、阈值和原版一致；原版逐像素循环，这里先用 numpy 一次算出颜色掩码再取样。
- 坐标都是这张画面（游戏内容区）自己的像素。

用法：``find_unit_panel(frame)`` 在选中干员（子弹时间）时调用；没看到左边生命值框返回 None。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

# ---- 颜色掩码（判断式和原版 Vision.cs 一样，B、G、R 取值 0~255） ----


def _channels(frame: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    f = frame.astype(np.int16, copy=False)
    return f[:, :, 0], f[:, :, 1], f[:, :, 2]


def _blue_mask(b: np.ndarray, g: np.ndarray, r: np.ndarray) -> np.ndarray:
    return (b >= 106) & (b - r > 89) & (g - r > 47) & (np.abs(8 * (g - r) - 5 * (b - r)) < 132) & (r < 90)


def _red_mask(b: np.ndarray, g: np.ndarray, r: np.ndarray) -> np.ndarray:
    return (r > 93) & (r < 239) & (r - g > 68) & (r - b > 68) & (g < 100) & (np.abs(g - b) < 39)


def _orange_mask(b: np.ndarray, g: np.ndarray, r: np.ndarray) -> np.ndarray:
    return (r >= 145) & (g > 45) & (g < 195) & (r - g > 54) & (g - b > 26) & (b < 105)


def _light_mask(b: np.ndarray, g: np.ndarray, r: np.ndarray) -> np.ndarray:
    return (b > 143) & (g > 170) & (r > 175)


def _lime_mask(b: np.ndarray, g: np.ndarray, r: np.ndarray) -> np.ndarray:
    return (g > 139) & (g - b > 87) & (g - r > 8) & (g - r < 65) & (r > 110)


def _R(x: float) -> int:  # noqa: N802 - 原版 R()：四舍六入五成双（C# Math.Round 和 Python round 一样）
    return int(round(x))


class _Pixels:
    """一张画面的颜色掩码（按需算、算一次）。越界的点一律当"不是"、灰度当 0。"""

    def __init__(self, frame: np.ndarray) -> None:
        self.H, self.W = frame.shape[:2]
        self._b, self._g, self._r = _channels(frame)
        self._cache: dict[str, np.ndarray] = {}

    def mask(self, name: str) -> np.ndarray:
        m = self._cache.get(name)
        if m is None:
            if name == "gray":
                m = (self._b + 2 * self._g + self._r) // 4
            else:
                fn = {"blue": _blue_mask, "red": _red_mask, "orange": _orange_mask,
                      "light": _light_mask, "lime": _lime_mask}[name]
                m = fn(self._b, self._g, self._r)
            self._cache[name] = m
        return m

    def at(self, name: str, x: int, y: int) -> bool:
        if x < 0 or x >= self.W or y < 0 or y >= self.H:
            return False
        return bool(self.mask(name)[y, x])

    def take(self, name: str, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
        """一批点（numpy 数组）的取值；越界为 False / 0。"""
        m = self.mask(name)
        xs = np.asarray(xs, dtype=np.int64)
        ys = np.asarray(ys, dtype=np.int64)
        ok = (xs >= 0) & (xs < self.W) & (ys >= 0) & (ys < self.H)
        out = np.zeros(xs.shape, dtype=m.dtype)
        out[ok] = m[ys[ok], xs[ok]]
        return out

    def gray(self, x: int, y: int) -> int:
        if x < 0 or x >= self.W or y < 0 or y >= self.H:
            return 0
        return int(self.mask("gray")[y, x])


def _rint(a: np.ndarray) -> np.ndarray:
    return np.rint(a).astype(np.int64)


# ---- 结果 ----


@dataclass(frozen=True)
class UnitPanel:
    """看到的面板。坐标是画面像素；``scale`` 是界面缩放（原版的 S）。"""

    scale: float
    origin: float  # 左边面板的左缘
    bar: float  # 生命值框的上缘
    width: int
    height: int
    retreat: tuple[float, float] | None = None  # 撤退图标中心；None = 没看到（没选中场上干员）
    button: tuple[float, float] | None = None  # 技能按钮中心；None = 没看到
    ready: bool = False  # 按钮下面有黄绿色 READY 条
    stop: bool = False  # 按钮上有橙色停止开关（技能正在生效，点了是关技能）
    icon_match: bool = False  # 按钮图标和左边面板的技能小图标对得上

    @property
    def selected(self) -> bool:
        return self.retreat is not None

    @property
    def can_activate(self) -> bool:
        """按钮能点：有 STOP，或有 READY 且（图标对得上或看到了撤退图标）。原版还有"蓄力"一支，要认字，没搬。"""
        return self.button is not None and (self.stop or (self.ready and (self.icon_match or self.selected)))

    @property
    def name_box(self) -> tuple[int, int, int, int]:
        """左边面板干员名那一行：(x, y, w, h)，可能部分出画面。"""
        s = self.scale
        return (_R(self.origin + 10 * s), _R(self.bar - 123 * s), _R(169 * s), _R(24 * s))

    def name_crop(self, frame: np.ndarray) -> np.ndarray | None:
        x, y, w, h = self.name_box
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(frame.shape[1], x + w), min(frame.shape[0], y + h)
        if x1 - x0 < 5 or y1 - y0 < 4:
            return None
        return np.ascontiguousarray(frame[y0:y1, x0:x1])

    def skill_hit(self, x: float, y: float) -> bool:
        if self.button is None:
            return False
        s = self.scale
        dx, dy = abs(x - self.button[0]), abs(y - self.button[1] - 7 * s)
        return dx < 68 * s and dy < 72 * s and dx + dy < 94 * s

    def retreat_hit(self, x: float, y: float) -> bool:
        if self.retreat is None:
            return False
        s = self.scale
        dx, dy = abs(x - self.retreat[0]), abs(y - self.retreat[1])
        return dx < 56 * s and dy < 56 * s and dx + dy < 76 * s


# ---- 生命值框：定界面缩放和左边面板位置（原版 Find，partial=False） ----


def _find_hp_badge(px: _Pixels) -> tuple[float, float, float] | None:
    W, H = px.W, px.H
    if W < 300 or H < 180:
        return None
    scale = min(H / 580.0, W / 1031.0)
    dy = max(1, _R(scale * 2))
    y0, y1 = _R(H * 0.30), _R(H * 0.59)
    x0, x1 = _R(scale * 233), min(W - 1, _R(scale * 395))
    blue = px.mask("blue")
    if x1 <= x0 + 1 or y1 <= y0:
        return None
    # 左缘：本点蓝、左边不蓝、右边蓝
    rows = np.arange(y0, y1, dy)
    sub = blue[rows, :]
    cols = np.arange(x0, x1)
    left_ok = sub[:, cols - 1] if x0 >= 1 else np.zeros((len(rows), len(cols)), bool)
    edge = sub[:, cols] & ~left_ok & sub[:, np.minimum(cols + 1, W - 1)]
    best, bx, by = 0, 0, 0
    for ri, ci in zip(*np.nonzero(edge), strict=True):
        y, x = int(rows[ri]), int(cols[ci])
        py = y
        while py > y0 and px.at("blue", x + _R(7 * scale), py - 1) and py > y - 26 * scale:
            py -= 1
        if y - py > dy + 1:
            continue
        score = 0
        for k in range(2, 17, 2):
            j = py + _R(k * scale)
            if px.at("blue", x + 1, j) and not px.at("blue", x - _R(3 * scale), j):
                score += 2
            if px.at("blue", x + _R(72 * scale), j):
                score += 1
        if score < 10:
            continue
        for xx in range(5, 73, 4):
            for yy in range(1, 17, 4):
                if px.at("blue", x + _R(xx * scale), py + _R(yy * scale)):
                    score += 1
        if score < 40:
            continue
        for xx in range(10, 300, 10):
            if px.at("blue", x - _R(xx * scale), py - _R(3 * scale)):
                score += 1
        if score > best:
            best, bx, by = score, x, py
    if best < 49:
        return None
    # 用量出来的生命值框宽度校正模拟器黑边、PC 端缩放
    right = bx
    for x in range(bx + _R(50 * scale), bx + _R(91 * scale) + 1):
        n = sum(1 for j in range(2, 16, 2) if px.at("blue", x, by + _R(j * scale)))
        if n >= 3:
            right = x
    s = (right + 1 - bx) / 75.0
    if s < scale * 0.78 or s > scale * 1.19:
        s = scale
    if abs(bx / 300.0 - s) < 0.038 * scale:
        s = bx / 300.0
    left = bx - 300 * s
    if left < -8 * scale or left > 90 * scale:
        s = bx / 300.0
        left = 0.0
    return s, left, float(by)


# ---- 撤退图标（红色小人） ----

_RED_PTS = (-6, -9, -3, -8, -7, -3, -9, 0, -14, 3, -3, -3, -2, -1, 4, -7, 6, -5, 1, 3, 3, 7, -2, 9,
            -5, 13, -8, 18, 7, 10, 13, 9, 15, -15, 11, -12)
_DARK_PTS = (-15, -11, -12, -5, -1, -14, 13, -4, 10, 2, 16, 0, -11, 11, 0, 17, 12, 17, -19, -1,
             -18, 12, 0, -8)
_GLYPH = ("000000000000000", "000000001000100", "000000000111000", "000000000111000",
          "000011001100100", "000010110110000", "000011110010000", "000010111000000",
          "011100011000000", "000000011000000", "000000101001100", "000001001000000",
          "000011000000000", "000110000000000", "000000000000000")
_GLYPH_ON = np.array([[c == "1" for c in row] for row in _GLYPH], dtype=bool)


def _shape_scores(px: _Pixels, cx: np.ndarray, cy: np.ndarray, s: float) -> np.ndarray:
    k = np.zeros(cx.shape, dtype=np.int64)
    for j in range(0, len(_RED_PTS), 2):
        k += px.take("red", cx + _R(_RED_PTS[j] * s), cy + _R(_RED_PTS[j + 1] * s))
    strong = k >= 8
    if strong.any():
        d = np.zeros(cx.shape, dtype=np.int64)
        for j in range(0, len(_DARK_PTS), 2):
            d += px.take("red", cx + _R(_DARK_PTS[j] * s), cy + _R(_DARK_PTS[j + 1] * s))
        k = np.where(strong, k - d, k)
    return k


def _check_glyph(px: _Pixels, x: int, y: int, s: float) -> bool:
    ii, jj = np.meshgrid(np.arange(15), np.arange(15))
    for oy in range(-2, 3):
        for ox in range(-2, 3):
            xs = x + _rint((3 * ii - 21 + ox) * s)
            ys = y + _rint((3 * jj - 21 + oy) * s)
            red = px.take("red", xs, ys).astype(bool)
            count = int(red.sum())
            hits = int((red & _GLYPH_ON).sum())
            if hits >= 17 and 2.0 * hits / (count + 38) > 0.60:
                return True
    return False


def _find_retreat(px: _Pixels, s: float, origin: float) -> tuple[int, int] | None:
    W, H = px.W, px.H
    step = max(1, _R(1.65 * s))
    ys = np.arange(_R(18 * s), int(np.ceil(H - 45 * s)), step)
    xs = np.arange(max(0, _R(origin + 307 * s)), int(np.ceil(W - 33 * s)), step)
    if len(xs) == 0 or len(ys) == 0:
        return None
    red = px.mask("red")[np.ix_(ys, xs)]
    ry_i, rx_i = np.nonzero(red)  # 按行扫描的顺序，和原版一致
    if len(rx_i) == 0:
        return None
    cx = xs[rx_i] + _R(5 * s)
    cy = ys[ry_i] + _R(3 * s)
    inside = (cx < W - 33 * s) & (cy < H - 45 * s)
    n = _shape_scores(px, cx, cy, s)
    best, found = 0, None
    ax = np.arange(-30, 31, 5)
    ay = np.arange(-20, 21, 5)
    gx, gy = np.meshgrid(ax, ay)
    for i in np.nonzero((n >= 8) & inside)[0]:
        if n[i] <= best:
            continue
        x, y = int(cx[i]), int(cy[i])
        dark = int((px.take("gray", x + _rint(gx * s), y + _rint(gy * s)) < 58).sum())
        if dark >= 79 and _check_glyph(px, x, y, s):
            best, found = int(n[i]), (x, y)
    return found


# ---- 技能正在生效：橙色停止开关 ----


def _switch_at(px: _Pixels, x: int, y: int, z: float, skew: float) -> bool:
    side, edge = _R(8.4 * z), _R(5.1 * z)
    if not px.at("orange", x - side, y) or not px.at("orange", x + side, y):
        return False
    top, bot = y - _R(6 * z), y + _R(4 * z)
    tx, bx = x - _R(skew * 6 * z), x + _R(skew * 4 * z)
    if not px.at("orange", tx, top) or not px.at("light", bx, bot):
        return False
    border = surround = inside = 0
    for k in range(-7, 8, 2):
        cy, cx = y + _R(k * z), x + _R(k * skew * z)
        surround += px.at("orange", cx - side, cy) + px.at("orange", cx + side, cy)
        if px.at("light", cx - edge, cy) or px.at("light", cx - edge + 1, cy):
            border += 1
        if px.at("light", cx + edge, cy) or px.at("light", cx + edge - 1, cy):
            border += 1
        if px.at("orange", cx, cy) if k <= -5 else (k >= -1 and px.at("light", cx, cy)):
            inside += 1
    if surround < 12 or inside < 6 or border < 10:
        return False
    caps = 0
    for k in range(-3, 4):
        u, v = x + _R((k - skew * 10) * z), x + _R((k + skew * 9) * z)
        if px.at("light", u, y - _R(10 * z)) or px.at("light", u, y - _R(9 * z)):
            caps += 1
        if px.at("light", v, y + _R(9 * z)) or px.at("light", v, y + _R(8 * z)):
            caps += 1
    return caps >= 9


def _has_stop_marker(px: _Pixels, x: float, y: float, s: float) -> bool:
    W, H = px.W, px.H
    left, right = max(1, _R(x - 109 * s)), min(W - 2, _R(x + 94 * s))
    top, bottom = max(1, _R(y - 80 * s)), min(H - 2, _R(y + 112 * s))
    if right < left or bottom < top:
        return False
    step, d = max(1, _R(0.8 * s)), max(4, _R(9 * s))
    ys = np.arange(top, bottom + 1, step)
    xs = np.arange(left, right + 1, step)
    gx, gy = np.meshgrid(xs, ys)
    cand = px.take("light", gx, gy).astype(bool) & (
        px.take("orange", gx - d, gy).astype(bool) | px.take("orange", gx + d, gy).astype(bool)
    )
    for j, i in zip(gy[cand], gx[cand], strict=True):
        for k in range(7):
            z = s * (0.76 + k * 0.10)
            if _switch_at(px, int(i), int(j), z, 0) or _switch_at(px, int(i), int(j), z, 0.15) \
                    or _switch_at(px, int(i), int(j), z, -0.15):
                return True
    return False


# ---- READY 黄绿条 ----


def _find_ready(
    px: _Pixels, s: float, origin: float, retreat: tuple[int, int] | None
) -> tuple[float, float] | None:
    W, H = px.W, px.H
    step = max(1, _R(1.65 * s))
    if retreat is not None:
        rx, ry = retreat
        xmin, xmax = _R(rx + 117 * s), min(W, _R(rx + 355 * s))
        ymin, ymax = max(0, _R(ry + 123 * s)), min(H, _R(ry + 350 * s))
    else:
        xmin, xmax, ymin, ymax = _R(origin + 412 * s), W, _R(80 * s), H
    incr = max(1, _R(4 * s))
    ys, xs = np.arange(ymin, ymax, incr), np.arange(xmin, xmax, incr)
    if len(xs) == 0 or len(ys) == 0:
        return None
    gx, gy = np.meshgrid(xs, ys)
    seed = px.take("lime", gx, gy).astype(bool)
    cx, cy = gx[seed], gy[seed]  # 按行扫描的顺序
    if len(cx) == 0:
        return None
    total = np.zeros(cx.shape, dtype=np.int64)
    for dx in range(-42, 43, 7):
        for dy in range(-9, 10, 6):
            total += px.take("lime", cx + _R(dx * s), cy + _R(dy * s))
    i = int(np.argmax(total))  # 第一个最大值，和原版"严格大于才换"一致
    if total[i] < 26:
        return None
    lx, ly = int(cx[i]), int(cy[i])
    wy = np.arange(ly - _R(22 * s), ly + _R(22 * s) + 1, step)
    wx = np.arange(lx - _R(67 * s), lx + _R(67 * s) + 1, step)
    ux, uy = np.meshgrid(wx, wy)
    hit = px.take("lime", ux, uy).astype(bool)
    n = int(hit.sum())
    if not (n > 0 and 710 * s * s < n * step * step < 2800 * s * s):
        return None
    lx, ly = int(ux[hit].sum() // n), int(uy[hit].sum() // n)
    around = 0
    for a in range(-42, 43, 7):
        for b in (-36, 36):
            around += px.at("lime", lx + _R(a * s), ly + _R(b * s))
    if around >= 8:
        return None
    return float(lx - _R(7 * s)), float(ly - _R(64 * s))


# ---- 按钮图标和左边面板技能小图标比对 ----


def _correlate_many(
    px: _Pixels, origin: float, bar: float, panel_s: float, cxs: np.ndarray, cys: np.ndarray, zs: np.ndarray
) -> np.ndarray:
    iy, ix = np.meshgrid(np.arange(-4, 5), np.arange(-4, 5), indexing="ij")
    iy, ix = iy.ravel(), ix.ravel()
    u = px.take("gray", _rint(origin + (36 + 5 * ix) * panel_s), _rint(bar + (92 + 5 * iy) * panel_s)).astype(np.float64)
    vx = _rint(cxs[:, None] + (10 * ix[None, :] + 1.0 * iy[None, :]) * zs[:, None])
    vy = _rint(cys[:, None] + (9.2 * iy[None, :] - 0.6 * ix[None, :]) * zs[:, None])
    v = px.take("gray", vx, vy).astype(np.float64)
    n = float(len(u))
    a, aa = u.sum(), (u * u).sum()
    b, bb, ab = v.sum(axis=1), (v * v).sum(axis=1), (v * u[None, :]).sum(axis=1)
    den = np.sqrt(np.maximum(1.0, (n * aa - a * a) * (n * bb - b * b)))
    return (n * ab - a * b) / den


def _icon_match(
    px: _Pixels, s: float, origin: float, bar: float, x: float, y: float, ready: bool
) -> tuple[float, float, float]:
    """返回 (相关系数, 最佳 x, 最佳 y)。"""
    radius = 3 if ready else 10
    cand = [(_R(x + ix * s * 3.5), _R(y + iy * s * 3.5), s * (1 + 0.12 * iz))
            for iy in range(-radius, radius + 1) for ix in range(-radius, radius + 1) for iz in (-1, 0, 1)]
    arr = np.array(cand, dtype=np.float64)
    corr = _correlate_many(px, origin, bar, s, arr[:, 0], arr[:, 1], arr[:, 2])
    i = int(np.argmax(corr))
    match, mx, my, ms = float(corr[i]), int(arr[i, 0]), int(arr[i, 1]), float(arr[i, 2])
    fine = [(_R(mx + ix * s), _R(my + iy * s)) for iy in range(-4, 5, 2) for ix in range(-4, 5, 2)]
    farr = np.array(fine, dtype=np.float64)
    fc = _correlate_many(px, origin, bar, s, farr[:, 0], farr[:, 1], np.full(len(fine), ms))
    j = int(np.argmax(fc))
    if fc[j] > match:
        match, mx, my = float(fc[j]), int(farr[j, 0]), int(farr[j, 1])
    return match, float(mx), float(my)


# ---- 入口 ----


def find_unit_panel(frame_bgr: np.ndarray | None) -> UnitPanel | None:
    """看一张画面里选中干员的面板。没看到左边的生命值框（没选中任何单位）返回 None。"""
    if frame_bgr is None or getattr(frame_bgr, "ndim", 0) != 3 or frame_bgr.shape[2] < 3:
        return None
    px = _Pixels(frame_bgr[:, :, :3])
    badge = _find_hp_badge(px)
    if badge is None:
        return None
    s, origin, bar = badge
    base = {"scale": s, "origin": origin, "bar": bar, "width": px.W, "height": px.H}
    if _name_box_outside(px, s, origin, bar):
        return None

    retreat_pt = _find_retreat(px, s, origin)
    retreat = (float(retreat_pt[0]), float(retreat_pt[1])) if retreat_pt is not None else None
    button: tuple[float, float] | None = None
    if retreat_pt is not None and retreat_pt[0] + 205 * s < px.W and retreat_pt[1] + 142 * s < px.H:
        button = (float(retreat_pt[0] + _R(229 * s)), float(retreat_pt[1] + _R(172 * s)))
    if button is not None and _has_stop_marker(px, button[0], button[1], s):
        return UnitPanel(**base, retreat=retreat, button=button, stop=True)

    ready_btn = _find_ready(px, s, origin, retreat_pt)
    ready = ready_btn is not None
    if ready_btn is not None:
        button = ready_btn
    icon = False
    if button is not None:
        match, mx, my = _icon_match(px, s, origin, bar, button[0], button[1], ready)
        icon = match > 0.44
        if icon and not ready:
            button = (mx, my)
    return UnitPanel(**base, retreat=retreat, button=button, ready=ready, icon_match=icon)


def _name_box_outside(px: _Pixels, s: float, origin: float, bar: float) -> bool:
    """原版 Crop 返回 null（名字行几乎全在画面外）时整个判定作废。"""
    x, y, w, h = _R(origin + 10 * s), _R(bar - 123 * s), _R(169 * s), _R(24 * s)
    left, top = max(0, x), max(0, y)
    right, bottom = min(px.W, x + w), min(px.H, y + h)
    return right - left < 5 or bottom - top < 4
