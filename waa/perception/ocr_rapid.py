"""RapidOCR 后端：用 PP-OCR 的 ONNX 模型读游戏界面文字（替代 Windows WinRT OCR）。

为什么换：WinRT 是系统级小模型，中文小字容易串（`Castle-3` 读成 `CastIe-3`），
而且**不返回置信度**——程序没法知道这次读错了，只能靠「比对不上就拦下」兜。
PP-OCR 是检测 + 识别两段式，字典 9 万多字，每行给分数，小字和密排更稳。

模型：默认用 `rapidocr_onnxruntime` 自带的 PP-OCR（随包），也可以用
``model_dir`` 指向自己的一套（例如 MaaFramework 那份 PP-OCRv6：
``det.onnx`` / ``rec.onnx`` / ``keys.txt``）。

线程：RapidOCR 是同步 CPU 推理，调用方在自己的线程/线程池里跑就行；
这里只加一把锁，避免两个线程同时进同一个 onnx session。
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


class RapidOcrEngine:
    """包一层 `rapidocr_onnxruntime`：进 BGR 图，出一行行文字 + 分数 + 框。"""

    def __init__(self, model_dir: str | None = None) -> None:
        self._lock = threading.Lock()
        self._engine: Any = None
        self._api = ""
        self._model_dir = model_dir or os.environ.get("WAA_OCR_MODEL_DIR", "")
        self._failed: str | None = None

    # ---- 生命周期 ----
    def _ensure_engine(self) -> Any:
        if self._engine is not None:
            return self._engine
        if self._failed is not None:
            return None
        engine, api = self._build_engine()
        if engine is None:
            return None
        self._engine, self._api = engine, api
        logger.info("RapidOCR 已就绪（%s，%s 接口）", self._model_dir or "随包模型", api)
        return engine

    def _build_engine(self) -> tuple[Any, str]:
        """两种包装各有各的 API：新包 `rapidocr`(3.x) 返回对象，老包返回元组。"""
        try:  # 新包：rapidocr >= 3（默认 PP-OCRv6）
            from rapidocr import RapidOCR as NewRapid

            return NewRapid(**self._model_kwargs()), "v3"
        except Exception:
            pass
        try:  # 老包：rapidocr_onnxruntime（默认 PP-OCRv3）
            from rapidocr_onnxruntime import RapidOCR as OldRapid

            return OldRapid(**self._model_kwargs()), "v1"
        except Exception as exc:  # pragma: no cover - 取决于环境
            self._failed = f"没装 rapidocr：{exc}"
            logger.warning("RapidOCR 不可用：%s", self._failed)
            return None, ""

    def _model_kwargs(self) -> dict[str, str]:
        """有 model_dir 就指向自己的一套 onnx；没有就用随包模型。"""
        d = self._model_dir
        if not d or not os.path.isdir(d):
            return {}
        det = os.path.join(d, "det.onnx")
        rec = os.path.join(d, "rec.onnx")
        keys = os.path.join(d, "keys.txt")
        if not (os.path.isfile(det) and os.path.isfile(rec)):
            logger.warning("model_dir 里缺 det.onnx / rec.onnx，改用随包模型：%s", d)
            return {}
        kwargs = {
            "det_model_path": det,
            "rec_model_path": rec,
            "det_limit_side_len": "",
            "det_limit_type": "",
        }
        if os.path.isfile(keys):
            kwargs["rec_keys_path"] = keys
        return {k: v for k, v in kwargs.items() if v}

    @property
    def available(self) -> bool:
        return self._ensure_engine() is not None

    # ---- 识别 ----
    def recognize(self, bgr: np.ndarray | None) -> list[dict[str, Any]]:
        """返回 ``[{text, score, x, y, w, h}]``（坐标是这张图自己的像素）。"""
        if bgr is None or getattr(bgr, "size", 0) == 0:
            return []
        engine = self._ensure_engine()
        if engine is None:
            return []
        try:
            with self._lock:
                result = engine(bgr)
        except Exception:
            logger.exception("RapidOCR 识别失败")
            return []
        out: list[dict[str, Any]] = []
        for item in self._iter_items(result):
            try:
                box, text, score = item
            except (TypeError, ValueError):
                continue
            text = str(text or "").strip()
            if not text:
                continue
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            out.append(
                {
                    "text": text,
                    "score": float(score),
                    "x": int(min(xs)),
                    "y": int(min(ys)),
                    "w": int(max(xs) - min(xs)),
                    "h": int(max(ys) - min(ys)),
                }
            )
        return out

    def _iter_items(self, result: Any) -> list[tuple[Any, str, float]]:
        """把两种包装的结果统一成 [(box, text, score)]。"""
        if result is None:
            return []
        if self._api == "v3":
            boxes = getattr(result, "boxes", None) or []
            txts = getattr(result, "txts", None) or []
            scores = getattr(result, "scores", None) or []
            return [
                (boxes[i], str(txts[i]), float(scores[i]))
                for i in range(min(len(boxes), len(txts)))
            ]
        rows, _elapse = result if isinstance(result, tuple) else (result, None)
        items: list[tuple[Any, str, float]] = []
        for row in rows or []:
            try:
                items.append((row[0], str(row[1]), float(row[2])))
            except (TypeError, IndexError, ValueError):
                continue
        return items

    def lines(self, bgr: np.ndarray | None) -> list[str]:
        return [r["text"] for r in self.recognize(bgr)]
