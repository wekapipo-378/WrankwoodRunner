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

    # 只给 onnxruntime 两个线程：默认会拉起全核，短时把采帧和游戏渲染挤掉
    # （实机 18:05 那把采帧中位从 16.7ms 掉到 133.6ms）。两线程反而更快：单行 12ms。
    THREADS = 2

    def __init__(self, model_dir: str | None = None) -> None:
        self._lock = threading.Lock()
        self._init_lock = threading.Lock()
        self._engine: Any = None
        self._api = ""
        self._model_dir = model_dir or os.environ.get("WWR_OCR_MODEL_DIR", "")
        self._failed: str | None = None

    # ---- 生命周期 ----
    def _ensure_engine(self) -> Any:
        if self._engine is not None:
            return self._engine
        if self._failed is not None:
            return None
        with self._init_lock:  # 预热线程和自检可能同时进来，只建一份模型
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
        errors: list[str] = []
        try:  # 新包：rapidocr >= 3（默认 PP-OCRv6）
            from rapidocr import RapidOCR as NewRapid

            params = {"EngineConfig.onnxruntime.intra_op_num_threads": self.THREADS}
            return NewRapid(**self._model_kwargs(), params=params), "v3"
        except Exception as exc:  # 缺配置/模型、导入失败等
            errors.append(f"rapidocr(3.x) 初始化失败：{exc!r}")
            logger.warning("rapidocr(3.x) 初始化失败：%r", exc)
        try:  # 老包：rapidocr_onnxruntime（默认 PP-OCRv3）
            from rapidocr_onnxruntime import RapidOCR as OldRapid

            return OldRapid(**self._model_kwargs()), "v1"
        except Exception as exc:  # pragma: no cover - 取决于环境
            errors.append(f"rapidocr_onnxruntime 初始化失败：{exc!r}")
            logger.warning("rapidocr_onnxruntime 初始化失败：%r", exc)
        self._failed = "；".join(errors) or "没有可用的 RapidOCR 包"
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

    @property
    def last_error(self) -> str | None:
        """初始化失败的原因（可用时为 None）；给自检和日志用。"""
        self._ensure_engine()
        return self._failed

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
            # boxes 是 numpy 数组，不能写 ``boxes or []``（会抛 ValueError）
            boxes, txts, scores = (
                getattr(result, name, None) for name in ("boxes", "txts", "scores")
            )
            if boxes is None or txts is None or scores is None:
                return []
            return [(b, str(t), float(s)) for b, t, s in zip(boxes, txts, scores, strict=False)]
        rows, _elapse = result if isinstance(result, tuple) else (result, None)
        items: list[tuple[Any, str, float]] = []
        for row in rows or []:
            try:
                items.append((row[0], str(row[1]), float(row[2])))
            except (TypeError, IndexError, ValueError):
                continue
        return items

    # ---- 固定行位：跳过检测，直接按位置识别（用户 2026-12-05 定）----
    def recognize_rows(
        self, bgr: np.ndarray | None, rows: list[tuple[str, float, float, float, float]]
    ) -> dict[str, tuple[str, float]]:
        """``rows`` 是 ``[(key, x0, y0, x1, y1)]``（相对这张图的比例）；返回 ``{key: (文字, 分数)}``。

        只调识别、不调检测：左面板位置固定，检测占的那一大半时间可以省掉。
        实测 10 行合计 145 毫秒（带检测要 1400 毫秒）。
        """
        if bgr is None or getattr(bgr, "size", 0) == 0 or not rows:
            return {}
        engine = self._ensure_engine()
        if engine is None or self._api != "v3":
            return {}  # 老包没有 use_det=False，走带检测那条路
        out: dict[str, tuple[str, float]] = {}
        pad = max(2, int(round(bgr.shape[0] * 0.008)))
        with self._lock:
            # rapidocr 3.x 会把 use_det / use_cls 记在引擎上：不还原的话，之后整屏读字也不找字了，
            # 永远读空（2026-12-16 查到：详情页按行读过代号后，地图读字全是空的）
            saved = (getattr(engine, "use_det", True), getattr(engine, "use_cls", True))
            try:
                self._rows_locked(engine, bgr, rows, pad, out)
            finally:
                engine.use_det, engine.use_cls = saved
        return out

    def _rows_locked(
        self,
        engine: Any,
        bgr: np.ndarray,
        rows: list[tuple[str, float, float, float, float]],
        pad: int,
        out: dict[str, tuple[str, float]],
    ) -> None:
        h, w = bgr.shape[:2]
        for key, x0, y0, x1, y1 in rows:
            left = max(0, int(round(x0 * w)) - pad)
            top = max(0, int(round(y0 * h)) - pad)
            right = min(w, int(round(x1 * w)) + pad)
            bottom = min(h, int(round(y1 * h)) + pad)
            if right - left < 8 or bottom - top < 8:
                continue
            crop = bgr[top:bottom, left:right]
            try:
                res = engine(crop, use_det=False, use_cls=False)
            except Exception:
                logger.debug("按行识别失败：%s", key, exc_info=True)
                continue
            txts = getattr(res, "txts", None)
            scores = getattr(res, "scores", None)
            if not txts:
                continue
            text = str(txts[0] or "").strip()
            score = float(scores[0]) if scores is not None and len(scores) else 1.0
            if text:
                out[key] = (text, score)

    def lines(self, bgr: np.ndarray | None) -> list[str]:
        return [r["text"] for r in self.recognize(bgr)]
