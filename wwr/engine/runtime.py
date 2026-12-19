"""Unified WWR v2 runtime facade (`WwrRuntime`) for FastAPI Server and CLI.

Composes `ClockPump`, `AxisScheduler`, `AxisRecorder`, `GlobalHotkeyManager`,
`ResourceManager`, and JSON-first axis document CRUD with 100% API compatibility.
"""

from __future__ import annotations

import inspect
import logging
import os
import threading
from collections.abc import Callable
from typing import Any

from wwr.domain.axis import AxisAction, AxisDocument, AxisMeta
from wwr.io import RunRecorder
from wwr.nav.nav_loop import NavLoop
from wwr.paths import app_root
from wwr.perception import (
    CardDetector,
    HudDetector,
    MapProjector,
    OcrService,
    StageDetector,
    clear_map_cache,
)
from wwr.platform import (
    CaptureBus,
    GlobalHotkeyManager,
    LowLevelInputListener,
    TouchDevice,
    focus_window,
    input_win32,
    is_foreground,
)
from wwr.platform.input_gate import InputGate
from wwr.resources.manager import LEVELS_PATH, ResourceManager
from wwr.ui.frame_overlay import FrameOverlay
from wwr.ui.frame_overlay import (
    read_config as read_overlay_config,
)

from .clock_pump import VALID_CLOCK_MODES, ClockPump
from .event_bus import EventBus
from .primitives import ActionPrimitives
from .recorder import AxisRecorder
from .runtime_axis import AxisFilesMixin
from .runtime_battle_entry import BattleEntryMixin
from .runtime_overlay import OverlayHotkeysMixin
from .runtime_recording import RecordingMixin
from .runtime_rounds import NavRoundsMixin
from .scheduler import AxisScheduler
from .selftest import run_runtime_selftest
from .state_store import BattleStateStore

logger = logging.getLogger("wwr.engine.runtime")


def _call_compatible(fn: Any, **kwargs: Any) -> Any:
    """Invoke ``fn`` passing only keyword arguments accepted by its signature."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(**kwargs)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    return fn(**{k: v for k, v in kwargs.items() if k in params})


class WwrRuntime(
    AxisFilesMixin, RecordingMixin, OverlayHotkeysMixin, BattleEntryMixin, NavRoundsMixin
):
    """Unified runtime facade for FastAPI server, WebSocket hub, and CLI."""

    def __init__(
        self,
        *,
        axes_dir: str | None = None,
        levels_path: str | None = None,
        capture_bus: CaptureBus | None = None,
        touch: Any = None,
        pause_method: str = "esc",
        step_method: str = "touch",
        ocr_service: OcrService | None = None,
        card_detector: CardDetector | None = None,
        hud_detector: HudDetector | None = None,
        stage_detector: StageDetector | None = None,
        resource_manager: ResourceManager | None = None,
        hotkey_manager: GlobalHotkeyManager | None = None,
        input_listener: LowLevelInputListener | None = None,
        enable_hotkeys: bool = True,
        auto_discover_window: bool = True,
        auto_update_resources: bool = False,
    ) -> None:
        self._overlay_path = os.path.join(app_root(), "out", "frame_overlay.json")
        self._overlay: FrameOverlay | None = None
        self._overlay_cfg = read_overlay_config(self._overlay_path)
        self._last_log_line: str = ""
        self._pause_method = pause_method
        self._step_method = step_method
        self._axes_dir = os.path.abspath(axes_dir) if axes_dir is not None else os.path.join(app_root(), "axes")
        self._levels_path = levels_path if levels_path is not None else LEVELS_PATH
        self._nav_dev_path = os.path.join(app_root(), "out", "nav_dev.json")
        self._foreground_path = os.path.join(app_root(), "out", "foreground.json")
        self._lock = threading.RLock()
        self._event_bus = EventBus()
        self._state_store = BattleStateStore(initial_phase="idle")
        self._wire_phase_events()

        self._card_detector = card_detector if card_detector is not None else CardDetector()
        self._stage_detector = stage_detector if stage_detector is not None else StageDetector()
        self._ocr_service = ocr_service if ocr_service is not None else OcrService()
        self._resource_manager = (
            resource_manager
            if resource_manager is not None
            else ResourceManager(on_cache_clear=self._on_resource_cache_clear)
        )
        self._clock_pump = ClockPump(
            state_store=self._state_store,
            event_bus=self._event_bus,
            hud_detector=hud_detector if hud_detector is not None else HudDetector(),
            stage_detector=self._stage_detector,
            ocr_service=self._ocr_service,
            capture_bus=capture_bus,
            auto_discover_window=auto_discover_window,
        )
        self._clock_pump.set_clock_swap_callback(self._on_clock_swapped)

        self._enable_hotkeys = bool(enable_hotkeys)
        self._auto_update_resources = bool(auto_update_resources)
        self._hotkey_manager = hotkey_manager
        self._touch: Any = touch
        self._owns_touch: bool = touch is None

        self._doc: AxisDocument | None = None
        self._axis_path: str | None = None
        self._projector_cache: dict[str, MapProjector] = {}
        self._current_projector: MapProjector | None = None
        self._scheduler: AxisScheduler | None = None
        self._run_thread: threading.Thread | None = None
        self._nav_loop: NavLoop | None = None
        self._nav_walking = threading.Event()  # 正在按节点表点画面（起跑、回编队）
        self._round_no: int | None = None  # 自动重开第几把，网页状态栏显示
        # F8 急停：所有点击、按键都从闸门过；按 F8 关闸后直接退出整个 WWR
        self._gate = InputGate()
        self._input = self._gate.input(input_win32)
        self._gated_touch: Any = None
        self._exit: Callable[[int], Any] = os._exit
        self._f8_ok = False
        self._recorder: RunRecorder | None = None
        self._recorder_unsub: Any = None
        self._input_listener: LowLevelInputListener | None = input_listener
        self._axis_recorder: AxisRecorder | None = None
        self._last_recorded_count: int = 0
        self._bg_started = False

    # ---- Properties ----
    @property
    def event_bus(self) -> EventBus:
        return self._event_bus

    def _wire_phase_events(self) -> None:
        """阶段变化发成 ``phase`` 事件，写进 events.jsonl（带时间戳，量每一步耗时用）。"""
        bus = self._event_bus
        self._state_store.set_phase_listener(lambda phase: bus.publish("phase", phase=phase))

    @property
    def state_store(self) -> BattleStateStore:
        return self._state_store

    @property
    def clock_pump(self) -> ClockPump:
        return self._clock_pump

    @property
    def is_running(self) -> bool:
        with self._lock:
            if self._nav_loop is not None:
                # 自动重开：看循环自己的标志，覆盖打完到收尾结束的全程
                return bool(
                    self._run_thread is not None
                    and self._run_thread.is_alive()
                    and not self._nav_loop.stopped
                )
            return bool(
                self._run_thread is not None
                and self._run_thread.is_alive()
                and self._scheduler is not None
                and not self._scheduler.stop_event.is_set()
            )

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return bool(self._axis_recorder is not None and self._axis_recorder.recording)

    @property
    def recorded_count(self) -> int:
        with self._lock:
            return int(self._axis_recorder.recorded_count) if self._axis_recorder else int(self._last_recorded_count)

    @property
    def axis_recorder(self) -> AxisRecorder | None:
        with self._lock:
            return self._axis_recorder

    def _on_resource_cache_clear(self) -> None:
        clear_map_cache()
        self._card_detector.clear_cache()
        with self._lock:
            self._projector_cache.clear()
            self._current_projector = None

    # ---- Background Lifecycle & Hotkeys ----
    def start_background(self) -> None:
        """Start capture/clock pump and global hotkeys (safe in offline no-window mode)."""
        with self._lock:
            if self._bg_started:
                return
            self._bg_started = True
        self._start_overlay()
        if self._enable_hotkeys:
            self._start_hotkeys()
        if self._auto_update_resources:
            self._resource_manager.start_background(
                report=lambda res: self._event_bus.publish("resources_updated", **res)
            )
        self._clock_pump.start()

    def shutdown(self) -> None:
        try:
            if getattr(self, "_overlay", None) is not None:
                self._overlay.close()
                self._overlay = None
            tail = getattr(self, "_log_tail", None)
            if tail is not None:
                logging.getLogger("wwr").removeHandler(tail)
                self._log_tail = None
        except Exception:
            logger.debug("关闭浮窗失败", exc_info=True)
        """Cleanly stop recorder, scheduler, clock pump, capture bus, hotkeys, OCR, and touch."""
        steps: list[tuple[str, Any]] = [
            ("stop_recording", self.stop_recording),
            ("stop_run", self.stop_run),
            ("clock_pump.stop", self._clock_pump.stop),
            ("ocr_service.close", self._ocr_service.close),
        ]
        if self._hotkey_manager is not None:
            steps.append(("hotkey_manager.stop", self._hotkey_manager.stop))
        if self._owns_touch and self._touch is not None and hasattr(self._touch, "close"):
            steps.append(("touch.close", self._touch.close))
        for label, fn in steps:
            try:
                fn()
            except Exception:
                logger.debug("%s during shutdown failed", label, exc_info=True)
        if self._owns_touch:
            self._touch = None
        with self._lock:
            self._bg_started = False

    # ---- State & Frame Snapshots ----
    def get_state_dict(self) -> dict[str, Any]:
        store = self._state_store.to_dict()
        with self._lock:
            doc, axis_path = self._doc, self._axis_path
            running, recording, recorded_count = self.is_running, self.is_recording, self.recorded_count
        return {
            **store,
            "running": running,
            "recording": recording,
            "recorded_count": recorded_count,
            "round": self._round_no,
            "axis_path": axis_path,
            "axis": doc.model_dump(mode="json", by_alias=True) if doc is not None else None,
            "custom_bindings": self._card_detector.list_custom_bindings(),
            "game_window_found": self._clock_pump.game_window_found,
            "resources": self._resource_manager.status(),
        }

    def get_frame_dict(self) -> dict[str, Any]:
        return self._clock_pump.get_frame_dict()

    # ---- Clock Calibration & Execution Controls ----
    def calibrate_clock(
        self, frame: int | None = None, offset: int | None = None, mode: str | None = None
    ) -> None:
        """校准；``mode`` 也可以轴运行中切（用户 2026-12-05 定）。

        切模式不立刻换：旧钟接着记，等一张能交接的图才换成新钟（``ClockPump.switch_clock``），
        换好后 ``_on_clock_swapped`` 把新对象交给调度器。帧号按当前值继承，不归零。
        """
        self._clock_pump.calibrate(frame=frame, offset=offset, mode=mode, doc=self._doc)
        with self._lock:
            scheduler, running = self._scheduler, self.is_running
        if running and scheduler is not None:
            scheduler.refresh_rate_events()

    def _on_clock_swapped(self, clock: Any) -> None:
        """切记帧方式交接完成（采帧线程）：轴在跑就把新钟交给调度器。

        不交的话调度器手里那份旧钟没人喂数据，帧号会冻住。
        """
        with self._lock:
            scheduler, running = self._scheduler, self.is_running
        if running and scheduler is not None:
            logger.info("轴运行中切换时钟模式：交接完成，帧号 %d", int(clock.snapshot().frame))
            scheduler.rebind_clock(clock)

    def _ensure_touch(self) -> Any:
        """返回过闸门的触控设备。"""
        if self._touch is None:
            self._touch = TouchDevice()
            self._owns_touch = True
        if self._gated_touch is None or self._gated_touch._target is not self._touch:
            self._gated_touch = self._gate.touch(self._touch)
        return self._gated_touch

    def start_run(self, start_frame: int | None = None, clock_mode: str | None = None) -> None:
        if self.is_recording:
            self.stop_recording()
        with self._lock:
            if self._doc is None:
                raise RuntimeError("请先新建或加载轴文件后再开始运行")
            if self.is_running:
                raise RuntimeError("轴已在运行中")
            bus = self._clock_pump.capture_bus
            if bus is None:
                raise RuntimeError("未检测到游戏窗口，无法启动自动执行")
            doc, hwnd = self._doc, self._clock_pump.hwnd

        # 不要沿用 _current_projector：资源重克隆（_on_resource_cache_clear）会把它
        # 置 None 但 _doc 仍在，直接沿用会带着 None 开跑，每个部署都报
        # "missing unit or tile projection"。这里每次都按当前关卡代号重新解析。
        projector = self._resolve_projector(doc.meta.stage_code)
        if projector is None:
            raise RuntimeError(
                "无法解析关卡地图 %r：本地 levels.json 未就绪或缺失，"
                "请先更新游戏资源后再开始" % doc.meta.stage_code
            )

        nav = None
        checked = self._check_nav_dev(doc, hwnd)
        if checked is not None:
            target, cfg = checked
            nav = NavLoop(
                self._round_watcher(bus, cfg.leak_limit),
                stage_code=doc.meta.stage_code,
                target=target,
                leak_limit=cfg.leak_limit,
                max_failures=cfg.max_failures,
            )
        with self._lock:
            self._nav_loop = nav
        mode_str = str(clock_mode or doc.settings.clock_mode).strip().lower()
        if mode_str not in VALID_CLOCK_MODES:
            raise ValueError(f"不支持的时钟模式：{mode_str!r}")
        scheduler, primitives, recorder, unsub = self._prepare_round(
            doc, projector, hwnd, bus, mode_str, start_frame, leave_battle_is_normal=nav is not None
        )

        t = threading.Thread(
            target=self._run_worker,
            args=(scheduler, primitives, doc, start_frame, recorder, unsub, nav),
            name="wwr-scheduler",
            daemon=True,
        )
        with self._lock:
            self._recorder, self._recorder_unsub, self._scheduler, self._run_thread = (
                recorder,
                unsub,
                scheduler,
                t,
            )
        t.start()

    def stop_run(self) -> None:
        with self._lock:
            scheduler, t, nav = self._scheduler, self._run_thread, self._nav_loop
        if nav is not None:
            nav.request_stop()
        if scheduler is not None:
            scheduler.request_stop()
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=5.0)
        with self._lock:
            if self._run_thread is t:
                self._run_thread = None
            if self._scheduler is scheduler:
                self._scheduler = None
        self._state_store.set_manual_paused(False)

    def _set_manual_pause(self, paused: bool | None) -> bool:
        with self._lock:
            scheduler = self._scheduler
        if scheduler is not None:
            if paused is None:
                return scheduler.toggle_manual_pause()
            (scheduler.pause_manual if paused else scheduler.resume_manual)()
            return paused
        target = (not self._state_store.snapshot().manual_paused) if paused is None else paused
        self._state_store.set_manual_paused(target)
        self._event_bus.publish("manual_pause_requested" if target else "manual_resume_requested")
        return target

    def pause_run(self) -> None:
        self._set_manual_pause(True)

    def resume_run(self) -> None:
        self._set_manual_pause(False)

    def toggle_manual_pause(self) -> bool:
        return self._set_manual_pause(None)

    def _pause_game_in_observe_mode(self) -> bool:
        """没在跑轴时 F5 的暂停：按一次，看到游戏停住返回 True。"""
        hwnd = self._clock_pump.hwnd
        if hwnd > 0 and not is_foreground(hwnd):
            focus_window(hwnd)
        try:
            touch = self._ensure_touch()
        except Exception as exc:
            logger.warning("F5 没法暂停：触控不可用 %r", exc)
            return False
        prim = ActionPrimitives(
            touch=touch,
            input_win32=self._input,
            frame_provider=self._clock_pump.capture_bus,
            state_store=self._state_store,
            geometry=self._clock_pump.latest_geom(),
            event_bus=self._event_bus,
            pause_method=self._pause_method,
            step_method=self._step_method,
        )
        try:
            return prim.pause_now()
        except Exception as exc:
            logger.warning("F5 按暂停失败：%r", exc)
            return False

    def mark_current_frame(self) -> tuple[AxisAction, int]:
        """F5：开了「打轴时暂停」就当场停住游戏，等画面停稳再读帧——记的帧 = 停住的那一帧。"""
        with self._lock:
            if self._doc is None:
                self._doc = AxisDocument(meta=AxisMeta(name="打轴记录"))
            doc, scheduler, running = self._doc, self._scheduler, self.is_running

        if doc.settings.pause_on_mark:
            clk = self._state_store.clock()
            hud = self._state_store.hud()
            game_running = clk.running if clk.running is not None else hud.running
            stopped = True
            if running and scheduler is not None:
                if clk.in_battle:
                    stopped = scheduler.pause_now()  # 轴也一起停住
                elif not scheduler.manual_pause_event.is_set():
                    self.pause_run()  # 还没进战斗：不按键，只让轴等着
            elif clk.in_battle and game_running is True:
                stopped = self._pause_game_in_observe_mode()
            if not stopped:
                logger.warning("F5：按了暂停但没看到游戏停下，这次记的帧可能不准")
            # 认出「已停」的那张图之后再等一张，帧号就不会再变了
            seq = self._state_store.clock().pkt_seq
            self._state_store.wait_clock_seq(seq + 1, timeout_s=0.06)

        frame = int(self._state_store.clock().frame)
        action = AxisAction(frame=frame, kind="noop", enabled=True, note="F5记帧")
        with self._lock:
            self._doc.actions.append(action)
            self._doc.ensure_unique_ids()
            try:  # 实时写盘：记帧即写回轴文件
                self._write_axis_file_locked(self._doc)
            except OSError:
                logger.warning("记帧：写入轴文件失败", exc_info=True)
        if running and scheduler is not None:
            scheduler.hot_update_axis(doc)
        self._event_bus.publish(
            "frame_marked",
            frame=frame,
            action=action.model_dump(mode="json", by_alias=True),
        )
        return action, frame

    # ---- Preview, Custom Card Bindings, Resources & Diagnostics ----
    def get_preview_jpeg(self) -> bytes | None:
        return self._clock_pump.get_preview_jpeg()

    def bind_card_at(self, unit: str, rx: float, ry: float) -> dict[str, Any]:
        """在预览图的 (rx, ry)（画面比例）点一张卡，绑成 `unit` 的临时模板。"""
        frame = self._clock_pump.preview_frame()
        info = self._card_detector.bind_card_at(unit, frame, rx, ry)
        bindings = self._card_detector.list_custom_bindings()
        self._event_bus.publish("card_bound", unit=unit, bindings=bindings)
        return {**info, "bindings": bindings}

    def unbind_card(self, unit: str) -> list[str]:
        self._card_detector.clear_custom_template(unit)
        bindings = self._card_detector.list_custom_bindings()
        self._event_bus.publish("card_unbound", unit=unit, bindings=bindings)
        return bindings

    def update_resources(
        self, force: bool = True, mirror: str | None = None, async_run: bool = False
    ) -> dict[str, Any]:
        if self.is_running:
            return {"status": "error", "message": "轴正在运行，请先停止后再更新资源"}

        def on_progress(prog: Any) -> None:
            if isinstance(prog, dict):
                self._event_bus.publish("resource_progress", **prog)
            else:
                self._event_bus.publish("resource_progress", progress=prog)

        def on_complete(result: Any, *, emit_done: bool = False) -> dict[str, Any]:
            payload = dict(result) if isinstance(result, dict) else {"status": "ok"}
            if payload.get("status") in ("cloned", "updated", "up-to-date"):
                self._on_resource_cache_clear()
            self._event_bus.publish("resources_updated", **payload)
            if emit_done:
                self._event_bus.publish("resource_done", **payload)
            return payload

        if async_run and hasattr(self._resource_manager, "start_update_async"):
            raw_started = _call_compatible(
                self._resource_manager.start_update_async,
                force=force,
                mirror=mirror,
                on_progress=on_progress,
                on_done=lambda res: on_complete(res, emit_done=True),
            )
            started = bool(raw_started.get("started")) if isinstance(raw_started, dict) else bool(raw_started)
            return {"started": started, "status": "running" if started else "busy"}

        result = _call_compatible(
            self._resource_manager.update, force=force, mirror=mirror, on_progress=on_progress
        )
        return on_complete(result, emit_done=False)

    def import_resource_pack(self, zip_path: str) -> dict[str, Any]:
        """导入资源包（网页「导入资源包」）：同步跑完，进度照资源更新那样推给网页。"""
        if self.is_running:
            return {"status": "error", "message": "轴正在运行，请先停止后再导入资源包"}

        def on_progress(prog: Any) -> None:
            if isinstance(prog, dict):
                self._event_bus.publish("resource_progress", **prog)

        result = dict(self._resource_manager.import_pack(zip_path, on_progress=on_progress))
        if result.get("status") == "imported":
            self._on_resource_cache_clear()
        self._event_bus.publish("resources_updated", **result)
        return result

    def run_selftest(self) -> dict[str, Any]:
        """Run non-destructive environment & asset checks for `--selftest` / UI diagnostics."""
        return run_runtime_selftest(
            resource_manager=self._resource_manager, ocr_service=self._ocr_service
        )
