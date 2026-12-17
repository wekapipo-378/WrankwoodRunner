"""节点表跑导航的测试：认到就点、不回退、不补点、认不出就等到超时停。"""

from __future__ import annotations

from collections.abc import Callable

from wwr.nav.nav_flow import BACK, BACK_START, ENTER, Step, run_flow
from wwr.nav.nav_policy import BLANK_POINT, Target
from wwr.perception.nav_detector import DetailInfo, MapNode, NavPage

T = Target("1-7", "暴君")
PARK = (20, 1060)

BLIND = NavPage("unknown")
MAP = NavPage("map", nodes=(MapNode("1-7", 959, 338, 0.9, 0.9),))
DETAIL = NavPage("detail", detail=DetailInfo("1-7", 0.9, "暴君", "normal", True, False))
SQUAD = NavPage("squad", squad_mode="practice")


class _Hands:
    def __init__(
        self, blocked: str | None = None, looks: Callable[[], int] | None = None
    ) -> None:
        self.clicks: list[tuple[int, int]] = []
        self.at_click: list[int] = []  # 点下去时已经看过几帧
        self.blocked = blocked
        self._looks = looks

    def problem(self) -> str | None:
        return self.blocked

    def mouse(self) -> tuple[int, int]:
        return (700, 500)

    def click(self, point: tuple[int, int]) -> tuple[int, int]:
        self.clicks.append(point)
        if self._looks is not None:
            self.at_click.append(self._looks())
        return point

    def park(self) -> tuple[int, int]:
        return PARK


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, secs: float) -> None:
        self.t += secs


class _Run:
    """``pages`` 一次给一帧，用完了就重复最后一帧。"""

    def __init__(self, pages: list[NavPage], **kwargs: object) -> None:
        self.pages = pages
        self.i = 0
        self.clock = _Clock()
        self.events: list[str] = []
        self.hands = _Hands(looks=lambda: self.i)
        self.result = run_flow(
            kwargs.pop("flow", ENTER),  # type: ignore[arg-type]
            kwargs.pop("start", "map"),  # type: ignore[arg-type]
            T,
            self.hands,
            look=self._look,
            capture=lambda: None,
            stopped=lambda: False,
            on_event=lambda name, _d: self.events.append(name),
            clock=self.clock,
            sleep=self.clock.sleep,
            period_s=0.15,
            **kwargs,  # type: ignore[arg-type]
        )

    def _look(self) -> NavPage:
        page = self.pages[min(self.i, len(self.pages) - 1)]
        self.i += 1
        return page


def test_three_steps_click_twice_then_stop_on_squad():
    r = _Run([MAP, BLIND, DETAIL, DETAIL, DETAIL, BLIND, SQUAD])
    assert r.hands.clicks == [(959, 338), (1340, 985)]
    assert r.result.ok and r.result.code == "on_squad"
    assert [e for e in r.events if e != "page"] == ["click", "click"]


def test_one_sighting_is_enough():
    r = _Run([MAP])
    assert r.hands.clicks == [(959, 338)]
    assert r.hands.at_click == [1]  # 第一帧认出就点了，没有等第二次


def test_clicked_page_never_clicked_again():
    r = _Run([MAP, MAP, MAP, MAP])
    assert r.hands.clicks == [(959, 338)]
    assert r.result.code == "timeout"


def test_practice_click_waits_for_dwell():
    """详情页认出后多等 0.3 秒再点演习（淡入时点会打空，实机 15:15 那把就是）。"""
    r = _Run([MAP, BLIND, DETAIL, DETAIL, DETAIL, DETAIL, SQUAD])
    assert r.hands.clicks == [(959, 338), (1340, 985)]
    assert r.hands.at_click[1] >= 4  # 0.3 秒 / 0.15 秒一看：至少第 4 帧才点演习


def test_detail_checks_code_only():
    """详情页只核对代号（用户 2026-12-16 定）：代号对了，别的字段再不对劲也点演习。"""
    odd = NavPage("detail", detail=DetailInfo("1-7", 0.9, "孤岛", "raid", False, True))
    r = _Run([MAP, BLIND, odd, odd, odd, BLIND, SQUAD])
    assert r.hands.clicks == [(959, 338), (1340, 985)]
    assert r.result.ok and r.result.code == "on_squad"


def test_detail_wrong_code_is_not_clicked():
    wrong = NavPage("detail", detail=DetailInfo("1-1", 0.9, "暴君", "normal", True, False))
    r = _Run([MAP, BLIND, wrong])
    assert r.hands.clicks == [(959, 338)]
    assert not r.result.ok and r.result.code == "timeout"
    assert "代号不符" in r.result.message


def test_bare_detail_page_without_code_is_not_clicked():
    r = _Run([MAP, BLIND, NavPage("detail")])
    assert r.hands.clicks == [(959, 338)]
    assert not r.result.ok and "读到 空" in r.result.message


def test_map_without_target_clicks_nothing():
    empty = NavPage("map", nodes=(MapNode("1-8", 400, 300, 0.9, 0.9),))
    r = _Run([empty])
    assert r.hands.clicks == []
    assert r.result.code == "timeout"


def test_map_target_in_forbidden_corner_clicks_nothing():
    corner = NavPage("map", nodes=(MapNode("1-7", 1500, 50, 0.9, 0.9),))
    r = _Run([corner])
    assert r.hands.clicks == []
    assert r.result.code == "timeout"


def test_unknown_page_waits_then_times_out():
    r = _Run([BLIND])
    assert r.result.code == "timeout"
    assert r.clock.t >= 8.0


def test_dwell_holds_click():
    slow = {"map": Step("地图上恰好一个目标关", "map", "点目标关", (), 8.0, 1.0)}
    r = _Run([MAP], flow=slow)
    assert r.hands.clicks == [(959, 338)]
    assert r.hands.at_click == [8]  # 1 秒 dwell / 0.15 秒一看，第 8 帧才点


def test_blocked_hands_never_clicks():
    hands = _Hands(blocked="游戏不在前台")
    clock = _Clock()
    result = run_flow(
        ENTER,
        "map",
        T,
        hands,
        look=lambda: MAP,
        capture=lambda: None,
        stopped=lambda: False,
        clock=clock,
        sleep=clock.sleep,
    )
    assert hands.clicks == []
    assert result.code == "not_ready"


def test_capture_problem_stops_before_click():
    hands = _Hands()
    clock = _Clock()
    result = run_flow(
        ENTER,
        "map",
        T,
        hands,
        look=lambda: MAP,
        capture=lambda: "抓屏断了（游戏关了？）",
        stopped=lambda: False,
        clock=clock,
        sleep=clock.sleep,
    )
    assert hands.clicks == []
    assert result.code == "capture"


def test_stopped_before_click():
    hands = _Hands()
    clock = _Clock()
    result = run_flow(
        ENTER,
        "map",
        T,
        hands,
        look=lambda: MAP,
        capture=lambda: None,
        stopped=lambda: True,
        clock=clock,
        sleep=clock.sleep,
    )
    assert hands.clicks == []
    assert result.code == "stopped"


def test_entry_for_skips_settle_failed_battle_only():
    from wwr.nav.nav_flow import entry_for

    assert entry_for(SQUAD) == ()  # 已经在编队：不用走
    assert entry_for(NavPage("squad", squad_mode="normal")) == ()  # 编队不管（2026-12-16）
    assert entry_for(MAP) == ("map",)
    assert entry_for(DETAIL) == ("detail",)
    assert entry_for(BLIND) == ("map",)  # 认不出的画面从找关卡起步（2026-12-16）
    assert entry_for(NavPage("failed")) is None  # 失败页、结算页不接（用户定）
    assert entry_for(NavPage("settle")) is None
    assert entry_for(NavPage("unknown", hud="clean")) is None  # 战斗中不接


# ---- 2026-12-16：按流程读字找关卡、离开战斗也走节点表（照 ArknightsAutoOperator） ----

TEXT = NavPage("unknown", nodes=(MapNode("1-7", 959, 338, 0.9, 0.9),))  # 没有 EPISODE，读字读到
FAILED = NavPage("failed")
SETTLE2 = NavPage("settle", stars=2)
SETTLE3 = NavPage("settle", stars=3)


def test_find_stage_on_page_without_episode():
    r = _Run([BLIND, TEXT, BLIND, DETAIL, DETAIL, DETAIL, DETAIL, SQUAD])
    assert r.hands.clicks == [(959, 338), (1340, 985)]
    assert r.result.code == "on_squad"


def test_unknown_page_text_is_ignored_when_not_finding_stage():
    r = _Run([TEXT], start="detail")
    assert r.hands.clicks == [] and r.result.code == "timeout"


def test_back_walks_failed_settle_stage_practice():
    pages = [FAILED] * 10 + [BLIND, *[SETTLE2] * 16, BLIND, TEXT, *[DETAIL] * 4, SQUAD]
    r = _Run(pages, flow=BACK, start=BACK_START)
    assert r.hands.clicks == [BLANK_POINT, BLANK_POINT, (959, 338), (1340, 985)]
    assert r.result.ok and r.result.code == "on_squad"


def test_back_three_stars_is_success_without_click():
    r = _Run([BLIND, SETTLE3], flow=BACK, start=BACK_START)
    assert r.hands.clicks == [] and r.result.ok and r.result.code == "success"


def test_back_settle_clicked_again_at_most_four_times():
    r = _Run([*[FAILED] * 10, *[SETTLE2] * 200], flow=BACK, start=BACK_START)
    assert r.hands.clicks == [BLANK_POINT] * 5  # 失败页 1 下 + 结算页 4 下
    assert not r.result.ok and r.result.code == "again"
