"""Unit tests for wwr.io (json_store, run_recorder)."""

from __future__ import annotations

import codecs
import csv
import json
import re
import threading
from pathlib import Path

import pytest

from wwr.domain.axis import (
    AxisAction,
    AxisDocument,
    AxisMeta,
    AxisSettings,
)
from wwr.domain.events import RuntimeEvent
from wwr.domain.state import ClockSnapshot
from wwr.io import (
    CLOCK_FIELDS,
    PAUSE_FIELDS,
    AxisFormatError,
    RunRecorder,
    build_ai_conversion_prompt,
    list_axis_files,
    load_axis_json,
    parse_axis_json,
    save_axis_json,
)

# ---------------------------------------------------------------------------
# json_store
# ---------------------------------------------------------------------------


def test_save_and_load_axis_json_atomic_and_unique_ids(tmp_path: Path) -> None:
    doc = AxisDocument(
        meta=AxisMeta(name="1-7测试", stage_code="1-7", author="tester"),
        settings=AxisSettings(
            cost_rates=[100.0, 50.0],
            clock_mode="hybrid",
            default_2x=True,
        ),
        actions=[
            AxisAction(
                id="dup_id",
                frame=60,
                kind="deploy",
                unit="桃金娘",
                pos="D4",
                dir="右",
                note="开局下桃",
            ),
            AxisAction(
                id="dup_id",
                frame=180,
                frame_end=210,
                kind="skill",
                unit="桃金娘",
                when="cost >= 10",
                note="开技能",
            ),
        ],
    )

    out_file = tmp_path / "axes" / "sample.json"
    save_axis_json(doc, str(out_file))

    assert out_file.exists()
    # No leftover temporary files in directory
    assert [p.name for p in out_file.parent.iterdir()] == ["sample.json"]

    raw = out_file.read_text(encoding="utf-8")
    assert "桃金娘" in raw  # ensure_ascii=False
    parsed_raw = json.loads(raw)
    assert "lead_ms" not in parsed_raw["settings"]
    assert "negative_cost" not in parsed_raw["settings"]
    assert parsed_raw["meta"]["updated_at"] != ""

    loaded = load_axis_json(str(out_file))
    assert loaded.meta.stage_code == "1-7"
    assert len(loaded.actions) == 2
    assert loaded.actions[0].id != loaded.actions[1].id
    assert loaded.actions[0].dir == "right"
    assert loaded.actions[1].when == "cost >= 10"


def test_parse_axis_json_friendly_chinese_errors() -> None:
    with pytest.raises(AxisFormatError, match="为空"):
        parse_axis_json("   ")

    with pytest.raises(AxisFormatError, match=r"JSON 语法错误.*第 \d+ 行第 \d+ 列"):
        parse_axis_json('{"schema_version": 1, "actions": [}')

    with pytest.raises(AxisFormatError, match="顶层必须是对象"):
        parse_axis_json("[1, 2, 3]")

    bad_payload = json.dumps(
        {
            "schema_version": 1,
            "actions": [
                {"frame": -5, "kind": "unknown_op"},
                {"frame": 100, "frame_end": 50, "kind": "pause"},
            ],
        },
        ensure_ascii=False,
    )
    with pytest.raises(AxisFormatError) as exc_info:
        parse_axis_json(bad_payload)
    msg = str(exc_info.value)
    assert "actions[0].frame" in msg
    assert "第 1 条动作" in msg
    assert "actions[0].kind" in msg
    assert "第 2 条动作" in msg
    assert len(exc_info.value.issues) >= 3

    bad_cond = json.dumps(
        {
            "schema_version": 1,
            "actions": [
                {"frame": 30, "kind": "skill", "unit": "能天使", "when": "__import__('os')"},
            ],
        },
        ensure_ascii=False,
    )
    with pytest.raises(AxisFormatError, match=r"actions\[0\]\.when"):
        parse_axis_json(bad_cond)


def test_list_axis_files(tmp_path: Path) -> None:
    assert list_axis_files(str(tmp_path / "does_not_exist")) == []

    f_json = tmp_path / "a.json"
    f_hidden = tmp_path / ".secret.json"
    f_txt = tmp_path / "readme.txt"

    f_json.write_text("{}", encoding="utf-8")
    f_hidden.write_text("{}", encoding="utf-8")
    f_txt.write_text("hi", encoding="utf-8")

    files = list_axis_files(str(tmp_path))
    assert [f["name"] for f in files] == ["a.json"]
    assert files[0]["type"] == "json"
    assert all("path" in f and "updated_at" in f and "mtime" in f for f in files)


def test_build_ai_conversion_prompt_contains_valid_example() -> None:
    prompt = build_ai_conversion_prompt()
    for token in ("schema_version", "deploy", "skill", "retreat", "cost_bar", "hp_cur"):
        assert token in prompt

    match = re.search(r"```json\s*(\{.*?\})\s*```", prompt, flags=re.DOTALL)
    assert match is not None
    doc = parse_axis_json(match.group(1))
    assert doc.meta.stage_code == "1-7"
    assert len(doc.actions) >= 2


# ---------------------------------------------------------------------------
# run_recorder
# ---------------------------------------------------------------------------


def test_run_recorder_jsonl_and_bom_csv(tmp_path: Path) -> None:
    run_dir = tmp_path / "run_001"
    with RunRecorder(str(run_dir)) as rec:
        rec.record_event(RuntimeEvent(kind="action_ok", ts=100.5, data={"unit": "桃金娘", "frame": 60}))
        rec.record_event(RuntimeEvent(kind="paused", ts=101.0, data={"reason": "manual"}))

        snap = ClockSnapshot(
            pkt_seq=10,
            sample_ts=12.345,
            frame=60,
            uncertainty=1,
            in_battle=True,
            armed=True,
            running=True,
            speed_m=2.0,
            bullet=False,
            neg_cost=False,
            phase=5,
            cycle_len=30,
            rate_percent=100.0,
            bar_width=32,
            source="cost_bar",
            warn="",
        )
        rec.record_clock_row(snap)
        rec.record_clock_row(ts=12.378, pkt_seq=11, frame=61, speed_m=2.0, source="hybrid")

        rec.record_pause_sample(
            action_id="act_01",
            index=1,
            kind="deploy",
            target=60,
            trigger=56,
            landing=59,
            lead=4,
            lead_s=0.133,
            speed_m=1.0,
            ts="2026-12-01T00:00:01.000",
        )
        rec.record_pause_sample(
            action_id="act_02",
            index=2,
            kind="skill",
            target=120,
            trigger=115,
            landing=119,
            lead=5,
            lead_s=0.083,
            speed_m=2.0,
            ts="2026-12-01T00:00:02.000",
        )

    assert rec.closed is True
    # Idempotent close & safe no-op after close
    rec.close()
    rec.record_event(RuntimeEvent(kind="ignored", ts=999.0))

    # Verify events.jsonl
    event_lines = (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(event_lines) == 2
    ev0 = json.loads(event_lines[0])
    assert ev0["kind"] == "action_ok"
    assert ev0["data"]["unit"] == "桃金娘"

    # Verify clock.csv has single UTF-8 BOM + expected rows
    clock_bytes = (run_dir / "clock.csv").read_bytes()
    assert clock_bytes.startswith(codecs.BOM_UTF8)
    assert clock_bytes.count(codecs.BOM_UTF8) == 1
    with open(run_dir / "clock.csv", encoding="utf-8-sig", newline="") as fh:
        clock_rows = list(csv.DictReader(fh))
    assert tuple(clock_rows[0].keys()) == CLOCK_FIELDS
    assert len(clock_rows) == 2
    assert clock_rows[0]["frame"] == "60"
    assert clock_rows[0]["bar_width"] == "32"
    assert clock_rows[1]["frame"] == "61"
    assert clock_rows[1]["source"] == "hybrid"

    # Verify pause_log.csv has single UTF-8 BOM + auto-computed latency
    pause_bytes = (run_dir / "pause_log.csv").read_bytes()
    assert pause_bytes.startswith(codecs.BOM_UTF8)
    assert pause_bytes.count(codecs.BOM_UTF8) == 1
    with open(run_dir / "pause_log.csv", encoding="utf-8-sig", newline="") as fh:
        pause_rows = list(csv.DictReader(fh))
    assert tuple(pause_rows[0].keys()) == PAUSE_FIELDS
    assert len(pause_rows) == 2
    assert pause_rows[0]["latency"] == "3"  # 59 - 56
    assert pause_rows[1]["latency"] == "4"  # 119 - 115


def test_run_recorder_thread_safety(tmp_path: Path) -> None:
    run_dir = tmp_path / "concurrent_run"
    with RunRecorder(str(run_dir), auto_flush=False) as rec:
        def worker(tid: int) -> None:
            for i in range(25):
                rec.record_event(RuntimeEvent(kind="tick", ts=float(i), data={"tid": tid, "i": i}))
                rec.record_clock_row(sample_ts=float(i), pkt_seq=tid * 100 + i, frame=i)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    event_lines = (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(event_lines) == 100
    for line in event_lines:
        parsed = json.loads(line)
        assert parsed["kind"] == "tick"

    with open(run_dir / "clock.csv", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 100
