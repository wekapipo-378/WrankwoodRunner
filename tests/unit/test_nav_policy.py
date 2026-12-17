"""自动重开判断规则的测试：只有该点的时候才有落点。"""

from __future__ import annotations

from pathlib import Path

import pytest

import wwr.nav.nav_policy as np_
from wwr.nav.nav_policy import (
    Confirmer,
    Decision,
    RoundTracker,
    Target,
    TargetError,
    decide,
)
from wwr.perception.nav_detector import DetailInfo, MapNode, NavDetector, NavPage

T = Target("1-7", "暴君")


def _node(code: str, x: int = 959, y: int = 338) -> MapNode:
    return MapNode(code, x, y, 0.95, 0.98)


def _detail(**kw) -> NavPage:
    base = dict(
        code="1-7",
        glyph_score=0.99,
        name="暴君",
        difficulty="normal",
        practice_enabled=True,
        proxy_on=False,
    )
    return NavPage("detail", detail=DetailInfo(**{**base, **kw}))


# ---- 会点的 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "action", "point"),
    [
        (NavPage("failed"), "失败页点空白", np_.BLANK_POINT),
        (NavPage("map", nodes=(_node("1-6", 245, 518), _node("1-7"))), "点目标关", (959, 338)),
        (_detail(), "点演习", (1340, 985)),
        (NavPage("squad", squad_mode="practice"), "编队点开始行动", np_.SQUAD_START_POINT),
        (NavPage("squad", squad_mode="normal"), "编队点开始行动", np_.SQUAD_START_POINT),  # 编队不管
        (NavPage("squad", squad_mode=None), "编队点开始行动", np_.SQUAD_START_POINT),
        (NavPage("settle", stars=2), "结算页点空白", np_.BLANK_POINT),
        (NavPage("settle", stars=0), "结算页点空白", np_.BLANK_POINT),
        (NavPage("unknown", nodes=(_node("1-6", 245, 518), _node("1-7"))), "点目标关", (959, 338)),
        (NavPage("unknown", nodes=(_node("暴君", 500, 600),)), "点目标关", (500, 600)),
    ],
)
def test_click_rules(page, action, point):
    d = decide(page, T)
    assert (d.verdict, d.action, d.point) == ("click", action, point)


# ---- 不该点的 -------------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "verdict", "word"),
    [
        (NavPage("map", nodes=(_node("1-6"), _node("1-?"))), "stop", "找不到"),
        (NavPage("map", nodes=(_node("1-70"), _node("11-7"))), "stop", "找不到"),
        (NavPage("map", nodes=(_node("1-7"), _node("1-7", 300, 300))), "stop", "不唯一"),
        (NavPage("map"), "stop", "找不到"),
        (NavPage("settle"), "wait", "星星"),
        (NavPage("unknown"), "wait", "认不出"),
        (NavPage("unknown", nodes=(_node("1-6"),)), "wait", "找不到"),
        (NavPage("unknown", nodes=(_node("1-7"), _node("暴君", 300, 300))), "wait", "不唯一"),
        (NavPage("unknown", nodes=(_node("1-7", 1700, 60),)), "stop", "禁区"),  # 地图禁区照样套
        (NavPage("unknown", blocker="save_proxy"), "wait", "save_proxy"),
        (NavPage("unsupported"), "wait", "16:9"),
    ],
)
def test_no_point_unless_everything_fits(page, verdict, word):
    d = decide(page, T)
    assert d.verdict == verdict and d.point is None and d.action == ""
    assert any(word in r for r in d.reasons)


def test_detail_checks_code_only():
    """用户 2026-12-16 定：详情页只核对代号，别的字段不管。"""
    for page in (
        _detail(name=None),
        _detail(difficulty="raid", proxy_on=None),
        _detail(practice_enabled=False),
    ):
        d = decide(page, T)
        assert (d.verdict, d.action, d.point) == ("click", "点演习", (1340, 985))
    for page in (_detail(code="1-1"), _detail(code=""), NavPage("detail")):
        d = decide(page, T)
        assert d.verdict == "stop" and "代号不符" in d.reasons[0]


def test_map_matches_code_or_name():
    """地图读字（用户 2026-12-16 定）：代号或关卡名完全一样都算，别的字不算。"""
    by_name = NavPage("map", nodes=(MapNode("暴君", 900, 400, 0.9, 0.9), MapNode("1-6", 700, 300, 0.9, 0.9)))
    d = decide(by_name, T)
    assert (d.verdict, d.point) == ("click", (900, 400))
    noise = NavPage("map", nodes=(MapNode("OPERATION", 900, 400, 0.9, 0.9), MapNode("1-6", 700, 300, 0.9, 0.9)))
    d = decide(noise, T)
    assert d.verdict == "stop" and "1-6" in d.reasons[0] and "OPERATION" not in d.reasons[0]
    both = NavPage("map", nodes=(MapNode("1-7", 900, 380, 0.9, 0.9), MapNode("暴君", 900, 420, 0.9, 0.9)))
    assert decide(both, T).verdict == "stop"  # 代号和名字各认出一段：不唯一，不点


@pytest.mark.parametrize(
    ("kind", "point", "zone"),
    [
        ("detail", (1100, 985), "突袭模式按钮"),
        ("detail", (1700, 985), "开始行动按钮"),
        ("detail", (1750, 890), "代理指挥"),
        ("squad", (1655, 320), "助战位"),
        ("squad", (1864, 60), "垃圾桶"),
        ("squad", (1830, 525), "右箭头"),
        ("squad", (1655, 1040), "底部编队页签"),
        ("settle", (1466, 392), "保存代理阵容弹窗"),
        ("settle", (300, 900), "下半边掉落物"),
        ("map", (405, 58), "左上返回一带"),
        ("map", (1700, 1020), "右下章节切换"),
        ("map", (-1, 500), "画面外"),
        ("map", (1920, 500), "画面外"),
        ("unknown", (960, 540), "没有登记过的画面"),
    ],
)
def test_forbidden_zones(kind, point, zone):
    assert np_.forbidden_zone(kind, point) == zone


@pytest.mark.parametrize("at", [(1700, 1020), (300, 60)])
def test_node_inside_forbidden_zone_is_refused(at):
    d = decide(NavPage("map", nodes=(_node("1-7", *at),)), T)
    assert d.verdict == "stop" and d.point is None and "禁区" in d.reasons[0]


def test_practice_point_is_far_from_neighbours():
    x, _y = np_.PRACTICE_POINT
    assert x - 1246 >= 90 and 1556 - x >= 90


# ---- 这一把算什么 ---------------------------------------------------------


def test_settle_judged_by_stars():  # 用户 2026-12-16 定，照 ArknightsAutoOperator
    d = decide(NavPage("settle", stars=3), T)
    assert (d.verdict, d.point, d.action) == ("done", None, "")
    d = decide(NavPage("settle", stars=1), T)
    assert (d.verdict, d.action) == ("click", "结算页点空白")
    assert decide(NavPage("settle"), T).verdict == "wait"  # 星星没读准不点


CLEAN = NavPage("unknown", hud="clean")
LEAK = NavPage("unknown", hud="leak")
BLIND = NavPage("unknown")
FAILED = NavPage("failed")
S3 = NavPage("settle", stars=3)
S2 = NavPage("settle", stars=2)
S0 = NavPage("settle", stars=0)
SD = NavPage("settle")  # 星星没读准
SAVE3 = NavPage("unknown", blocker="save_proxy", stars=3)
MAP = NavPage("map", nodes=(_node("1-7"),))


def _outcome(*pages: NavPage, gap: float = 0.3) -> str:
    r = RoundTracker()
    for i, p in enumerate(pages):
        r.feed(p, i * gap)
    return r.outcome()


@pytest.mark.parametrize(
    ("pages", "want"),
    [
        ([CLEAN, BLIND, S3, S3], "success"),
        ([CLEAN, BLIND, SAVE3, SAVE3], "success"),  # 保存代理弹窗不挡星星
        ([CLEAN, LEAK, LEAK, BLIND, S2, S2], "failed"),
        ([FAILED, FAILED, BLIND, S0, S0], "failed"),
        ([FAILED, FAILED, BLIND, S3, S3], "failed"),  # 看到失败页就够了
        ([S0, S3, S3], "success"),  # 星星动画：亮完才算
        ([S3], "unreadable"),  # 只读到一次
        ([S3, S2], "unreadable"),  # 两次不一样
        ([SD, SD], "unreadable"),
        ([S3, S3, CLEAN, BLIND, SD], "unreadable"),  # 中途误认结算
        ([LEAK, LEAK, S2, S2, MAP, MAP, CLEAN, S3, S3], "success"),  # 翻篇
        ([CLEAN, CLEAN], "unreadable"),  # 还没到结算
    ],
)
def test_round_outcome(pages, want):
    assert _outcome(*pages) == want


def test_stars_stay_while_on_settle():
    r = RoundTracker()
    for t, p in ((0.0, CLEAN), (3.2, S3), (3.5, S3), (30.0, S3)):
        r.feed(p, t)
    assert r.outcome() == "success"  # 在结算页停多久都不影响


# ---- 连续两次一致 ---------------------------------------------------------


def _click(x: int = 100, reason: str = "r") -> Decision:
    return Decision("click", "点目标关", (x, 100), (reason,))


def test_confirmer_needs_two_agreeing_reads():
    c = Confirmer()
    assert c.feed("map", _click(), 0.0) is None
    assert c.feed("map", _click(102), 0.3) == _click(102)
    assert c.feed("map", _click(102), 0.6) is not None  # 一直一致就一直成立


def test_confirmer_resets_on_any_change():
    c = Confirmer()
    c.feed("map", _click(), 0.0)
    assert c.feed("map", _click(120), 0.3) is None  # 位置变了
    assert c.feed("map", _click(120, "别的"), 0.6) is None  # 原因变了
    assert c.feed("detail", _click(120, "别的"), 0.9) is None  # 画面变了
    assert c.feed("detail", Decision("stop", "", None, ("别的",)), 1.2) is None
    assert c.feed("detail", _click(120, "别的"), 1.5) is None  # 变回来也要重新数


def test_confirmer_too_close_does_not_count():
    c = Confirmer()
    c.feed("map", _click(), 0.0)
    assert c.feed("map", _click(), 0.1) is None
    assert c.feed("map", _click(), 0.2) is None
    assert c.feed("map", _click(), 0.3) is not None


# ---- 目标关 ---------------------------------------------------------------

LEVELS = [
    {"code": "1-7", "name": "暴君", "stageId": "main_01-07"},
    {"code": "1-7", "name": "暴君", "stageId": "main_01-07#f#"},
    {"code": "10-7", "name": "使命召唤", "stageId": "easy_10-06"},
    {"code": "10-7", "name": "使命召唤", "stageId": "main_10-06"},
    {"code": "TR-1", "name": "教学", "stageId": "tr_01"},
    {"code": "2-1", "name": "甲", "stageId": "main_02-01"},
    {"code": "2-1", "name": "乙", "stageId": "main_02-01#f#"},
]


def test_resolve_target_ok():
    assert np_.resolve_target(LEVELS, " 1-7 ") == T


@pytest.mark.parametrize("code", ["9-9", "10-7", "TR-1", "2-1", "暴君", ""])
def test_resolve_target_rejects(code):
    with pytest.raises(TargetError):
        np_.resolve_target(LEVELS, code)


def test_missing_glyph_text():
    det = NavDetector()
    assert np_.missing_glyph_text(det, "1-7") is None
    text = np_.missing_glyph_text(det, "1-4")
    assert text is not None and "地图缺 4" in text and "详情页" not in text


def test_policy_has_no_input_code():
    src = Path(np_.__file__).read_text(encoding="utf-8")
    for word in ("input_win32", "touch", "SendInput", "SetCursorPos", "mouse_", "press_key"):
        assert word not in src
