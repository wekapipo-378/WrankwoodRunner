"""后台识字和撤退核对的临时识字共用一个 Windows OCR 引擎：要排队，不能撞车。"""

from __future__ import annotations

import asyncio
import types
from typing import Any

import numpy as np
import pytest

from wwr.perception.ocr_service import OcrService


class _OneAtATimeEngine:
    """像 WinRT OcrEngine：上一次 recognize_async 没完就再调，直接报错。"""

    def __init__(self) -> None:
        self.running = False
        self.calls = 0

    async def recognize_async(self, _bitmap: Any) -> Any:
        if self.running:
            raise OSError(22, "Another RecognizeAsync operation is already running!")
        self.running = True
        try:
            await asyncio.sleep(0.05)
            self.calls += 1
            return types.SimpleNamespace(lines=[types.SimpleNamespace(text="芬", words=[])])
        finally:
            self.running = False


def test_concurrent_recognitions_take_turns() -> None:
    svc = OcrService(backend="winrt")  # 这条测的是 WinRT 引擎的排队
    engine = _OneAtATimeEngine()
    svc._get_engine = lambda: engine  # type: ignore[method-assign]

    async def _bitmap(_bgr: np.ndarray) -> Any:
        return types.SimpleNamespace(close=lambda: None)

    svc._bgr_to_bitmap = _bitmap  # type: ignore[method-assign]
    img = np.zeros((10, 10, 3), np.uint8)

    async def _both() -> list[Any]:
        return await asyncio.gather(
            svc._recognize_lines_async(img),
            svc._recognize_boxes_async(img, 0, 0),
        )

    try:
        loop = svc._ensure_worker()
        lines, boxes = asyncio.run_coroutine_threadsafe(_both(), loop).result(timeout=2.0)
    finally:
        svc.close()
    assert lines == ["芬"]
    assert boxes == []  # 假引擎的行没有字框
    assert engine.calls == 2


def test_rows_snapshot_maps_fields() -> None:
    """按行识别：名字、生命、攻防法抗阻挡各自落到对应字段（〇 当 0）。"""
    svc = OcrService(backend="winrt")  # 不加载模型，只手动塞一个假引擎

    class _FakeRapid:
        available = True

        def recognize_rows(self, _bgr, _rows):
            return {
                "name": ("风雪之眼", 0.99),
                "atk": ("攻击100", 1.0),
                "def": ("防御〇", 0.8),
                "res": ("法抗〇", 0.8),
                "block": ("阻挡O", 0.85),
                "hp_value": ("100/100", 1.0),
            }

    svc._rapid = _FakeRapid()  # type: ignore[assignment]
    img = np.zeros((540, 1440, 3), np.uint8)
    snap = asyncio.run(svc._rows_snapshot(img))
    assert snap is not None
    assert snap.name == "风雪之眼"
    assert (snap.hp_cur, snap.hp_max) == (100, 100)
    assert (snap.attack, snap.defense, snap.resist, snap.block) == (100, 0, 0, 0)


def test_rows_snapshot_falls_back_when_empty() -> None:
    svc = OcrService(backend="winrt")

    class _Empty:
        available = True

        def recognize_rows(self, _bgr, _rows):
            return {}

    svc._rapid = _Empty()  # type: ignore[assignment]
    assert asyncio.run(svc._rows_snapshot(np.zeros((540, 1440, 3), np.uint8))) is None


def test_backend_env_switches_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """WWR_OCR_BACKEND 能选引擎：winrt 不建 RapidOCR，rapid 会建（但不加载模型）。"""
    monkeypatch.setenv("WWR_OCR_BACKEND", "winrt")
    svc = OcrService()
    assert svc._backend == "winrt" and svc._rapid is None

    monkeypatch.setenv("WWR_OCR_BACKEND", "rapid")
    svc2 = OcrService()
    assert svc2._backend == "rapid" and svc2._rapid is not None

    monkeypatch.delenv("WWR_OCR_BACKEND")
    svc3 = OcrService()
    assert svc3._backend == "rapid"  # 没设环境变量时默认 rapid

    svc4 = OcrService(backend="winrt")
    assert svc4._backend == "winrt"  # 显式传参优先于环境变量


def test_frame_overlay_config_roundtrip(tmp_path) -> None:
    """浮窗设置：坏值收进范围、写回能读出来。"""
    from wwr.ui.frame_overlay import FrameOverlayConfig, read_config, write_config

    p = tmp_path / "frame_overlay.json"
    cfg = write_config(
        p,
        FrameOverlayConfig(enabled=True, font_px=999, alpha=0.0, show_log=False, corner="乱写"),
    )
    assert cfg.font_px == 64 and abs(cfg.alpha - 0.15) < 1e-9
    back = read_config(p)
    assert back.enabled is True and back.show_log is False and back.corner == "top_left"
    write_config(p, FrameOverlayConfig(corner="bottom_right"))
    assert read_config(p).corner == "bottom_right"
    p.write_text('{"enabled": true, "x": 102, "y": 150}', encoding="utf-8")  # 以前存的坐标：忽略
    assert read_config(p) == FrameOverlayConfig(enabled=True)


def test_frame_overlay_lines_respect_switches() -> None:
    from wwr.ui.frame_overlay import FrameOverlayConfig, format_lines

    state = {"frame": 120, "log": "点演习"}
    on = format_lines(FrameOverlayConfig(), state)
    assert on[0].startswith("120") and on[-1] == "点演习"
    off = format_lines(FrameOverlayConfig(show_frame=False, show_time=False, show_log=False), state)
    assert off == []

def test_frame_overlay_time_switch_and_format() -> None:
    from wwr.ui.frame_overlay import FrameOverlayConfig, format_lines, format_timecode

    assert format_timecode(0) == "00:00:00"
    assert format_timecode(45) == "00:01:15"
    assert format_timecode(1800) == "01:00:00"
    assert format_timecode(None) == ""
    state = {"frame": 45, "timecode": format_timecode(45)}
    on = format_lines(FrameOverlayConfig(), state)
    assert on[0] == "45 帧" and on[1] == "00:01:15"
    off = format_lines(
        FrameOverlayConfig(show_frame=False, show_time=False, show_log=False),
        state,
    )
    assert off == []
