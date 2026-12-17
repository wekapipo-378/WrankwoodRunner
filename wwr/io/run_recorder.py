"""Append-only, thread-safe run recorder for post-run review (JSONL + UTF-8-BOM CSV)."""

from __future__ import annotations

import csv
import json
import os
import threading
from datetime import datetime
from typing import Any, TextIO

from wwr.domain.events import RuntimeEvent
from wwr.domain.state import ClockSnapshot, RoiTick
from wwr.paths import app_root

INPUT_FIELDS: tuple[str, ...] = (
    "sample_ts",  # perf_counter，和 clock.csv 的 sample_ts 同一个时钟
    "wall",  # 给人看的时间
    "call",  # 发的是什么：touch_down / key_down / mouse_click ...
    "detail",  # 参数摘要：坐标或键码
    "intent",  # 语义：暂停 / 继续 / 倍速 / 选中干员 / 点空白（没标的留空）
    "frame",  # 发出去那一刻记下的帧号
    "speed_m",
    "bullet",
    "running",
    "phase",
)

CLOCK_FIELDS: tuple[str, ...] = (
    "sample_ts",
    "pkt_seq",
    "frame",
    "uncertainty",
    "in_battle",
    "armed",
    "running",
    "speed_m",
    "bullet",
    "neg_cost",
    "phase",
    "cycle_len",
    "rate_percent",
    "bar_width",
    "cap_diff",
    "source",
    "warn",
)

PAUSE_FIELDS: tuple[str, ...] = (
    "time",
    "action_id",
    "index",
    "kind",
    "target",
    "trigger",
    "landing",
    "latency",
    "lead",
    "lead_s",
    "speed_m",
)


# 存费用条原图：前 10 圈（第 301 帧以前，留点余量）回费帧前后 2 帧
CAP_STRIP_MAX_FRAME = 305
CAP_STRIP_PHASES = frozenset({28, 29, 0, 1, 2})
CAP_STRIP_LIMIT = 3000


def _flag(v: bool | None) -> str:
    return "na" if v is None else ("1" if v else "0")


def _default_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


class RunRecorder:
    """Thread-safe append-only recorder for a single axis execution session.

    Files written inside `run_dir` (default: `app_root()/out/runs/<stamp>/`):
      - `events.jsonl`   (UTF-8 JSON lines of `RuntimeEvent`)
      - `clock.csv`      (UTF-8 with BOM for Windows Excel)
      - `pause_log.csv`  (UTF-8 with BOM for Windows Excel)
    """

    def __init__(
        self,
        run_dir: str | None = None,
        *,
        stamp: str | None = None,
        auto_flush: bool = True,
    ) -> None:
        if run_dir is not None:
            self.run_dir = os.path.abspath(run_dir)
        else:
            folder = stamp or _default_stamp()
            self.run_dir = os.path.abspath(os.path.join(app_root(), "out", "runs", folder))

        self.events_path = os.path.join(self.run_dir, "events.jsonl")
        self.clock_path = os.path.join(self.run_dir, "clock.csv")
        self.pause_log_path = os.path.join(self.run_dir, "pause_log.csv")
        self.input_path = os.path.join(self.run_dir, "input.csv")
        self.cap_strips_dir = os.path.join(self.run_dir, "cap_strips")

        self._auto_flush = auto_flush
        self._lock = threading.Lock()
        self._closed = False

        self._events_fh: TextIO | None = None
        self._clock_fh: TextIO | None = None
        self._clock_writer: csv.DictWriter[str] | None = None
        self._pause_fh: TextIO | None = None
        self._pause_writer: csv.DictWriter[str] | None = None
        self._input_fh: TextIO | None = None
        self._input_writer: csv.DictWriter[str] | None = None

        self._last_cap_strip: Any = None
        self._cap_strip_count = 0

        os.makedirs(self.run_dir, exist_ok=True)

    @property
    def closed(self) -> bool:
        return self._closed

    def _ensure_events(self) -> TextIO:
        if self._events_fh is None:
            self._events_fh = open(self.events_path, "a", encoding="utf-8", newline="\n")
        return self._events_fh

    def _ensure_csv(
        self,
        path: str,
        fields: tuple[str, ...],
        fh_attr: str,
        writer_attr: str,
    ) -> tuple[TextIO, csv.DictWriter[str]]:
        fh = getattr(self, fh_attr)
        writer = getattr(self, writer_attr)
        if fh is None or writer is None:
            need_header = not os.path.exists(path) or os.path.getsize(path) == 0
            encoding = "utf-8-sig" if need_header else "utf-8"
            fh = open(path, "a", encoding=encoding, newline="")
            writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
            if need_header:
                writer.writeheader()
            setattr(self, fh_attr, fh)
            setattr(self, writer_attr, writer)
        return fh, writer

    def record_event(self, evt: RuntimeEvent) -> None:
        """Append a single `RuntimeEvent` as a JSON line to `events.jsonl`."""
        line = json.dumps(evt.to_dict(), ensure_ascii=False) + "\n"
        with self._lock:
            if self._closed:
                return
            fh = self._ensure_events()
            fh.write(line)
            if self._auto_flush:
                fh.flush()

    def record_clock_row(
        self,
        snapshot: ClockSnapshot | None = None,
        /,
        **kwargs: Any,
    ) -> None:
        """Append one clock observation row to `clock.csv`.

        Accepts either a `ClockSnapshot` positional argument, keyword fields, or both
        (keyword arguments override snapshot fields).
        """
        row: dict[str, Any] = {}
        if snapshot is not None:
            for field in CLOCK_FIELDS:
                row[field] = getattr(snapshot, field, "")
        if "ts" in kwargs and "sample_ts" not in kwargs:
            kwargs["sample_ts"] = kwargs.pop("ts")
        row.update(kwargs)

        with self._lock:
            if self._closed:
                return
            fh, writer = self._ensure_csv(
                self.clock_path, CLOCK_FIELDS, "_clock_fh", "_clock_writer"
            )
            writer.writerow(row)
            if self._auto_flush:
                fh.flush()

    def record_cap_strip(self, tick: RoiTick, clk: ClockSnapshot) -> None:
        """开局 10 圈里回费前后几帧的费用条原图（无损 PNG，10×195 灰度，不含账号信息）。

        前 10 圈每次回费条空两帧（0/30 暗帽、1/30 不暗），停在这两帧上时条帽常认错
        （2026-12-17 1-7 实机第 60 帧）；存下来看清各种状态下条帽的样子。和上一张一模一样的不存。
        """
        f = int(clk.frame)
        if not clk.in_battle or f <= 0 or f > CAP_STRIP_MAX_FRAME or f % 30 not in CAP_STRIP_PHASES:
            return
        strip = tick.bar_strip
        if strip is None or getattr(strip, "size", 0) == 0:
            return
        import cv2
        import numpy as np

        arr = np.asarray(strip)
        with self._lock:
            if self._closed or self._cap_strip_count >= CAP_STRIP_LIMIT:
                return
            last = self._last_cap_strip
            if last is not None and last.shape == arr.shape and np.array_equal(last, arr):
                return
            self._last_cap_strip = arr.copy()
            self._cap_strip_count += 1
            n = self._cap_strip_count
        cap = "na" if clk.cap_diff is None else f"{clk.cap_diff:+.1f}"
        name = (
            f"{n:04d}_seq{int(tick.seq)}_f{f}_w{clk.bar_width}_run{_flag(clk.running)}"
            f"_bul{_flag(clk.bullet)}_x{clk.speed_m:g}_cap{cap}"
            f"_icon{tick.cost_icon_white if tick.cost_icon_white is not None else 'na'}.png"
        )
        os.makedirs(self.cap_strips_dir, exist_ok=True)
        ok, buf = cv2.imencode(".png", arr)
        if ok:
            buf.tofile(os.path.join(self.cap_strips_dir, name))

    def record_input_row(
        self,
        *,
        sample_ts: float,
        call: str,
        detail: str = "",
        intent: str = "",
        frame: int | None = None,
        speed_m: float | None = None,
        bullet: bool | None = None,
        running: bool | None = None,
        phase: str = "",
        wall: str = "",
    ) -> None:
        """Append one "我们发出去的那一下输入" row to `input.csv`（只记录，不影响行为）。"""
        row: dict[str, Any] = {
            "sample_ts": round(float(sample_ts), 6),
            "wall": wall,
            "call": call,
            "detail": detail,
            "intent": intent,
            "frame": "" if frame is None else int(frame),
            "speed_m": "" if speed_m is None else round(float(speed_m), 2),
            "bullet": "" if bullet is None else bool(bullet),
            "running": "" if running is None else bool(running),
            "phase": phase,
        }
        with self._lock:
            if self._closed:
                return
            fh, writer = self._ensure_csv(
                self.input_path, INPUT_FIELDS, "_input_fh", "_input_writer"
            )
            writer.writerow(row)
            if self._auto_flush:
                fh.flush()

    def record_pause_sample(
        self,
        *,
        kind: str = "",
        target: int | None = None,
        trigger: int | None = None,
        landing: int | None = None,
        latency: int | None = None,
        lead: int | None = None,
        lead_s: float | None = None,
        action_id: str = "",
        index: int | None = None,
        speed_m: float | None = None,
        ts: float | str | None = None,
    ) -> None:
        """Append one pause latency sample to `pause_log.csv`."""
        if latency is None and trigger is not None and landing is not None:
            latency = landing - trigger
        time_val: Any = ts if ts is not None else datetime.now().isoformat(timespec="milliseconds")

        row = {
            "time": time_val,
            "action_id": action_id,
            "index": index,
            "kind": kind,
            "target": target,
            "trigger": trigger,
            "landing": landing,
            "latency": latency,
            "lead": lead,
            "lead_s": lead_s,
            "speed_m": speed_m,
        }
        with self._lock:
            if self._closed:
                return
            fh, writer = self._ensure_csv(
                self.pause_log_path, PAUSE_FIELDS, "_pause_fh", "_pause_writer"
            )
            writer.writerow(row)
            if self._auto_flush:
                fh.flush()

    def close(self) -> None:
        """Flush and close all open files (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for attr in ("_events_fh", "_clock_fh", "_pause_fh", "_input_fh"):
                fh = getattr(self, attr)
                if fh is not None:
                    try:
                        fh.flush()
                    finally:
                        fh.close()
                    setattr(self, attr, None)
            self._clock_writer = None
            self._pause_writer = None
            self._input_writer = None

    def __enter__(self) -> RunRecorder:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
