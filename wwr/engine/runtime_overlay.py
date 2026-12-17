"""帧数浮窗和热键：F5 记帧、F7 开关浮窗、F8 急停退出，浮窗显示最后一条日志。

从 runtime.py 原样搬出来（只挪位置）；状态（``_overlay``、``_gate``、``_lock`` 等）仍在 ``WwrRuntime.__init__`` 里建，
启动和关闭（``start_background`` / ``shutdown``）也还在 runtime.py。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict
from typing import Any

from wwr.platform import GlobalHotkeyManager, client_rect
from wwr.ui.frame_overlay import FrameOverlay, FrameOverlayConfig
from wwr.ui.frame_overlay import write_config as write_overlay_config

# 和 runtime.py 同名，日志里显示的来源不变
logger = logging.getLogger("wwr.engine.runtime")


class OverlayHotkeysMixin:
    """WwrRuntime 的浮窗和热键部分。"""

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
