"""拿录屏核对费用条记帧：录像逐帧喂给正式 ``CostBarClock``，在费用数字 +1 的那张画面比帧号。

标尺（2026-12-16 用户提议「参考回复的费用」）：
- 第几次回费：数费用数字变了几次（和费用条读得准不准无关）；
- 那一圈里的第几帧：那张画面的条宽在回费模型里排第几帧（录像偶尔漏掉清零那一帧）。

要求：从编队页开始录、1920x1080、60 帧、整局 100% 回费、中途不部署（花费用会让数字变小）。
鼠标、拖出来的干员盖住费用条或费用数字的那几张会判错，看结果时要排除。

用法：``clock_replay_video.py 录像.mp4``。只读录像，不碰游戏；逐帧结果写到
``out/clock_replay/<录像名>.csv``（录像和截图带账号信息，只放 out/）。
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path[:1]:
    sys.path.insert(0, str(ROOT))

from wwr.clock.cost_bar_clock import CostBarClock  # noqa: E402
from wwr.clock.cost_model import build_sequence  # noqa: E402
from wwr.clock.entry_pause import EntryPause  # noqa: E402
from wwr.domain.geometry import ViewportGeometry  # noqa: E402
from wwr.perception.hud_detector import HudDetector  # noqa: E402
from wwr.perception.stage_detector import StageDetector  # noqa: E402
from wwr.platform.capture_bus import extract_roi_tick  # noqa: E402

OUT_DIR = ROOT / "out" / "clock_replay"
DIGIT_BOX = (1815, 745, 1905, 800)  # 1920x1080 下费用数字（x0, y0, x1, y1）
DIGIT_WHITE = 170
FLIP_PIXELS = 300  # 白字像素变了这么多才算数字变了
FLIP_GAP = 10  # 两次变化至少隔这么多张（压掉同一次变化的余波）
STAGE_POLL_S = 0.25


def replay(video: Path) -> tuple[list[dict[str, object]], int | None]:
    cap = cv2.VideoCapture(str(video))
    fps = cap.get(cv2.CAP_PROP_FPS) or 60.0
    geom = ViewportGeometry(0, 0, 1920, 1080, 0, 0, 1920, 1080)
    clock = CostBarClock(100.0)
    clock.arm(0)
    hud_det, stage = HudDetector(), StageDetector()
    watch: EntryPause | None = EntryPause(trigger="speed")
    start_vf: int | None = None
    start_screen, last_poll = False, -1.0
    x0, y0, x1, y1 = DIGIT_BOX
    prev_mask: np.ndarray | None = None
    rows: list[dict[str, object]] = []
    vf = 0
    while True:
        ok, bgr = cap.read()
        if not ok:
            break
        if bgr.shape[:2] != (1080, 1920):
            raise SystemExit(f"录像是 {bgr.shape[1]}x{bgr.shape[0]}，只支持 1920x1080")
        ts = vf / fps
        tick = extract_roi_tick(bgr, seq=vf + 1, timespan_s=ts, mono_s=ts, geom=geom)
        in_battle = clock.snapshot().in_battle
        if not in_battle and ts - last_poll >= STAGE_POLL_S:
            last_poll = ts
            start_screen = bool(stage.is_start_screen(bgr))
        elif in_battle:
            start_screen = False
        hud = hud_det.detect_tick(tick, start_screen=start_screen)
        if watch is not None:
            watch.on_tick(tick, hud)
            if watch.pressed:
                watch, start_vf = None, vf
                clock.start_battle()
        clk = clock.on_tick(tick, hud)
        mask = cv2.cvtColor(bgr[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY) > DIGIT_WHITE
        diff = 0 if prev_mask is None else int(np.count_nonzero(mask ^ prev_mask))
        prev_mask = mask
        rows.append(
            {
                "vf": vf,
                "ts": round(ts, 4),
                "frame": clk.frame if start_vf is not None else 0,
                "uncertainty": clk.uncertainty,
                "running": hud.running,
                "speed_m": hud.speed_m,
                "bullet": hud.bullet,
                "bar_width": clk.bar_width,
                "cap_diff": clk.cap_diff,
                "digit_diff": diff,
                "warn": clk.warn,
            }
        )
        vf += 1
    return rows, start_vf


def judge(rows: list[dict[str, object]], start_vf: int) -> list[tuple[int, int, int, int]]:
    """每次数字变化返回 (第几次回费, 录像第几张, 标尺帧, 记帧报的帧)。"""
    seq = build_sequence(100.0, 200000)
    assert seq is not None
    widths, _counts, _caps, cycle_start, _len = seq
    grants = sorted(set(int(x) for x in cycle_start[: len(rows) * 2]))[1:]
    flips: list[dict[str, object]] = []
    last = -FLIP_GAP - 1
    for r in rows:
        vf = int(r["vf"])  # type: ignore[arg-type]
        if vf > start_vf and int(r["digit_diff"]) > FLIP_PIXELS and vf - last > FLIP_GAP:  # type: ignore[arg-type]
            flips.append(r)
            last = vf
    out = []
    for k, r in enumerate(flips):
        if k >= len(grants):
            break
        w = int(r["bar_width"] or 0)  # type: ignore[arg-type]
        offset = next(
            (j for j in range(8) if abs(int(widths[grants[k] + j]) - w) <= 1 and (w > 0 or j == 0)),
            0,
        )
        out.append((k + 1, int(r["vf"]), grants[k] + offset, int(r["frame"])))  # type: ignore[arg-type]
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__)
        return 2
    video = Path(argv[0])
    rows, start_vf = replay(video)
    if start_vf is None:
        print("没认到开局帧（要从编队页开始录）")
        return 1
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_csv = OUT_DIR / f"{video.stem}.csv"
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    result = judge(rows, start_vf)
    bad = [x for x in result if x[3] != x[2]]
    print(f"开局：录像第 {start_vf} 张；回费 {len(result)} 次，帧号不对 {len(bad)} 次")
    for k, vf, truth, got in bad:
        print(f"  第 {k} 次回费（录像第 {vf} 张）：应为 {truth}，记帧报 {got}（{got - truth:+d}）")
    warns = sum(1 for r in rows if r["warn"])
    print(f"报警画面 {warns} 张；逐帧结果：{out_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
