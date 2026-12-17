"""进战斗：手动「开始运行」的一键进关、从编队点开始行动、等开局帧、存出错画面。

从 runtime.py 原样搬出来（只挪位置）；状态（``_clock_pump``、``_state_store``、``_input`` 等）仍在 ``WwrRuntime.__init__`` 里建。
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from typing import Any

import cv2

from wwr.domain.axis import AxisDocument
from wwr.nav.nav_config import load_levels
from wwr.nav.nav_flow import ENTER, entry_for, run_flow
from wwr.nav.nav_hands import WinHands
from wwr.nav.nav_loop import capture_problem, start_from_squad
from wwr.nav.nav_policy import TargetError, resolve_target
from wwr.paths import app_root
from wwr.perception.nav_detector import NavDetector, stage_ocr
from wwr.platform import focus_window, is_foreground
from wwr.platform.timing import hybrid_sleep

from .primitives import ActionPrimitives
from .scheduler import AxisScheduler

# 和 runtime.py 同名，日志里显示的来源不变
logger = logging.getLogger("wwr.engine.runtime")


class BattleEntryMixin:
    """WwrRuntime 的进战斗部分。"""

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
            use_ocr_fallback=False,  # 0.2.0 只用按钮模板，不读字（用户 2026-12-16 定）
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
                        use_ocr_fallback=False,  # 0.2.0 只用按钮模板，不读字（用户 2026-12-16 定）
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
        sto = stage_ocr(self._ocr_service)  # 认关卡读字：只在地图、详情页调用
        try:
            page = detector.detect(pkt.bgr, stage_ocr=sto)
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
            return None if p is None or p.bgr is None else detector.detect(p.bgr, stage_ocr=sto)

        def walk_look() -> Any:  # 找关卡：认不出的画面也读字（约 0.4 秒），进图那段不能用
            p = bus.latest() if bus is not None else None
            if p is None or p.bgr is None:
                return None
            return detector.detect(p.bgr, stage_ocr=sto, find_stage=True)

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
            look=walk_look,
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
