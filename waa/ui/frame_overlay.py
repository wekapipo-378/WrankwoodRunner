"""帧数浮窗：置顶小窗显示当前帧 / 相位 / 速度 / 最近一条运行日志。

为什么单独一个模块：它是纯显示，不该和调度、时钟耦合。主线程只更新一份文本，
浮窗线程按 20 次/秒读这份文本重画。

设置存在 ``out/frame_overlay.json``：显示开关、字号、透明度、四项信息开关、位置。
窗口是「鼠标穿透」的：点它等于点游戏，不会抢焦点。
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import threading
import tkinter as tk
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000


@dataclass
class FrameOverlayConfig:
    enabled: bool = False
    font_px: int = 22
    alpha: float = 0.85
    show_frame: bool = True
    show_phase: bool = True
    show_speed: bool = True
    show_log: bool = True
    x: int = 40
    y: int = 120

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
            x=int(self.x if self.x is not None else 40),
            y=int(self.y if self.y is not None else 120),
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
        speed = state.get("speed_m") or 1.0
        bullet = " · 子弹时间" if state.get("bullet") else ""
        lines.append(f"{speed:g}x{bullet}")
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
        on_move: Any = None,
    ) -> None:
        self.cfg = cfg.clamped()
        self._on_move = on_move  # 拖动松手时把新位置写回设置
        self._state: dict[str, Any] = {}
        self._state_lock = threading.Lock()
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._on_close = on_close
        self._ready = threading.Event()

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
            root = tk.Tk()
        except Exception:
            logger.exception("帧数浮窗起不来（没有显示环境？）")
            self._ready.set()
            return
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg="#10151a")
        label = tk.Label(root, justify="left", anchor="w", bg="#10151a", fg="#e8f2f0")
        label.pack(padx=10, pady=6)
        label.configure(cursor="fleur")
        self._apply_window(root, label)
        self._make_click_through(root)
        for w in (root, label):
            w.bind("<ButtonPress-1>", lambda e: self._drag_start(root, e))
            w.bind("<B1-Motion>", lambda e: self._drag_move(root, e))
            w.bind("<ButtonRelease-1>", lambda e: self._drag_end(root, e))
        self._drag_off: tuple[int, int] | None = None
        root.geometry(f"+{self.cfg.x}+{self.cfg.y}")
        root.after(30, lambda: self._tick(root, label))
        self._ready.set()
        try:
            root.mainloop()
        except Exception:
            logger.exception("帧数浮窗异常退出")
        finally:
            root.destroy()

    def _apply_window(self, root: tk.Tk, label: tk.Label) -> None:
        cfg = self.cfg
        try:
            root.attributes("-alpha", cfg.alpha)
        except Exception:
            pass
        label.configure(font=("Consolas", cfg.font_px, "bold"))

    def _drag_start(self, root: tk.Tk, event: tk.Event) -> None:
        self._drag_off = (int(event.x_root) - root.winfo_x(), int(event.y_root) - root.winfo_y())

    def _drag_move(self, root: tk.Tk, event: tk.Event) -> None:
        if self._drag_off is None:
            return
        ox, oy = self._drag_off
        root.geometry(f"+{int(event.x_root) - ox}+{int(event.y_root) - oy}")

    def _drag_end(self, root: tk.Tk, event: tk.Event) -> None:
        self._drag_off = None
        x, y = root.winfo_x(), root.winfo_y()
        self.cfg.x, self.cfg.y = x, y
        if self._on_move is not None:
            try:
                self._on_move(x, y)
            except Exception:
                logger.debug("拖动位置写回失败", exc_info=True)

    def _make_click_through(self, root: tk.Tk) -> None:
        try:
            root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
            style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED)
        except Exception:
            logger.debug("设置鼠标穿透失败（不影响显示）", exc_info=True)

    def _tick(self, root: tk.Tk, label: tk.Label) -> None:
        try:
            while True:
                kind, payload = self._queue.get_nowait()
                if kind == "close":
                    root.quit()
                    return
                if kind == "config":
                    self._apply_window(root, label)
        except queue.Empty:
            pass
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
