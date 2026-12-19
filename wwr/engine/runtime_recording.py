"""录轴：开始 / 停止被动录轴，录到一个动作就插进当前轴。

从 runtime.py 原样搬出来（只挪位置）；状态（``_doc``、``_axis_recorder``、``_lock`` 等）仍在 ``WwrRuntime.__init__`` 里建。
"""

from __future__ import annotations

import logging
from typing import Any

from wwr.domain.axis import AxisAction, AxisDocument, AxisMeta
from wwr.domain.state import DeployedUnit
from wwr.logging_setup import start_session_log, stop_session_log
from wwr.perception import MapProjector

from .recorder import AxisRecorder

# 和 runtime.py 同名，日志里显示的来源不变
logger = logging.getLogger("wwr.engine.runtime")


class RecordingMixin:
    """WwrRuntime 的录轴部分。"""

    # ---- Automatic Axis Recording ----
    def _on_recorded_action(self, action: AxisAction) -> None:
        with self._lock:
            if self._doc is None:
                self._doc = AxisDocument(meta=AxisMeta(name="录轴记录"))
            actions = self._doc.actions
            idx = next((i for i, a in enumerate(actions) if a.frame > action.frame), len(actions))
            actions.insert(idx, action)
            self._doc.ensure_unique_ids()
            try:  # 实时写盘：每录到一个动作就写回轴文件
                self._write_axis_file_locked(self._doc)
            except OSError:
                logger.warning("录轴：写入轴文件失败", exc_info=True)
            proj, rec = self._current_projector, self._axis_recorder
            count = rec.recorded_count if rec is not None else (self._last_recorded_count + 1)
            self._last_recorded_count = count

        if action.kind == "deploy" and action.unit:
            tile_pos = view_front = view_side = None
            if proj is not None and action.pos:
                try:
                    tile_pos, view_front, view_side = proj.query(action.pos)
                except Exception:
                    logger.debug("Projector query failed for recorded pos=%r", action.pos)
            self._state_store.add_deployed(
                DeployedUnit(
                    unit=action.unit, alias=action.alias, pos=action.pos,
                    tile_pos=tile_pos, view_front=view_front, view_side=view_side, direction=action.dir,
                )
            )
        elif action.kind == "retreat":
            if action.unit:
                self._state_store.remove_deployed(action.unit)
            elif action.pos:
                self._state_store.set_deployed([d for d in self._state_store.deployed() if d.pos != action.pos])

        self._event_bus.publish(
            "record_op", action=action.model_dump(mode="json", by_alias=True), recorded_count=count
        )

    def _get_recorder_projector(self) -> MapProjector | None:
        with self._lock:
            return self._current_projector

    def _get_recorder_scope(self) -> list[str] | None:
        with self._lock:
            return (self._doc.referenced_units() or None) if self._doc is not None else None

    def start_recording(self) -> dict[str, Any]:
        """Start passive low-level input recording into the current axis document."""
        with self._lock:
            if self.is_running:
                raise RuntimeError("轴正在运行中，请先停止再录轴")
            if self.is_recording:
                return {"recording": True, "recorded_count": self.recorded_count}
            if self._doc is None:
                self._doc = AxisDocument(meta=AxisMeta(name="录轴记录"))
                self._axis_path = None
            # 开始录轴就确保轴已有文件（没有就按轴名新建）
            self._write_axis_file_locked(self._doc)
            stage_code = self._doc.meta.stage_code

        # 不沿用 _current_projector：启动时的资源检查（哪怕"已是最新"）会把它清成 None。
        # 和开跑一样按关卡代号重新解析；解析不了照样录，只是部署记不了格子位置。
        projector = self._resolve_projector(stage_code)
        try:
            log_path = start_session_log(prefix="record")
        except Exception:
            log_path = None
            logger.debug("start_session_log failed", exc_info=True)
        if projector is None:
            logger.warning(
                "录轴：轴没选关卡或本地没有关卡 %r 的地图，部署记不了格子位置、点地图认不出是谁"
                "（技能 / 撤退会改读面板上的名字）",
                stage_code,
            )
        logger.info("录轴：开始（关卡 %s，日志 %s）", stage_code or "没选", log_path or "没写成")

        with self._lock:
            if self.is_running:
                stop_session_log()
                raise RuntimeError("轴正在运行中，请先停止再录轴")
            if self.is_recording:
                return {"recording": True, "recorded_count": self.recorded_count}
            if projector is not None:
                self._current_projector = projector
            recorder = AxisRecorder(
                state_store=self._state_store,
                get_frame_fn=self._clock_pump.latest_frame,
                get_geom_fn=self._clock_pump.latest_geom,
                card_detector=self._card_detector,
                projector_fn=self._get_recorder_projector,
                ocr_service=self._ocr_service,
                on_action=self._on_recorded_action,
                listener=self._input_listener,
                scope_units_fn=self._get_recorder_scope,
            )
            self._axis_recorder, self._last_recorded_count = recorder, 0

        try:
            recorder.start()
        except Exception:
            with self._lock:
                if self._axis_recorder is recorder:
                    self._axis_recorder = None
            stop_session_log()
            raise
        self._event_bus.publish("record_start", recording=True, recorded_count=0)
        return {"recording": True, "recorded_count": 0}

    def stop_recording(self) -> dict[str, Any]:
        """Stop passive input recording and release low-level OS hooks."""
        with self._lock:
            recorder, self._axis_recorder = self._axis_recorder, None
        if recorder is None:
            return {"recording": False, "recorded_count": self._last_recorded_count}
        was_recording = recorder.recording
        recorder.stop()
        count = int(recorder.recorded_count)
        logger.info("录轴：停止，共记下 %d 个动作", count)
        stop_session_log()
        with self._lock:
            self._last_recorded_count = count
        if was_recording:
            self._event_bus.publish("record_stop", recording=False, recorded_count=count)
        return {"recording": False, "recorded_count": count}
