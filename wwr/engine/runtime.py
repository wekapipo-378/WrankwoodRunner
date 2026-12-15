"""Unified WWR v2 runtime facade (`WwrRuntime`) for FastAPI Server and CLI.

Composes `ClockPump`, `AxisScheduler`, `AxisRecorder`, `GlobalHotkeyManager`,
`ResourceManager`, and JSON-first axis document CRUD with 100% API compatibility.
"""

from __future__ import annotations

import inspect
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from typing import Any

import cv2

from wwr import VERSION_CHANNEL, __version__
from wwr.domain.axis import AxisAction, AxisDocument, AxisMeta
from wwr.domain.condition import validate_condition
from wwr.domain.state import DeployedUnit
from wwr.io import (
    RunRecorder,
    export_report_xlsx,
    import_wwr_xlsx,
    list_axis_files,
    load_axis_json,
    parse_axis_json,
    save_axis_json,
)
from wwr.logging_setup import start_session_log, stop_session_log
from wwr.paths import app_root
from wwr.perception import (
    CardDetector,
    HudDetector,
    MapProjector,
    OcrService,
    StageDetector,
    clear_map_cache,
)
from wwr.perception.nav_detector import NavDetector
from wwr.platform import (
    CaptureBus,
    GlobalHotkeyManager,
    LowLevelInputListener,
    TouchDevice,
    client_rect,
    focus_window,
    input_win32,
    is_foreground,
)
from wwr.platform.input_gate import InputGate, set_input_hook, set_state_hook
from wwr.platform.timing import HighResTimer, hybrid_sleep
from wwr.resources.manager import LEVELS_PATH, ResourceManager
from wwr.ui.frame_overlay import (
    FrameOverlay,
    FrameOverlayConfig,
)
from wwr.ui.frame_overlay import (
    read_config as read_overlay_config,
)
from wwr.ui.frame_overlay import (
    write_config as write_overlay_config,
)

from .clock_pump import VALID_CLOCK_MODES, ClockPump
from .event_bus import EventBus
from .nav_config import (
    NavConfig,
    NavConfigError,
    check_auto_restart,
    load_levels,
    parse_nav_config,
    read_nav_config,
    write_nav_config,
)
from .nav_flow import ENTER, entry_for, run_flow
from .nav_hands import WinHands
from .nav_loop import (
    NavLoop,
    RoundWatcher,
    abandon_battle,
    back_to_squad,
    capture_problem,
    start_from_squad,
)
from .nav_policy import Target, TargetError, resolve_target
from .primitives import ActionPrimitives
from .recorder import AxisRecorder
from .scheduler import AxisScheduler
from .selftest import run_runtime_selftest
from .stage_nav import NavResult
from .state_store import BattleStateStore
from .verifier import ActionVerifier

logger = logging.getLogger("wwr.engine.runtime")

# 移动类输入不改变游戏时间，记录里只要「按下」，不要这些噪音
_MOVE_ONLY_INPUTS = frozenset({"touch_move", "mouse_move", "set_cursor", "move_to"})

VK_V = 0x56  # 游戏里「放弃行动」的快捷键


def _sanitize_filename(name: str, fallback: str = "axis") -> str:
    cleaned = "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in (name or "").strip())
    return cleaned.strip(" .") or fallback


def _call_compatible(fn: Any, **kwargs: Any) -> Any:
    """Invoke ``fn`` passing only keyword arguments accepted by its signature."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(**kwargs)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    return fn(**{k: v for k, v in kwargs.items() if k in params})


class WwrRuntime:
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

    def _start_overlay(self) -> None:
        try:
            self._install_log_tail()
            self._ensure_overlay()
        except Exception:
            logger.exception("帧数浮窗初始化失败，不影响主流程")

    def _start_hotkeys(self) -> None:
        try:
            mgr = self._hotkey_manager or GlobalHotkeyManager()
            self._hotkey_manager = mgr
            mgr.register("F5", self._on_hotkey_f5)
            try:
                mgr.register("F7", self._on_hotkey_f7)
            except Exception:
                logger.debug("F7 登记失败（帧数浮窗开关）", exc_info=True)
            f8 = mgr.register("F8", self._on_hotkey_f8, urgent=True)
            started = mgr.start()
            self._f8_ok = f8 is not None and bool(started.get(f8))
            if not self._f8_ok:
                logger.warning("F8 没登记上（可能被别的程序占用）：F8 急停不可用，自动重开不能启动")
        except Exception as exc:
            logger.info("Global hotkeys disabled (%r)", exc)

    # ---- 帧数浮窗 ----
    def get_frame_overlay_config(self) -> dict[str, Any]:
        return asdict(self._overlay_cfg)

    def set_frame_overlay_config(self, cfg: FrameOverlayConfig) -> dict[str, Any]:
        """网页保存浮窗设置：写文件，开/关窗口立即生效（不用重启）。"""
        self._overlay_cfg = write_overlay_config(self._overlay_path, cfg)
        self._ensure_overlay()
        if self._overlay is not None:
            self._overlay.apply_config(self._overlay_cfg)
        return self.get_frame_overlay_config()

    def _ensure_overlay(self) -> None:
        """浮窗关着也先建好（藏着）：跑轴中途才建会把前台从游戏抢走。"""
        if self._overlay is not None:
            return
        try:
            self._overlay = FrameOverlay(self._overlay_cfg, area=self._game_area)
            self._overlay.start()
        except Exception:
            logger.exception("帧数浮窗启动失败，不影响主流程")
            self._overlay = None
            return
        threading.Thread(target=self._overlay_loop, name="wwr-overlay-feed", daemon=True).start()

    def _game_area(self) -> tuple[int, int, int, int] | None:
        """游戏画面在屏幕上的位置；没找到游戏或窗口最小化时返回 None。"""
        hwnd = self._clock_pump.hwnd
        if not hwnd:
            return None
        try:
            left, top, width, height = client_rect(hwnd)
        except OSError:
            return None
        return (left, top, width, height) if width > 0 and height > 0 else None

    def _overlay_loop(self) -> None:
        """把状态喂给浮窗：50 毫秒一次，只读快照，不碰调度。"""
        while (overlay := self._overlay) is not None:
            if not self._overlay_cfg.enabled:
                time.sleep(0.05)
                continue
            snap = self._state_store.snapshot()
            clock = getattr(snap, "clock", None)
            hud = getattr(snap, "hud", None)
            overlay.update(
                {
                    "frame": getattr(clock, "frame", None),
                    "phase": getattr(snap, "phase", None),
                    "speed_m": getattr(hud, "speed_m", None) or getattr(clock, "speed_m", None),
                    "bullet": bool(getattr(hud, "bullet", False)),
                    "log": self._last_log_line,
                }
            )
            time.sleep(0.05)

    def _on_hotkey_f7(self) -> None:
        cfg = self._overlay_cfg
        cfg.enabled = not cfg.enabled
        self.set_frame_overlay_config(cfg)
        logger.info("帧数浮窗：%s（F7）", "开" if cfg.enabled else "关")

    def _install_log_tail(self) -> None:
        """把最后一条 INFO 以上日志记下来给浮窗显示。"""
        outer = self

        class _Tail(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                try:
                    outer._last_log_line = record.getMessage()
                except Exception:
                    pass

        self._log_tail = _Tail(level=logging.INFO)
        self._log_tail.setFormatter(logging.Formatter("%(message)s"))
        # 「wwr」这个 logger 是 propagate=False 的，挂 root 收不到任何东西
        logging.getLogger("wwr").addHandler(self._log_tail)

    def _nav_blocks_hotkey(self, key: str, what: str) -> bool:
        """只有「程序正在按节点表点画面」时拦 F5（用户 2026-12-05 定；F6 已取消）。

        进图、战斗中、等结算都放行——这些时候按 F5 记帧是正常的。
        真正不能按的是程序在连点画面的时候：那时候暂停游戏会让后面的点击落到别的画面上。
        """
        with self._lock:
            nav, t = self._nav_loop, self._run_thread
        if nav is None or t is None or not t.is_alive():
            return False
        if not self._nav_walking.is_set():
            return False
        logger.info("正在点画面，%s（%s）不生效", key, what)
        return True

    def _on_hotkey_f5(self) -> None:
        if self._nav_blocks_hotkey("F5", "记帧"):
            return
        try:
            self.mark_current_frame()
        except Exception:
            logger.exception("F5 hotkey handler failed")

    def _on_hotkey_f8(self) -> None:
        """F8：拦住一切点击、松开按着的键，然后立即退出整个 WWR，不等手上的动作做完。"""
        logger.warning("F8：立即退出 WWR")
        try:
            self._gate.close()
        finally:
            for h in logging.getLogger().handlers:
                try:
                    h.flush()
                except Exception:
                    pass
            self._exit(0)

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
                validate_condition(action.when)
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
            self._clock_pump.switch_clock(doc.settings.clock_mode, doc, preserve_frame=True)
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

    # ---- Clock Calibration & Execution Controls ----
    def calibrate_clock(
        self, frame: int | None = None, offset: int | None = None, mode: str | None = None
    ) -> None:
        """校准；``mode`` 也可以轴运行中切（用户 2026-12-05 定）。

        切模式会建新时钟对象，所以切完要把新对象交给调度器（``rebind_clock``），
        否则调度器手里那份旧对象没人喂数据，帧号会冻住。帧号按当前值继承，不归零。
        """
        self._clock_pump.calibrate(frame=frame, offset=offset, mode=mode, doc=self._doc)
        with self._lock:
            scheduler, running = self._scheduler, self.is_running
        if running and scheduler is not None:
            if mode is not None:
                logger.info(
                    "轴运行中切换时钟模式：%s，继承当前帧号 %d",
                    mode,
                    self._clock_pump.clock_snapshot().frame,
                )
                scheduler.rebind_clock(self._clock_pump.clock)
            scheduler.refresh_rate_events()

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

    def _check_nav_dev(self, doc: AxisDocument, hwnd: int) -> tuple[Target, NavConfig] | None:
        """读 out/nav_dev.json；自动重开开着但不合格就拒绝启动。开着返回目标关和配置，关着返回 None。"""
        try:
            cfg = read_nav_config(self._nav_dev_path)
            if cfg is None or not cfg.auto_restart:
                return None
            from wwr.perception.nav_detector import NavDetector

            target = check_auto_restart(
                cfg,
                stage_code=doc.meta.stage_code,
                end_pause=doc.settings.end_pause,
                levels_path=self._levels_path,
                make_detector=NavDetector,
                client_size=lambda: client_rect(hwnd)[2:],
            )
            if not self._f8_ok:
                raise NavConfigError("F8 没登记上（可能被别的程序占用），按 F8 停不下来")
        except NavConfigError as exc:
            logger.warning("自动重开不能启动：%s", exc)
            raise RuntimeError(f"自动重开不能启动：{exc}") from exc
        logger.info(
            "自动重开配置通过：目标 %s %s，practice=%s，扣 %d 点血就放弃重开"
            "（失败就回到编队再打，成功了停）",
            target.code,
            target.name,
            cfg.practice,
            cfg.leak_limit,
        )
        return target, cfg

    def get_nav_config(self) -> dict[str, Any]:
        """网页读自动重开设置；没文件就是默认值（关着）。"""
        cfg = read_nav_config(self._nav_dev_path) or NavConfig(auto_restart=False)
        return {"auto_restart": cfg.auto_restart, "practice": cfg.practice, "leak_limit": cfg.leak_limit}

    def set_nav_config(self, data: dict[str, Any]) -> dict[str, Any]:
        """网页保存自动重开设置；值不对抛 ``NavConfigError``。下次按开始才生效。"""
        cfg = parse_nav_config(data)
        write_nav_config(self._nav_dev_path, cfg)
        logger.info(
            "网页改了自动重开设置：开关 %s，扣 %d 点血就重开（下次开始生效）",
            "开" if cfg.auto_restart else "关",
            cfg.leak_limit,
        )
        return self.get_nav_config()

    def _round_watcher(self, bus: CaptureBus, leak_limit: int) -> RoundWatcher:
        watcher = RoundWatcher(NavDetector(), bus, leak_limit=leak_limit)
        watcher.on_over_limit = lambda count: self._on_over_limit(leak_limit, count)
        watcher.on_failed = self._on_failed_page
        return watcher

    def _on_failed_page(self) -> None:
        """看血线程叫：认出失败页，让这一把的调度器一离开战斗就收尾（不等满 3 秒）。"""
        with self._lock:
            nav, scheduler = self._nav_loop, self._scheduler
        if nav is None or scheduler is None or nav.stopped or not nav.in_battle:
            return
        logger.info("自动重开：看到失败页，不等离开战斗 3 秒，马上收尾")
        scheduler.request_leave()

    def _on_over_limit(self, limit: int, count: int | None) -> None:
        """看血线程叫：扣血到了设定值，让这一把的调度器做完手上的动作就退出。"""
        with self._lock:
            nav, scheduler = self._nav_loop, self._scheduler
        if nav is None or scheduler is None or nav.stopped or not nav.in_battle:
            return
        got = "扣过血" if count is None else f"扣了 {count} 点血"
        text = f"{got}（设定扣 {limit} 点就重开）"
        logger.info("自动重开：%s，手上的动作做完就放弃这一把", text)
        scheduler.request_abandon(text)

    def _prepare_round(
        self,
        doc: AxisDocument,
        projector: MapProjector | None,
        hwnd: int,
        bus: CaptureBus,
        mode_str: str,
        start_frame: int | None,
        *,
        leave_battle_is_normal: bool = False,
    ) -> tuple[AxisScheduler, ActionPrimitives, RunRecorder, Any]:
        """准备新的一把：换时钟、建执行器、挂开局抢暂停，每次全部新建；顺序不能换。"""
        self._clock_pump.switch_clock(
            mode_str,  # type: ignore[arg-type]
            doc,
            preserve_frame=start_frame is None,
            arm_frame=int(start_frame) if start_frame is not None else None,
            reset_offset=start_frame is not None,
        )
        self._card_detector.preload(scope_units=doc.referenced_units())

        verifier = ActionVerifier(card_detector=self._card_detector)
        primitives = ActionPrimitives(
            touch=self._ensure_touch(),
            pause_method=self._pause_method,
            step_method=self._step_method,
            input_win32=self._input,
            frame_provider=bus,
            state_store=self._state_store,
            card_detector=self._card_detector,
            verifier=verifier,
            event_bus=self._event_bus,
        )
        recorder = RunRecorder()
        unsub = self._event_bus.subscribe(recorder.record_event)
        scheduler = AxisScheduler(
            doc=doc,
            state_store=self._state_store,
            event_bus=self._event_bus,
            clock=self._clock_pump.clock,
            primitives=primitives,
            verifier=verifier,
            ocr_service=self._ocr_service,
            projector=projector,
            recorder=recorder,
            hwnd=hwnd,
            is_foreground_fn=is_foreground,
            focus_window_fn=focus_window,
            advance_blind_fn=self._clock_pump.advance_blind,
            frame_offset_fn=lambda: self._clock_pump.frame_offset,
            leave_battle_is_normal=leave_battle_is_normal,
            end_pause_ends_run=leave_battle_is_normal,
        )
        self._clock_pump.set_entry_pause(
            doc.settings.entry_pause, on_pause=primitives.tap_entry_pause
        )
        self._clock_pump.set_clock_tick_callback(
            lambda clk: None if recorder.closed else recorder.record_clock_row(clk)
        )
        set_input_hook(self._input_hook(recorder))
        set_state_hook(self._state_hook(recorder))
        return scheduler, primitives, recorder, unsub

    def _state_hook(self, recorder: RunRecorder) -> Callable[..., None]:
        """程序改了自己对「运行 / 暂停」的判断时记一行：只记录，不影响执行。"""

        def hook(at: float, state: str) -> None:
            snap = self._clock_pump.clock_snapshot()
            recorder.record_input_row(
                sample_ts=at,
                wall=datetime.now().isoformat(timespec="milliseconds"),
                call="state",
                detail="",
                intent=state,
                frame=int(snap.frame),
                speed_m=float(snap.speed_m),
                bullet=bool(snap.bullet),
                running=snap.running,
                phase=self._state_store.snapshot().phase,
            )

        return hook

    def _input_hook(self, recorder: RunRecorder) -> Callable[..., None]:
        """每发一次输入记一行到 input.csv：只记录，不影响发键（钩子里出错也吞掉）。"""

        def hook(sent_at: float, name: str, args: tuple[Any, ...], intent: str) -> None:
            if name in _MOVE_ONLY_INPUTS:  # 移动不改变游戏时间，只添噪音
                return
            snap = self._clock_pump.clock_snapshot()
            detail = ",".join(str(a) for a in args[:2]) if args else ""
            recorder.record_input_row(
                sample_ts=sent_at,
                wall=datetime.now().isoformat(timespec="milliseconds"),
                call=name,
                detail=detail,
                intent=intent,
                frame=int(snap.frame),
                speed_m=float(snap.speed_m),
                bullet=bool(snap.bullet),
                running=snap.running,
                phase=self._state_store.snapshot().phase,
            )

        return hook

    def _finish_round(
        self, scheduler: AxisScheduler, recorder: RunRecorder, unsub: Any
    ) -> None:
        """这一把的收尾：撤开局抢暂停、关运行记录。"""
        self._clock_pump.set_entry_pause(None)
        self._clock_pump.cancel_battle_start()
        for fn in (unsub, recorder.close):
            try:
                fn()
            except Exception:
                pass
        with self._lock:
            if self._recorder is recorder:
                self._clock_pump.set_clock_tick_callback(None)
                self._recorder = self._recorder_unsub = None
            if self._scheduler is scheduler:
                self._scheduler = None

    def _run_worker(
        self,
        scheduler: AxisScheduler,
        primitives: ActionPrimitives,
        doc: AxisDocument,
        start_frame: int | None,
        recorder: RunRecorder,
        unsub: Any,
        nav: NavLoop | None = None,
    ) -> None:
        """跑一把；自动重开时失败回到编队就接着准备、打下一把，直到停。"""
        session_log_path: str | None = None
        try:
            session_log_path = start_session_log(prefix="run")
        except Exception:
            logger.debug("start_session_log failed", exc_info=True)
        try:
            round_no = 1
            self._round_no = round_no if nav is not None else None
            while self._run_round(
                scheduler, primitives, doc, start_frame, recorder, unsub, nav, round_no,
                session_log_path,
            ):  # fmt: skip
                assert nav is not None
                round_no += 1
                self._round_no = round_no
                nxt = self._next_round(nav, round_no)
                if nxt is None:
                    break
                scheduler, primitives, doc, recorder, unsub = nxt
                start_frame = None
        finally:
            self._round_no = None
            try:
                stop_session_log()
            except Exception:
                logger.debug("stop_session_log failed", exc_info=True)

    def _run_round(
        self,
        scheduler: AxisScheduler,
        primitives: ActionPrimitives,
        doc: AxisDocument,
        start_frame: int | None,
        recorder: RunRecorder,
        unsub: Any,
        nav: NavLoop | None,
        round_no: int,
        session_log_path: str | None,
    ) -> bool:
        """打一把并收尾；返回 True 表示失败后已回到编队，要接着打下一把。"""
        again = False
        with self._lock:
            axis_path = self._axis_path
        try:
            if nav is not None:
                nav.start_watch()  # 进图前就开始看：判成败要战斗结尾的血量
            logger.info(
                "=== WWR run start | version=%s (%s) | axis=%s | start_frame=%s | clock=%s"
                " | round=%d | log=%s ===",
                __version__,
                VERSION_CHANNEL,
                axis_path or "(未保存/内存轴)",
                start_frame,
                self._clock_pump.clock_mode,
                round_no,
                session_log_path or "-",
            )
            self._play_round(scheduler, primitives, doc, start_frame, nav)
        except Exception as exc:
            logger.exception("Scheduler worker crashed: %r", exc)
            self._state_store.set_error(f"调度器异常：{exc}")
            self._state_store.set_phase("异常停止")
        finally:
            if nav is not None:
                nav.set_in_battle(False)
            self._finish_round(scheduler, recorder, unsub)
            if nav is not None:
                if scheduler.exit_reason == "abandon" and not nav.stopped:
                    self._abandon_battle(nav)  # 不成就停，下面判结果时会看到停止
                # 调度器已退出、收尾已做完才判：结算前战斗 HUD 会闪回
                judged = nav.finish_round(scheduler.exit_reason)
                if nav.error is not None:
                    self._state_store.set_error(nav.error)
                elif judged and nav.outcome == "failed" and not nav.stopped:
                    if nav.over_fail_limit:
                        text = f"连续失败 {nav.fail_count} 把，已到上限"
                        logger.info("自动重开停下：%s", text)
                        nav.request_stop(text)
                    else:
                        again = self._back_to_squad(nav)
                elif judged and not nav.stopped:
                    text = "任务成功" if nav.outcome == "success" else "任务结果读不准"
                    logger.info("自动重开停下：%s", text)
                    nav.request_stop(text)
            snap = self._state_store.snapshot()
            logger.info(
                "=== WWR run end | version=%s (%s) | phase=%s | axis=%s | error=%s ===",
                __version__,
                VERSION_CHANNEL,
                snap.phase,
                axis_path or "(未保存/内存轴)",
                snap.error or "-",
            )
        return again

    def _play_round(
        self,
        scheduler: AxisScheduler,
        primitives: ActionPrimitives,
        doc: AxisDocument,
        start_frame: int | None,
        nav: NavLoop | None,
    ) -> None:
        """进图、等开局、打轴；中途不行就直接返回，收尾交给 ``_run_round``。"""
        if nav is not None:
            with self._lock:
                current = self._doc or doc
            problem = nav.round_problem(current)  # 每把开打前用当前的轴再查一次
            if problem is not None:
                self._state_store.set_error(f"{problem}，自动重开不再开打")
                nav.request_stop(problem)
                return
        with HighResTimer(1):
            if nav is not None and start_frame is None:
                # 自动重开只能从蓝色演习编队开始，不靠战斗识别判断在不在战斗中
                if not self._start_from_squad(scheduler, doc, nav):
                    return
            elif start_frame is None and not self._state_store.clock().in_battle:
                if not self._enter_battle_manual(scheduler, primitives, doc):
                    return
            if scheduler.stop_event.is_set():
                return
            if nav is not None:
                nav.set_in_battle(True)

            ep = self._clock_pump.entry_pause
            if doc.settings.entry_pause.enabled and ep is not None and not ep.done:
                self._state_store.set_phase("等待开局抢暂停")
                ep_deadline = time.perf_counter() + 4.0
                while (
                    not ep.done
                    and time.perf_counter() < ep_deadline
                    and not scheduler.stop_event.is_set()
                ):
                    hybrid_sleep(0.02)
            if scheduler.stop_event.is_set():
                return

            if not self._wait_battle_start(scheduler):
                return

            if doc.settings.default_2x:
                primitives.ensure_speed(2)
            if doc.settings.start_pause and not scheduler.stop_event.is_set():
                ep_paused = bool(
                    ep is not None
                    and (
                        (ep.last_event is not None and ep.last_event.paused)
                        or (ep.pressed and not primitives.is_running())
                    )
                )
                if ep_paused:
                    primitives.mark_paused_trusted()
                elif (
                    self._clock_pump.last_speed_white
                    and self._state_store.clock().in_battle
                    and primitives.is_running()
                ):
                    primitives.tap_space()
                scheduler.pause_manual()
            scheduler.run(start_frame=start_frame, stay_alive_on_complete=True)

    def _next_round(
        self, nav: NavLoop, round_no: int
    ) -> tuple[AxisScheduler, ActionPrimitives, AxisDocument, RunRecorder, Any] | None:
        """回到编队后准备下一把：新看血线程 → ``_prepare_round``（用当前的轴），登记新执行器。"""
        if nav.stopped:
            logger.info("自动重开停下：%s（准备下一把前）", nav.stop_reason or "用户停止")
            return None
        pump = self._clock_pump
        with self._lock:
            doc, projector = self._doc, self._current_projector
        bus = pump.capture_bus
        if doc is None or bus is None:
            msg = f"自动重开准备第 {round_no} 把失败：{'没有轴' if doc is None else '没有抓屏'}"
            logger.error(msg)
            self._state_store.set_error(msg)
            nav.request_stop(msg)
            return None
        try:
            logger.info("自动重开：准备第 %d 把", round_no)
            nav.next_round(self._round_watcher(bus, nav.leak_limit))
            scheduler, primitives, recorder, unsub = self._prepare_round(
                doc,
                projector,
                pump.hwnd,
                bus,
                pump.clock_mode,  # 沿用第一把的时钟模式
                None,
                leave_battle_is_normal=True,
            )
        except Exception as exc:
            msg = f"自动重开准备第 {round_no} 把失败：{exc}"
            logger.exception(msg)
            self._state_store.set_error(msg)
            nav.request_stop(msg)
            return None
        with self._lock:
            self._recorder, self._recorder_unsub, self._scheduler = recorder, unsub, scheduler
        if nav.stopped:  # 准备期间按了停止：新调度器也要停
            scheduler.request_stop()
        return scheduler, primitives, doc, recorder, unsub

    def _start_from_squad(self, scheduler: AxisScheduler, doc: AxisDocument, nav: NavLoop) -> bool:
        """自动重开：蓝色演习编队点 1 下开始行动，看到开局帧才返回 True。"""
        pump = self._clock_pump
        bus = pump.capture_bus
        detector = NavDetector()
        hands = self._nav_hands(nav)

        def look() -> Any:
            pkt = bus.latest() if bus is not None else None
            return None if pkt is None or pkt.bgr is None else detector.detect(pkt.bgr)

        def arm() -> None:
            prev_frame = pump.arm_new_battle()
            logger.info("编队界面进新的一把：帧号归零（归零前 %d）", prev_frame)
            stale_count = len(self._state_store.deployed())
            self._state_store.set_deployed([])
            logger.info("清空上一把的部署列表（%d 个）", stale_count)

        def ep_state() -> str | None:
            ep = pump.entry_pause
            return None if ep is None else ep.state

        assert nav.target is not None

        def focus() -> str | None:
            if is_foreground(pump.hwnd):
                return None
            return (
                None
                if focus_window(pump.hwnd)
                else "切不到游戏窗口（游戏没法切到前台）"
            )

        # 网页点「开始运行」时前台是浏览器：切前台要在走画面之前做，不然一动鼠标就报不在前台
        problem = focus()
        if problem is not None:
            logger.error("自动重开起跑失败：%s，没有点任何东西", problem)
            self._state_store.set_error(f"自动重开起跑失败：{problem}，没有点任何东西")
            self._state_store.set_phase("起跑失败")
            nav.request_stop(f"起跑失败：{problem}")
            return False

        walked = self._walk_to_squad(
            nav,
            look=look,
            hands=hands,
            capture=lambda: "没有抓屏" if bus is None else capture_problem(bus),
            stopped=lambda: nav.stopped or scheduler.stop_event.is_set(),
        )
        if walked is not None and not walked.ok:
            if nav.stopped or scheduler.stop_event.is_set():
                return False
            msg = f"自动重开起跑失败：{walked.message}"
            logger.error(msg)
            self._state_store.set_error(msg)
            self._state_store.set_phase("起跑失败")
            nav.request_stop(f"起跑失败：{walked.message}")
            return False
        if walked is not None:
            logger.info("自动重开：%s", walked.message)
        self._state_store.set_phase("自动重开：编队点开始行动")
        result = start_from_squad(
            nav.target,
            hands,
            focus=focus,
            look=look,
            capture=lambda: "没有抓屏" if bus is None else capture_problem(bus),
            stopped=lambda: nav.stopped or scheduler.stop_event.is_set(),
            entry_pause_wanted=doc.settings.entry_pause.enabled,
            entry_pause_state=ep_state,
            in_battle=lambda: self._state_store.clock().in_battle,
            arm=arm,
            start_state=lambda: pump.battle_start_state,
            disarm=lambda: pump.set_entry_pause(None),
            on_event=lambda name, data: logger.info("自动重开进图：%s %s", name, data),
            sleep=hybrid_sleep,  # 和老进图一样，点完 5 毫秒查一次开局帧
        )
        if result.ok:
            logger.info("自动重开进图：%s", result.message)
            return True
        if not nav.stopped and not scheduler.stop_event.is_set():
            msg = f"自动重开进图失败：{result.message}"
            logger.error(msg)
            self._state_store.set_error(msg)
            self._state_store.set_phase("进图失败")
            self._event_bus.publish("enter_battle_failed", reason=result.code, message=msg)
        nav.request_stop(f"进图失败：{result.message}")
        return False

    def _walk_to_squad(
        self,
        nav: NavLoop,
        *,
        look: Callable[[], Any],
        hands: WinHands,
        capture: Callable[[], str | None],
        stopped: Callable[[], bool],
    ) -> NavResult | None:
        """起跑时不一定在编队页：地图、详情先走节点表走到编队。

        ``None`` = 什么都不用做（本来就在编队，或者还没有画面）；拿到结果 = 走完了或者走不了。
        起跑只接编队、地图、详情；失败页、结算页、战斗中一律不接（用户 2026-12-05 定）。
        """
        page = look()
        if page is None:
            return None  # 还没有画面：交给进图那一步自己等
        start = entry_for(page)
        if start is None:
            return NavResult(
                False,
                "bad_start",
                f"当前画面是「{page.kind}」，起跑只接蓝色演习编队、地图、详情，"
                "先走到这三个画面之一再点开始",
            )
        if not start:
            return None
        assert nav.target is not None
        logger.info("自动重开起跑：当前画面是「%s」，先走到编队", page.kind)
        self._state_store.set_phase("自动重开：先走到编队")
        self._nav_walking.set()  # 这段在连点画面：F5 / F6 先不生效
        try:
            return run_flow(
                ENTER,
                start[0],
                nav.target,
                hands,
                look=look,
                capture=capture,
                stopped=stopped,
                on_event=lambda name, data: logger.info("自动重开起跑：%s %s", name, data),
                sleep=nav.stop_event.wait,
            )
        finally:
            self._nav_walking.clear()

    def _nav_hands(self, nav: NavLoop) -> WinHands:
        return WinHands(
            self._clock_pump.hwnd,
            nav.stop_event,
            stop_text="自动重开已停",
            click=self._input.mouse_click,  # 过 F8 闸门
            move=self._input.set_cursor,
        )

    def _abandon_battle(self, nav: NavLoop) -> None:
        """扣血到了设定值：按 V → 认出放弃确认框 → 点 1 下「放弃行动」；不成就停。"""
        pump = self._clock_pump
        bus = pump.capture_bus
        detector = NavDetector()

        def look() -> Any:
            pkt = bus.latest() if bus is not None else None
            return None if pkt is None or pkt.bgr is None else detector.detect(pkt.bgr)

        def press_v() -> None:
            if not is_foreground(pump.hwnd):
                focus_window(pump.hwnd)
            self._input.key_down(VK_V)
            hybrid_sleep(0.05)
            self._input.key_up(VK_V)

        self._state_store.set_phase("自动重开：扣血到了设定值，放弃这一把")
        result = abandon_battle(
            self._nav_hands(nav),
            press_v=press_v,
            look=look,
            capture=lambda: "没有抓屏" if bus is None else capture_problem(bus),
            stopped=lambda: nav.stopped,
            on_event=lambda name, data: logger.info("自动重开放弃：%s %s", name, data),
            sleep=nav.stop_event.wait,
        )
        if result.ok:
            logger.info("自动重开：%s", result.message)
            return
        if not nav.stopped:
            msg = f"自动重开放弃这一把失败：{result.message}"
            logger.error(msg)
            self._state_store.set_error(msg)
            self._state_store.set_phase("放弃失败")
            self._save_nav_debug("abandon_" + result.code)
        nav.request_stop(f"放弃失败：{result.message}")

    def _back_to_squad(self, nav: NavLoop) -> bool:
        """判出失败后：回编队，到蓝色演习编队；到了返回 True（接着打下一把）。"""
        bus = self._clock_pump.capture_bus
        detector = NavDetector()
        def look() -> Any:
            pkt = bus.latest() if bus is not None else None
            return None if pkt is None or pkt.bgr is None else detector.detect(pkt.bgr)

        assert nav.target is not None
        self._state_store.set_phase("自动重开：回编队")
        logger.info("自动重开：任务失败，回到蓝色演习编队")
        self._nav_walking.set()  # 这段在连点画面：F5 / F6 先不生效
        try:
            result = back_to_squad(
                nav.target,
                self._nav_hands(nav),
                tracker=nav.tracker,
                look=look,
                capture=lambda: "没有抓屏" if bus is None else capture_problem(bus),
                stopped=lambda: nav.stopped,
                on_event=lambda name, data: logger.info("自动重开回编队：%s %s", name, data),
                sleep=nav.stop_event.wait,  # 按停止立刻醒
            )
        finally:
            self._nav_walking.clear()
        if result.ok and result.code == "on_squad":
            logger.info("自动重开：%s，准备下一把", result.message)
            self._state_store.set_phase("自动重开：已到编队，准备下一把")
            return True
        if not nav.stopped:
            msg = f"自动重开回编队失败：{result.message}"
            logger.error(msg)
            self._state_store.set_error(msg)
            self._state_store.set_phase("回编队失败")
        else:
            logger.info("自动重开回编队停下：%s", nav.stop_reason or "用户停止")
        nav.request_stop(f"回编队失败：{result.message}")
        return False

    def _wait_battle_start(self, scheduler: AxisScheduler, *, timeout_s: float = 4.0) -> bool:
        """从编队进新局：等到开局帧才允许执行轴；没等到就停下报错（帧号不可信）。"""
        pump = self._clock_pump
        if pump.battle_start_state == "waiting":
            self._state_store.set_phase("等待开局帧")
        deadline = time.perf_counter() + timeout_s
        while (
            pump.battle_start_state == "waiting"
            and time.perf_counter() < deadline
            and not scheduler.stop_event.is_set()
        ):
            hybrid_sleep(0.005)
        if scheduler.stop_event.is_set():
            return False
        if pump.battle_start_state in ("none", "started"):
            return True
        msg = "没看到开局帧（倍速键跳亮），帧号不可信，已停止，没有执行任何动作"
        logger.error(msg)
        self._state_store.set_error(msg)
        self._state_store.set_phase("没看到开局帧")
        self._event_bus.publish("run_aborted", reason="battle_start_missed", message=msg)
        return False

    def _save_nav_debug(self, tag: str) -> str | None:
        """自动重开出错时存一张当时的画面：``out/debug/nav_<时间>_<tag>.png``。"""
        pkt = self._clock_pump.latest_packet()
        if pkt is None or pkt.bgr is None or getattr(pkt.bgr, "size", 0) == 0:
            return None
        debug_dir = os.path.join(app_root(), "out", "debug")
        path = os.path.join(debug_dir, f"nav_{datetime.now():%Y%m%d_%H%M%S}_{tag}.png")
        try:
            os.makedirs(debug_dir, exist_ok=True)
            ok, encoded = cv2.imencode(".png", pkt.bgr)
            if ok:
                encoded.tofile(path)
                logger.info("存了出错时的画面：%s", path)
                return path
        except Exception as exc:
            logger.warning("存出错画面失败：%r", exc)
        return None

    def _save_no_hud_screenshot(self) -> str | None:
        pkt = self._clock_pump.latest_packet()
        if pkt is None or pkt.bgr is None or getattr(pkt.bgr, "size", 0) == 0:
            return None
        debug_dir = os.path.join(app_root(), "out", "debug")
        os.makedirs(debug_dir, exist_ok=True)
        path = os.path.join(debug_dir, "axis_no_hud.png")
        try:
            img = pkt.bgr.copy()
            ok, encoded = cv2.imencode(".png", img)
            if ok:
                encoded.tofile(path)
                return path
        except Exception as exc:
            logger.debug("Failed to save axis_no_hud.png: %r", exc)
        return None

    def _enter_battle_from_squad(
        self,
        scheduler: AxisScheduler,
        primitives: ActionPrimitives,
        *,
        max_clicks: int = 3,
        timeout_s: float = 15.0,
        click_wait_s: float = 2.0,
    ) -> bool:
        if self._state_store.clock().in_battle:
            return True

        pkt = self._clock_pump.latest_packet()
        if pkt is None or pkt.bgr is None:
            msg = "未获取到游戏画面，无法自动进图"
            logger.error(msg)
            self._state_store.set_error(msg)
            self._state_store.set_phase("进图失败")
            self._event_bus.publish("enter_battle_failed", reason="no_frame", message=msg)
            return False

        btn = self._stage_detector.find_start_button(
            pkt.bgr,
            ocr_service=self._ocr_service,
            use_ocr_fallback=True,
        )
        if btn is None:
            if self._state_store.clock().in_battle:
                return True
            msg = "当前不在战斗中，也未检测到「开始行动」按钮（请先进入编队界面或战斗内）"
            logger.error(msg)
            self._state_store.set_error(msg)
            self._state_store.set_phase("进图失败")
            self._event_bus.publish(
                "enter_battle_failed",
                reason="not_squad_or_battle",
                message=msg,
            )
            return False

        prev_frame = self._clock_pump.arm_new_battle()
        logger.info("编队界面进新的一把：帧号归零（归零前 %d）", prev_frame)
        # 不清的话，调度器会把上一把的干员当成已经在场上
        stale_count = len(self._state_store.deployed())
        self._state_store.set_deployed([])
        logger.info("清空上一把的部署列表（%d 个）", stale_count)

        hwnd = self._clock_pump.hwnd
        overall_deadline = time.perf_counter() + max(0.05, float(timeout_s))
        clicks = 0
        left_squad = False

        self._state_store.set_phase("自动进图：点击开始行动")
        while time.perf_counter() < overall_deadline and not scheduler.stop_event.is_set():
            if self._state_store.clock().in_battle:
                return True

            if not left_squad and clicks < max(1, int(max_clicks)):
                if hwnd > 0 and not is_foreground(hwnd):
                    if not focus_window(hwnd):
                        msg = "无法将游戏窗口切至前台，已取消自动进图（避免误点其他窗口）"
                        logger.error(msg)
                        self._state_store.set_error(msg)
                        self._state_store.set_phase("进图失败")
                        self._event_bus.publish(
                            "enter_battle_failed",
                            reason="focus_failed",
                            message=msg,
                        )
                        return False

                clicks += 1
                logger.info(
                    "自动进图点击「开始行动」第 %d/%d 次 ratio=(%.3f, %.3f)",
                    clicks,
                    max_clicks,
                    btn[0],
                    btn[1],
                )
                primitives.click_start_operation(btn)
                self._state_store.set_phase(f"等待进图（第 {clicks}/{max_clicks} 次点击）")

                step_deadline = min(overall_deadline, time.perf_counter() + max(0.0, float(click_wait_s)))
                while time.perf_counter() < step_deadline and not scheduler.stop_event.is_set():
                    if self._state_store.clock().in_battle:
                        return True
                    hybrid_sleep(0.05)

                if self._state_store.clock().in_battle or scheduler.stop_event.is_set():
                    return bool(self._state_store.clock().in_battle)

                cur_pkt = self._clock_pump.latest_packet()
                if cur_pkt is None or cur_pkt.bgr is None:
                    left_squad = True
                else:
                    next_btn = self._stage_detector.find_start_button(
                        cur_pkt.bgr,
                        ocr_service=self._ocr_service,
                        use_ocr_fallback=True,
                    )
                    if next_btn is None:
                        left_squad = True
                        self._state_store.set_phase("等待进图（已离开编队界面）")
                    else:
                        btn = next_btn
            else:
                hybrid_sleep(0.05)

        if self._state_store.clock().in_battle:
            return True
        if scheduler.stop_event.is_set():
            return False

        saved = self._save_no_hud_screenshot()
        msg = (
            f"等待进入战斗超时（{timeout_s:.0f}s 未检测到战斗 HUD）"
            + (f"，已保存截图：{saved}" if saved else "")
        )
        logger.error(msg)
        self._state_store.set_error(msg)
        self._state_store.set_phase("进图失败")
        self._event_bus.publish(
            "enter_battle_failed",
            reason="timeout",
            screenshot=saved,
            message=msg,
        )
        return False

    def _enter_battle_manual(
        self,
        scheduler: AxisScheduler,
        primitives: ActionPrimitives,
        doc: AxisDocument,
    ) -> bool:
        """手动「开始运行」的一键进关：地图/详情页先导航到演习编队，再点开始行动进图。

        只有地图、详情页才走导航（NavDetector 认画面 + 1920x1080 坐标）；编队界面、
        战斗中、认不出画面、关卡代号解析不出来，都退回老的 ``_enter_battle_from_squad``
        （OCR 开始行动按钮，不挑分辨率），保持原有行为。
        """
        pump = self._clock_pump
        bus = pump.capture_bus
        hwnd = pump.hwnd

        pkt = bus.latest() if bus is not None else None
        if pkt is None or pkt.bgr is None:
            return self._enter_battle_from_squad(scheduler, primitives)

        detector = NavDetector()
        try:
            page = detector.detect(pkt.bgr)
        except Exception:
            page = None
        if page is None or page.kind not in ("map", "detail"):
            return self._enter_battle_from_squad(scheduler, primitives)

        try:
            target = resolve_target(load_levels(self._levels_path), doc.meta.stage_code)
        except TargetError as exc:
            logger.info("一键进关：%s，退回编队界面直接进", exc)
            return self._enter_battle_from_squad(scheduler, primitives)

        hands = WinHands(
            hwnd,
            scheduler.stop_event,
            stop_text="已停止",
            click=self._input.mouse_click,  # 过 F8 闸门
            move=self._input.set_cursor,
        )

        def look() -> Any:
            p = bus.latest() if bus is not None else None
            return None if p is None or p.bgr is None else detector.detect(p.bgr)

        def capture() -> str | None:
            return "没有抓屏" if bus is None else capture_problem(bus)

        def focus() -> str | None:
            if is_foreground(hwnd):
                return None
            return None if focus_window(hwnd) else "切不到游戏窗口"

        def arm() -> None:
            prev = pump.arm_new_battle()
            logger.info("编队界面进新的一把：帧号归零（归零前 %d）", prev)
            self._state_store.set_deployed([])

        def ep_state() -> str | None:
            ep = pump.entry_pause
            return None if ep is None else ep.state

        def stopped() -> bool:
            return scheduler.stop_event.is_set()

        problem = focus()  # 网页点「开始运行」时前台是浏览器，先切到游戏
        if problem is not None:
            msg = f"一键进关失败：{problem}，没有点任何东西"
            logger.error(msg)
            self._state_store.set_error(msg)
            self._state_store.set_phase("进图失败")
            self._event_bus.publish("enter_battle_failed", reason="focus_failed", message=msg)
            return False

        self._state_store.set_phase("一键进关：先走到编队")
        walked = run_flow(
            ENTER,
            entry_for(page)[0],
            target,
            hands,
            look=look,
            capture=capture,
            stopped=stopped,
            on_event=lambda name, data: logger.info("一键进关：%s %s", name, data),
            sleep=hybrid_sleep,
        )
        if not walked.ok:
            if scheduler.stop_event.is_set():
                return False
            msg = f"一键进关失败：{walked.message}"
            logger.error(msg)
            self._state_store.set_error(msg)
            self._state_store.set_phase("进图失败")
            self._event_bus.publish("enter_battle_failed", reason=walked.code, message=msg)
            return False

        self._state_store.set_phase("一键进关：编队点开始行动")
        result = start_from_squad(
            target,
            hands,
            focus=focus,
            look=look,
            capture=capture,
            stopped=stopped,
            entry_pause_wanted=doc.settings.entry_pause.enabled,
            entry_pause_state=ep_state,
            in_battle=lambda: self._state_store.clock().in_battle,
            arm=arm,
            start_state=lambda: pump.battle_start_state,
            disarm=lambda: pump.set_entry_pause(None),
            on_event=lambda name, data: logger.info("一键进关：%s %s", name, data),
            sleep=hybrid_sleep,
        )
        if result.ok:
            logger.info("一键进关：%s", result.message)
            return True
        if scheduler.stop_event.is_set():
            return False
        msg = f"一键进关失败：{result.message}"
        logger.error(msg)
        self._state_store.set_error(msg)
        self._state_store.set_phase("进图失败")
        self._event_bus.publish("enter_battle_failed", reason=result.code, message=msg)
        return False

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
        if running and scheduler is not None:
            scheduler.hot_update_axis(doc)
        self._event_bus.publish(
            "frame_marked",
            frame=frame,
            action=action.model_dump(mode="json", by_alias=True),
        )
        return action, frame

    # ---- Automatic Axis Recording ----
    def _on_recorded_action(self, action: AxisAction) -> None:
        with self._lock:
            if self._doc is None:
                self._doc = AxisDocument(meta=AxisMeta(name="录轴记录"))
            actions = self._doc.actions
            idx = next((i for i, a in enumerate(actions) if a.frame > action.frame), len(actions))
            actions.insert(idx, action)
            self._doc.ensure_unique_ids()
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
        with self._lock:
            self._last_recorded_count = count
        if was_recording:
            self._event_bus.publish("record_stop", recording=False, recorded_count=count)
        return {"recording": False, "recorded_count": count}

    # ---- Preview, Custom Card Bindings, Resources & Diagnostics ----
    def get_preview_jpeg(self) -> bytes | None:
        return self._clock_pump.get_preview_jpeg()

    def bind_card_crop(self, unit: str, x: int, y: int, w: int, h: int) -> list[str]:
        crop = self._clock_pump.crop_latest_frame(x, y, w, h)
        self._card_detector.bind_custom_template(unit, crop)
        bindings = self._card_detector.list_custom_bindings()
        self._event_bus.publish("card_bound", unit=unit, bindings=bindings)
        return bindings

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

    def run_selftest(self) -> dict[str, Any]:
        """Run non-destructive environment & asset checks for `--selftest` / UI diagnostics."""
        return run_runtime_selftest(
            resource_manager=self._resource_manager, ocr_service=self._ocr_service
        )
