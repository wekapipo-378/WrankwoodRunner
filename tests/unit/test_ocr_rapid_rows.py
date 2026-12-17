"""按行识别之后，整屏读字还要能找字（rapidocr 3.x 会把 use_det 记在引擎上）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import numpy as np

from wwr.perception.ocr_rapid import RapidOcrEngine


class _Engine:
    """照 rapidocr 3.x：传进来的 use_det / use_cls 会记住。"""

    def __init__(self) -> None:
        self.use_det = True
        self.use_cls = True

    def __call__(self, _img: Any, use_det: bool | None = None, use_cls: bool | None = None) -> Any:
        if use_det is not None:
            self.use_det = use_det
        if use_cls is not None:
            self.use_cls = use_cls
        return SimpleNamespace(txts=("1-7",), scores=(0.9,))


def _engine() -> tuple[RapidOcrEngine, _Engine]:
    rapid = RapidOcrEngine()
    fake = _Engine()
    rapid._engine, rapid._api = fake, "v3"
    return rapid, fake


def test_rows_restore_detection_settings():
    rapid, fake = _engine()
    got = rapid.recognize_rows(np.zeros((40, 120, 3), np.uint8), [("line", 0.0, 0.0, 1.0, 1.0)])
    assert got == {"line": ("1-7", 0.9)}
    assert (fake.use_det, fake.use_cls) == (True, True)


class _Boom(_Engine):
    def __call__(self, img: Any, use_det: bool | None = None, use_cls: bool | None = None) -> Any:
        super().__call__(img, use_det=use_det, use_cls=use_cls)
        raise RuntimeError("boom")


def test_rows_restore_settings_even_when_engine_fails():
    rapid, _ = _engine()
    boom = _Boom()
    rapid._engine = boom
    assert rapid.recognize_rows(np.zeros((40, 120, 3), np.uint8), [("line", 0.0, 0.0, 1.0, 1.0)]) == {}
    assert (boom.use_det, boom.use_cls) == (True, True)
