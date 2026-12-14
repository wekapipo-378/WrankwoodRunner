"""读费用 / 可部署人数：RapidOCR 按固定位置读，不先找字在哪。

2026-12-13 实机 20261213_214550：带检测那条路每次都抛 ValueError（numpy 数组直接当真假用），
后台识字又占着引擎，`cost` 一直读不出来，所有「按费用判断」的动作都被跳过。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from waa.perception.ocr_rapid import RapidOcrEngine
from waa.perception.ocr_service import OcrService

FRAME = np.zeros((1080, 1920, 3), np.uint8)


class FakeRapid:
    available = True

    def __init__(self, rows=None, lines=()):
        self.rows, self.text_lines, self.detect_calls = rows or {}, list(lines), 0

    def recognize_rows(self, _bgr, wanted):
        keys = {r[0] for r in wanted}
        return {k: v for k, v in self.rows.items() if k in keys}

    def lines(self, _bgr):
        self.detect_calls += 1
        return list(self.text_lines)


def service(fake: FakeRapid) -> OcrService:
    svc = OcrService(backend="winrt")  # 不加载模型
    svc._rapid, svc._rapid_warmed = fake, True  # type: ignore[assignment]
    return svc


def test_rapid_v3_numpy_result_does_not_raise():
    engine = RapidOcrEngine()
    engine._api = "v3"
    box = np.array([[1, 2], [5, 2], [5, 8], [1, 8]], np.float32)
    result = SimpleNamespace(boxes=np.stack([box, box]), txts=("99", "剩余"), scores=(1.0, 0.9))
    assert [(t, s) for _b, t, s in engine._iter_items(result)] == [("99", 1.0), ("剩余", 0.9)]
    assert engine._iter_items(SimpleNamespace(boxes=None, txts=None, scores=None)) == []


@pytest.mark.parametrize(
    ("text", "cost"),
    [("99", 99), ("12", 12), ("O", 0), ("〇", 0), ("1O", 10), ("-5", -5), ("－12", -12),
     ("２", 2)],
)
def test_cost_is_read_from_fixed_row(text: str, cost: int):
    fake = FakeRapid({"cost": (text, 0.9), "deploy_left": ("剩余可放置角色：7", 0.99)})
    svc = service(fake)
    try:
        snap = svc.recognize_sync(FRAME, region="right")
    finally:
        svc.close()
    assert (snap.cost, snap.deploy_left) == (cost, 7)
    assert fake.detect_calls == 0


@pytest.mark.parametrize("row", [None, ("V:", 0.46), ("广", 0.36), ("8", 0.12)])
def test_unreadable_cost_row_falls_back_to_detection_not_a_guess(row):
    """固定位置读不出（或没把握）时退回带检测的读法；两边都没有就是读不出，不许猜。"""
    for lines, cost in ((["41"], 41), ([], None)):
        fake = FakeRapid({"cost": row} if row else {}, lines)
        svc = service(fake)
        try:
            assert svc.recognize_sync(FRAME, region="right").cost == cost
        finally:
            svc.close()
        assert fake.detect_calls == 1


def test_background_reading_never_runs_slow_detection():
    """后台识字只按固定位置读，不占着引擎一秒多把读费用挤超时。"""
    fake = FakeRapid({
        "name": ("风雪之眼", 0.99), "atk": ("攻击100", 1.0), "def": ("防御〇", 0.8),
        "hp_value": ("100/100", 1.0), "cost": ("40", 1.0), "deploy_left": ("剩余可放置角色：7", 1.0),
    })
    svc = service(fake)
    img = np.random.default_rng(0).integers(0, 255, (200, 400, 3), np.uint8)
    try:
        svc._pending_bg = (img, img)
        asyncio.run(svc._drain_bg_async())
        snap = svc.latest()
    finally:
        svc.close()
    assert (snap.name, snap.attack, snap.defense, snap.hp_max) == ("风雪之眼", 100, 0, 100)
    assert (snap.cost, snap.deploy_left) == (40, 7)
    assert fake.detect_calls == 0


def test_background_reuses_result_when_picture_is_unchanged():
    """画面没变就不重复识字，按固定位置读也一样。"""
    fake = FakeRapid({"cost": ("40", 1.0), "atk": ("攻击100", 1.0)})
    seen: list[int] = []
    original = fake.recognize_rows
    fake.recognize_rows = lambda img, rows: seen.append(1) or original(img, rows)  # type: ignore[method-assign]
    svc = service(fake)
    img = np.random.default_rng(0).integers(0, 255, (200, 400, 3), np.uint8)
    try:
        for _ in range(3):
            svc._pending_bg = (img, img)
            asyncio.run(svc._drain_bg_async())
        assert svc.latest().cost == 40
    finally:
        svc.close()
    assert len(seen) == 2  # 左右各一次
