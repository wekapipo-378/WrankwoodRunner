"""自动重开的每一把：读写自动重开设置、看血、准备一把、打一把、收尾、回编队、放弃行动。

从 runtime.py 原样搬出来（只挪位置）；状态（``_nav_loop``、``_scheduler``、``_lock`` 等）仍在 ``WwrRuntime.__init__`` 里建，
``start_run`` / ``stop_run`` 也还在 runtime.py。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from wwr import VERSION_CHANNEL, __version__
from wwr.domain.axis import AxisDocument
from wwr.io import RunRecorder
from wwr.logging_setup import start_session_log, stop_session_log
from wwr.nav.nav_config import (
    NavConfig,
    NavConfigError,
    check_auto_restart,
    parse_nav_config,
    read_nav_config,
    write_nav_config,
)
from wwr.nav.nav_flow import ENTER, entry_for, run_flow
from wwr.nav.nav_hands import WinHands
from wwr.nav.nav_loop import (
    NavLoop,
    RoundWatcher,
    abandon_battle,
    back_to_squad,
    capture_problem,
    start_from_squad,
)
from wwr.nav.nav_policy import Target
from wwr.nav.stage_nav import NavResult
from wwr.perception import MapProjector
from wwr.perception.nav_detector import NavDetector, stage_ocr
from wwr.platform import CaptureBus, client_rect, focus_window, is_foreground
from wwr.platform.foreground_guard import ForegroundGuard, read_policy, write_policy
from wwr.platform.input_gate import set_input_hook, set_state_hook
from wwr.platform.timing import HighResTimer, hybrid_sleep

from .primitives import ActionPrimitives
from .scheduler import AxisScheduler
from .verifier import ActionVerifier

# 和 runtime.py 同名，日志里显示的来源不变
logger = logging.getLogger("wwr.engine.runtime")

# 移动类输入不改变游戏时间，记录里只要「按下」，不要这些噪音
_MOVE_ONLY_INPUTS = frozenset({"touch_move", "mouse_move", "set_cursor", "move_to"})

VK_V = 0x56  # 游戏里「放弃行动」的快捷键


class NavRoundsMixin:
    """WwrRuntime 的自动重开部分。"""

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

    def get_foreground_policy(self) -> dict[str, Any]:
        """网页读「游戏不在前台时」怎么办：pause（停手等人，默认）或 focus（切回前台）。"""
        return {"policy": read_policy(self._foreground_path)}

    def set_foreground_policy(self, policy: str) -> dict[str, Any]:
        """网页保存；值不对抛 ``ValueError``。下次按开始才生效。"""
        write_policy(self._foreground_path, policy)
        logger.info(
            "网页改了游戏不在前台时的处理：%s（下次开始生效）",
            "切回前台" if policy == "focus" else "暂停，等你处理",
        )
        return self.get_foreground_policy()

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
        # 战斗里每次点屏幕、按键前先看游戏在不在最前面；不在怎么办按网页的选项
        guard = ForegroundGuard(
            hwnd,
            read_policy(self._foreground_path),
            is_foreground=is_foreground,
            focus_window=focus_window,
        )
        primitives = ActionPrimitives(
            touch=guard.touch(self._ensure_touch()),
            pause_method=self._pause_method,
            step_method=self._step_method,
            input_win32=guard.input(self._input),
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
            # 0.2.0 跑轴不读字（用户 2026-12-16 定：读字只留给认关卡）：撤退不再核对面板名字
            ocr_service=None,
            projector=projector,
            recorder=recorder,
            hwnd=hwnd,
            is_foreground_fn=is_foreground,
            focus_window_fn=focus_window,
            advance_blind_fn=self._clock_pump.advance_blind,
            frame_offset_fn=lambda: self._clock_pump.frame_offset,
            leave_battle_is_normal=leave_battle_is_normal,
            end_pause_ends_run=leave_battle_is_normal,
            foreground_policy=guard.policy,
        )
        self._clock_pump.set_entry_pause(
            doc.settings.entry_pause, on_pause=primitives.tap_entry_pause
        )
        self._clock_pump.set_clock_tick_callback(
            lambda clk: None if recorder.closed else recorder.record_clock_row(clk)
        )
        self._clock_pump.set_strip_callback(
            lambda tick, clk: None if recorder.closed else recorder.record_cap_strip(tick, clk)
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
                self._clock_pump.set_strip_callback(None)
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
        sto = stage_ocr(self._ocr_service)  # 认关卡读字：只在地图、详情页调用
        hands = self._nav_hands(nav)

        def look() -> Any:
            pkt = bus.latest() if bus is not None else None
            return None if pkt is None or pkt.bgr is None else detector.detect(pkt.bgr, stage_ocr=sto)

        def walk_look() -> Any:  # 找关卡：认不出的画面也读字（约 0.4 秒），进图那段不能用
            pkt = bus.latest() if bus is not None else None
            if pkt is None or pkt.bgr is None:
                return None
            return detector.detect(pkt.bgr, stage_ocr=sto, find_stage=True)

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
            look=walk_look,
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
        """起跑时不一定在编队页：先走节点表走到编队。

        ``None`` = 什么都不用做（本来就在编队，或者还没有画面）；拿到结果 = 走完了或者走不了。
        失败页、结算页、战斗中不接（用户 2026-12-05 定）；认不出的画面从找关卡起步（2026-12-16 定）。
        """
        page = look()
        if page is None:
            return None  # 还没有画面：交给进图那一步自己等
        start = entry_for(page)
        if start is None:
            return NavResult(
                False,
                "bad_start",
                f"当前画面是「{page.kind}」，起跑不接结算页、失败页、战斗中，"
                "先走到地图、详情或编队再点开始",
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
        sto = stage_ocr(self._ocr_service)  # 认关卡读字：只在地图、详情页调用

        def look() -> Any:
            pkt = bus.latest() if bus is not None else None
            if pkt is None or pkt.bgr is None:
                return None
            return detector.detect(pkt.bgr, stage_ocr=sto, find_stage=True)

        assert nav.target is not None
        self._state_store.set_phase("自动重开：回编队")
        logger.info("自动重开：任务失败，回到蓝色演习编队")
        self._nav_walking.set()  # 这段在连点画面：F5 / F6 先不生效
        try:
            result = back_to_squad(
                nav.target,
                self._nav_hands(nav),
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
