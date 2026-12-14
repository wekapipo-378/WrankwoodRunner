"""帧数浮窗：置顶小窗显示当前帧 / 相位 / 速度 / 最近一条运行日志。

为什么单独一个模块：它是纯显示，不该和调度、时钟耦合。主线程只更新一份文本，
浮窗线程按 20 次/秒读这份文本重画。

设置存在 ``out/frame_overlay.json``：显示开关、字号、透明度、四项信息开关、位置。
窗口一直是「点击穿透」的：点到它盖住的地方会落到游戏上，所以不能拖，位置在网页里四个角选一个。

窗口只在启动时建一次，之后开关只是显示 / 隐藏：Tk 建窗口时会强行抢前台，跑轴中途再建
就会把键盘从游戏抢走（拒绝激活也不行，前台会变成「谁都不是」，按键照样丢）。
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import threading
import tkinter as tk
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
LWA_ALPHA = 0x00000002

CORNERS = ("top_left", "top_right", "bottom_left", "bottom_right")
MARGIN_PX = 8  # 离窗口边留的空

Area = tuple[int, int, int, int]  # 左、上、宽、高（屏幕像素）


def corner_geometry(corner: str, area: Area, screen: tuple[int, int]) -> str:
    """算出贴在 ``area`` 某个角的 tk 位置串。

    靠右 / 靠下时用 tk 的「-距离」写法（从屏幕右 / 下边往回量），文字变长时浮窗自己往里长。
    """
    left, top, width, height = area
    vertical, horizontal = corner.split("_")
    if horizontal == "left":
        x = f"+{left + MARGIN_PX}"
    else:
        x = f"-{screen[0] - (left + width) + MARGIN_PX}"
    if vertical == "top":
        y = f"+{top + MARGIN_PX}"
    else:
        y = f"-{screen[1] - (top + height) + MARGIN_PX}"
    return x + y


@dataclass
class FrameOverlayConfig:
    enabled: bool = False
    font_px: int = 22
    alpha: float = 0.85
    show_frame: bool = True
    show_phase: bool = True
    show_speed: bool = True
    show_log: bool = True
    corner: str = "top_left"  # 贴在游戏窗口哪个角，见 CORNERS

    def clamped(self) -> FrameOverlayConfig:
        """把网页传上来的值收进合理范围，坏值一律回默认。"""
        return FrameOverlayConfig(
            enabled=bool(self.enabled),
            font_px=max(10, min(64, int(self.font_px or 22))),
            alpha=max(0.15, min(1.0, float(self.alpha if self.alpha is not None else 0.85))),
            show_frame=bool(self.show_frame),
            show_phase=bool(self.show_phase),
            show_speed=bool(self.show_speed),
            show_log=bool(self.show_log),
            corner=self.corner if self.corner in CORNERS else "top_left",
        )


def read_config(path: Path | str) -> FrameOverlayConfig:
    p = Path(path)
    if not p.is_file():
        return FrameOverlayConfig()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("浮窗设置读不懂，用默认值：%s", p)
        return FrameOverlayConfig()
    if not isinstance(data, dict):
        return FrameOverlayConfig()
    try:
        cfg = FrameOverlayConfig(**{k: v for k, v in data.items() if k in FrameOverlayConfig.__annotations__})
    except TypeError:
        return FrameOverlayConfig()
    return cfg.clamped()


def write_config(path: Path | str, cfg: FrameOverlayConfig) -> FrameOverlayConfig:
    cfg = cfg.clamped()
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


def format_lines(cfg: FrameOverlayConfig, state: dict[str, Any]) -> list[str]:
    """按开关拼出要显示的几行；抽成纯函数好测。"""
    lines: list[str] = []
    if cfg.show_frame:
        frame = state.get("frame")
        tc = state.get("timecode") or ""
        lines.append(f"{frame if frame is not None else '--'} 帧  {tc}" if tc else f"{frame if frame is not None else '--'} 帧")
    if cfg.show_phase:
        phase = state.get("phase") or "未开始"
        lines.append(str(phase))
    if cfg.show_speed:
        if state.get("bullet"):
            lines.append("子弹时间")
        else:
            lines.append(f"{state.get('speed_m') or 1.0:g}x")
    if cfg.show_log:
        text = str(state.get("log") or "").strip()
        if text:
            lines.append(text[:42])
    return lines


class FrameOverlay:
    """独立线程里的置顶小窗；主线程只调 ``update`` / ``apply_config`` / ``close``。"""

    def __init__(
        self,
        cfg: FrameOverlayConfig,
        *,
        on_close: Any = None,
        area: Callable[[], Area | None] | None = None,
    ) -> None:
        self.cfg = cfg.clamped()
        self._area = area  # 问游戏窗口现在在哪；没有游戏时返回 None，浮窗贴屏幕的角
        self._geometry = ""
        self._state: dict[str, Any] = {}
        self._state_lock = threading.Lock()
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._on_close = on_close
        self._ready = threading.Event()
        self._shown = False

    # ---- 对外 ----
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="waa-frame-overlay", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def update(self, state: dict[str, Any]) -> None:
        with self._state_lock:
            self._state = dict(state)

    def apply_config(self, cfg: FrameOverlayConfig) -> None:
        self.cfg = cfg.clamped()
        self._queue.put(("config", self.cfg))

    def close(self) -> None:
        self._queue.put(("close", None))

    # ---- 线程内 ----
    def _run(self) -> None:
        try:
            root, label = self._build_window()
        except Exception:
            logger.exception("帧数浮窗起不来（没有显示环境？）")
            self._ready.set()
            return
        root.after(30, lambda: self._tick(root, label))
        self._ready.set()
        try:
            root.mainloop()
        except Exception:
            logger.exception("帧数浮窗异常退出")
        finally:
            root.destroy()

    def _build_window(self) -> tuple[tk.Tk, tk.Label]:
        user32 = ctypes.WinDLL("user32")  # 单独一份，改参数类型不影响别处
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        front = user32.GetForegroundWindow()
        root = tk.Tk()
        root.withdraw()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg="#10151a")
        label = tk.Label(root, justify="left", anchor="w", bg="#10151a", fg="#e8f2f0")
        label.pack(padx=10, pady=6)
        self._apply_window(root, label)
        self._sync_click_through(root)
        self._sync_place(root)
        root.update()
        if front and user32.GetForegroundWindow() != front:
            user32.SetForegroundWindow(front)  # 建窗口时被 Tk 抢走的，还回去
        self._sync_shown(root)
        return root, label

    def _sync_shown(self, root: tk.Tk) -> None:
        """按 ``cfg.enabled`` 显示 / 隐藏。"""
        if self.cfg.enabled == self._shown:
            return
        self._shown = self.cfg.enabled
        if self._shown:
            root.deiconify()
        else:
            root.withdraw()

    def _sync_place(self, root: tk.Tk) -> None:
        """贴到选的那个角；游戏窗口挪了、换了角就跟过去。"""
        screen = (root.winfo_screenwidth(), root.winfo_screenheight())
        area = self._area() if self._area is not None else None
        geometry = corner_geometry(self.cfg.corner, area or (0, 0, *screen), screen)
        if geometry != self._geometry:
            self._geometry = geometry
            root.geometry(geometry)

    def _apply_window(self, root: tk.Tk, label: tk.Label) -> None:
        cfg = self.cfg
        try:
            root.attributes("-alpha", cfg.alpha)
        except Exception:
            pass
        label.configure(font=("Consolas", cfg.font_px, "bold"))

    def _sync_click_through(self, root: tk.Tk) -> None:
        """保持点击穿透。每次刷新都核对：改透明度时 tk 会重写窗口样式。"""
        try:
            root.update_idletasks()
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(root.winfo_id())
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            want = style | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT
            if want != style:
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, want)
                # 刚加上分层样式的窗口不给透明度就不显示
                user32.SetLayeredWindowAttributes(hwnd, 0, round(self.cfg.alpha * 255), LWA_ALPHA)
        except Exception:
            logger.debug("设置点击穿透失败（不影响显示）", exc_info=True)

    def _tick(self, root: tk.Tk, label: tk.Label) -> None:
        try:
            while True:
                kind, payload = self._queue.get_nowait()
                if kind == "close":
                    root.quit()
                    return
                if kind == "config":
                    self._apply_window(root, label)
                    self._sync_shown(root)
        except queue.Empty:
            pass
        self._sync_click_through(root)
        self._sync_place(root)
        with self._state_lock:
            state = dict(self._state)
        text = "\n".join(format_lines(self.cfg, state))
        if label.cget("text") != text:
            label.configure(text=text)
        root.after(50, lambda: self._tick(root, label))


def default_path() -> Path:
    root = os.environ.get("WAA_ROOT")
    base = Path(root) if root else Path(__file__).resolve().parents[2]
    return base / "out" / "frame_overlay.json"
