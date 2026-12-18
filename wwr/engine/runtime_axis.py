"""轴文件读写：列出、打开、新建、保存、导入 JSON / xlsx、导出战报、地图。

从 runtime.py 原样搬出来（只挪位置）；状态（``_doc``、``_lock`` 等）仍在 ``WwrRuntime.__init__`` 里建。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any

from wwr.domain.axis import AxisDocument, AxisMeta
from wwr.io import (
    export_report_xlsx,
    import_wwr_xlsx,
    list_axis_files,
    load_axis_json,
    parse_axis_json,
    save_axis_json,
)
from wwr.paths import app_root
from wwr.perception import MapProjector

# 和 runtime.py 同名，日志里显示的来源不变
logger = logging.getLogger("wwr.engine.runtime")


def _sanitize_filename(name: str, fallback: str = "axis") -> str:
    cleaned = "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in (name or "").strip())
    return cleaned.strip(" .") or fallback


class AxisFilesMixin:
    """WwrRuntime 的轴文件部分。"""

    # ---- Axis CRUD & Import/Export ----
    def list_axes(self) -> list[dict[str, Any]]:
        return list_axis_files(self._axes_dir)

    def _resolve_axis_path(self, path: str) -> str:
        raw = str(path or "").strip()
        if not raw:
            raise ValueError("轴文件路径不能为空")
        if os.path.isabs(raw) or os.path.exists(raw):
            return os.path.abspath(raw)
        candidate = os.path.join(self._axes_dir, raw)
        return os.path.abspath(candidate if os.path.exists(candidate) else raw)

    def _resolve_projector(self, stage_code: str) -> MapProjector | None:
        code = str(stage_code or "").strip()
        if not code:
            return None
        with self._lock:
            if code in self._projector_cache:
                return self._projector_cache[code]
        try:
            proj = MapProjector.from_code(code, levels_path=self._levels_path)
        except (FileNotFoundError, KeyError, ValueError) as exc:
            logger.debug("Map payload unavailable for stage %r: %r", code, exc)
            return None
        with self._lock:
            self._projector_cache[code] = proj
        return proj

    def get_map_payload(self, stage_code: str) -> dict[str, Any] | None:
        proj = self._resolve_projector(stage_code)
        return proj.to_web_payload() if proj is not None else None

    def _apply_doc(
        self,
        doc: AxisDocument,
        *,
        axis_path: str | None,
        event_kind: str,
        event_path: str | None = None,
        preserve_path: bool = False,
        reset_results: bool = False,
    ) -> dict[str, Any] | None:
        for action in doc.actions:
            if action.when and action.when.strip():
                # 0.2.0 先不开放执行条件（用户 2026-12-16 定）；以后放开改回 validate_condition(action.when)
                raise ValueError(
                    f"这版（0.2.0）不支持执行条件：第 {action.frame} 帧的动作带了条件「{action.when.strip()}」，"
                    "请删掉条件再加载"
                )
        doc.ensure_unique_ids()
        proj = self._resolve_projector(doc.meta.stage_code)

        with self._lock:
            self._doc = doc
            if not preserve_path:
                self._axis_path = axis_path
            self._current_projector = proj
            scheduler, running, nav = self._scheduler, self.is_running, self._nav_loop

        self._card_detector.set_scope(doc.referenced_units())
        if reset_results and not running:
            self._state_store.reset_results()
            self._state_store.set_error("")
        problem = nav.round_problem(doc) if running and nav is not None else None
        if problem is not None and nav is not None and problem.startswith("关卡"):
            # 换关卡：立刻停，新关卡的地图不套到正在打的这一把上
            text = f"{problem}，自动重开停下"
            logger.warning(text)
            self._state_store.set_error(text)
            nav.request_stop(problem)
            if scheduler is not None:
                scheduler.request_stop()
        elif running and scheduler is not None:
            scheduler.projector = proj
            scheduler.hot_update_axis(doc)
        elif not running:
            self._clock_pump.switch_clock(
                doc.settings.clock_mode, doc, preserve_frame=True, handoff=True
            )
        if problem is not None and not problem.startswith("关卡"):
            logger.info(
                "自动重开：%s，轴打完就暂停游戏并停下，交给你手动打"
                "（轴已经打完的话，这一把判完结果后停，不再重开）",
                problem,
            )

        extra: dict[str, Any] = {"path": event_path} if event_kind == "axis_loaded" else {}
        self._event_bus.publish(
            event_kind,
            name=doc.meta.name,
            stage_code=doc.meta.stage_code,
            action_count=len(doc.actions),
            **extra,
        )
        return proj.to_web_payload() if proj is not None else None

    def load_axis_file(self, path: str) -> tuple[AxisDocument, list[str], dict[str, Any] | None]:
        resolved = self._resolve_axis_path(path)
        if not os.path.isfile(resolved):
            raise FileNotFoundError(f"找不到轴文件：{resolved}")
        ext = os.path.splitext(resolved)[1].lower()
        if ext == ".xlsx":
            doc, warnings = import_wwr_xlsx(resolved)
            axis_path = None
        elif ext == ".json":
            doc, warnings, axis_path = load_axis_json(resolved), [], resolved
        else:
            raise ValueError(f"不支持的轴文件格式：{ext}（仅支持 .json / .xlsx）")
        map_payload = self._apply_doc(
            doc, axis_path=axis_path, event_kind="axis_loaded", event_path=resolved, reset_results=True
        )
        return doc, warnings, map_payload

    def new_axis(self, name: str, stage_code: str) -> tuple[AxisDocument, dict[str, Any] | None]:
        doc = AxisDocument(
            meta=AxisMeta(name=(name or "").strip() or "新建轴", stage_code=(stage_code or "").strip())
        )
        map_payload = self._apply_doc(doc, axis_path=None, event_kind="axis_updated", reset_results=True)
        return doc, map_payload

    def update_current_axis(self, doc: AxisDocument) -> tuple[AxisDocument, dict[str, Any] | None]:
        map_payload = self._apply_doc(
            doc, axis_path=None, event_kind="axis_updated", preserve_path=True, reset_results=False
        )
        return doc, map_payload

    def save_current_axis(self, path: str | None = None, doc: AxisDocument | None = None) -> str:
        if doc is not None:
            self.update_current_axis(doc)
        with self._lock:
            cur_doc, cur_path = self._doc, self._axis_path
        if cur_doc is None:
            raise ValueError("当前没有可保存的轴文档")

        if path is not None and str(path).strip():
            raw = str(path).strip()
            if not os.path.isabs(raw) and not raw.lower().endswith(".json"):
                raw += ".json"
            target = os.path.abspath(raw if os.path.isabs(raw) else os.path.join(self._axes_dir, raw))
        elif cur_path and cur_path.lower().endswith(".json"):
            target = os.path.abspath(cur_path)
        else:
            stem = _sanitize_filename(cur_doc.meta.name or cur_doc.meta.stage_code, "axis")
            target = os.path.abspath(os.path.join(self._axes_dir, f"{stem}.json"))

        save_axis_json(cur_doc, target)
        with self._lock:
            self._axis_path = target
        self._event_bus.publish("axis_saved", path=target)
        return target

    def import_json_text(self, raw: str) -> tuple[AxisDocument, dict[str, Any] | None]:
        doc = parse_axis_json(raw)
        map_payload = self._apply_doc(
            doc, axis_path=None, event_kind="axis_loaded", event_path=None, reset_results=True
        )
        return doc, map_payload

    def import_xlsx_file(self, path: str) -> tuple[AxisDocument, list[str], dict[str, Any] | None]:
        resolved = self._resolve_axis_path(path)
        doc, warnings = import_wwr_xlsx(resolved)
        map_payload = self._apply_doc(
            doc, axis_path=None, event_kind="axis_loaded", event_path=resolved, reset_results=True
        )
        return doc, warnings, map_payload

    def export_report(self, path: str | None = None) -> str:
        with self._lock:
            doc = self._doc
        if doc is None:
            raise ValueError("当前没有已加载的轴，无法导出战报")
        if path is not None and str(path).strip():
            target = os.path.abspath(str(path).strip())
        else:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            stem = _sanitize_filename(doc.meta.name or doc.meta.stage_code, "axis")
            target = os.path.join(app_root(), "out", "reports", f"{stem}_{stamp}_report.xlsx")
        saved = export_report_xlsx(doc, self._state_store.snapshot().results, target)
        self._event_bus.publish("report_exported", path=saved)
        return saved
