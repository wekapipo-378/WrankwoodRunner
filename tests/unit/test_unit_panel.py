"""在画面上找选中干员的撤退 / 技能按钮（unit_panel，改写自 Cost-bar Plus）。

测试图只留了面板和按钮附近（其余涂黑），整张截图带账号信息不进 git：
- wang_ready_1920.png：1-7 选中望，技能 READY（取自 out/skill_shots/A_…）；
- castle3_no_skill_1278.png：选中 Castle-3，没有技能（取自 retreat_before.png）。
没有 STOP（技能正在生效）的实机图，STOP 这支只能实机验。
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from wwr.perception.unit_panel import UnitPanel, find_unit_panel

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "unit_panel"


def _load(name: str) -> np.ndarray:
    img = cv2.imdecode(np.fromfile(str(FIX / name), np.uint8), cv2.IMREAD_COLOR)
    assert img is not None
    return img


def _near(p: tuple[float, float] | None, q: tuple[float, float], tol: float) -> bool:
    return p is not None and abs(p[0] - q[0]) <= tol and abs(p[1] - q[1]) <= tol


def test_wang_ready_1920_finds_both_buttons() -> None:
    p = find_unit_panel(_load("wang_ready_1920.png"))
    assert p is not None
    # 实机截图上人工核对过：撤退图标约 (894,318)，技能按钮约 (1320,635)
    assert _near(p.retreat, (894, 318), 8)
    assert _near(p.button, (1320, 635), 12)
    assert p.ready and not p.stop and p.can_activate
    assert p.skill_hit(1320, 640)
    assert p.retreat_hit(890, 320)
    assert not p.retreat_hit(1320, 640)
    assert not p.skill_hit(890, 320)
    # 技能按钮右边的"显示攻击范围"方格按钮不算点技能
    assert not p.skill_hit(1510, 614)


def test_wang_ready_scaled_to_1280() -> None:
    img = cv2.resize(_load("wang_ready_1920.png"), (1280, 720), interpolation=cv2.INTER_AREA)
    p = find_unit_panel(img)
    assert p is not None
    assert _near(p.retreat, (596, 212), 6)
    assert _near(p.button, (880, 423), 10)
    assert p.can_activate


def test_unit_without_skill_cannot_activate() -> None:
    p = find_unit_panel(_load("castle3_no_skill_1278.png"))
    assert p is not None
    assert p.selected
    assert _near(p.retreat, (595, 210), 8)
    assert not p.ready and not p.stop
    assert not p.can_activate


def test_name_crop_is_the_name_line() -> None:
    img = _load("castle3_no_skill_1278.png")
    p = find_unit_panel(img)
    assert p is not None
    crop = p.name_crop(img)
    assert crop is not None
    h, w = crop.shape[:2]
    assert 20 <= h <= 35 and 150 <= w <= 230
    # 名字是白字：裁出来的一行里要有不少亮像素
    assert int((crop.min(axis=2) > 150).sum()) > 50


@pytest.mark.parametrize("shape", [(720, 1280, 3), (1080, 1920, 3)])
def test_blank_frame_has_no_panel(shape: tuple[int, int, int]) -> None:
    assert find_unit_panel(np.zeros(shape, np.uint8)) is None


def test_bad_input_returns_none() -> None:
    assert find_unit_panel(None) is None
    assert find_unit_panel(np.zeros((100, 100), np.uint8)) is None


def test_hit_zones_need_the_button() -> None:
    p = UnitPanel(scale=1.0, origin=0.0, bar=300.0, width=1031, height=580)
    assert not p.selected and not p.can_activate
    assert not p.skill_hit(500, 300) and not p.retreat_hit(500, 300)
    stop = UnitPanel(scale=1.0, origin=0.0, bar=300.0, width=1031, height=580, button=(700.0, 400.0), stop=True)
    assert stop.can_activate
    # 判定区是菱形：正下方 7 像素偏移，左右 68、上下 72、合计 94 以内
    assert stop.skill_hit(700, 407)
    assert stop.skill_hit(760, 407)
    assert not stop.skill_hit(769, 407)
    assert not stop.skill_hit(760, 450)
