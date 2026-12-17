"""按节点表跑战斗外的导航（照 MaaFramework 的 Pipeline 结构重写，不用它的代码）。

一个节点 = 认哪个画面 + 认到做什么 + 做完去试哪些节点 + 这一步最多等多久 + 命中后最少等多久。
一次认出就动手，不等第二次；点过的不回退。节点把自己写进「做完去试哪些节点」才会再点，
最多点 ``max_times`` 次（结算页：游戏刚出结算页那几秒不理点击）。
认不出来就原地等，到这一步的超时就停，报停在哪个节点。
找关卡那一步不管有没有 EPISODE：认不出的画面读到目标关也算（用户 2026-12-16 定，照
ArknightsAutoOperator），点错靠详情页核对代号兜住。

只有战斗外的流程用它。战斗内的时序（暂停、过帧）不碰。
加新画面（升级弹窗、干员等级过低……）在这里加一行节点，不用改执行器。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from wwr.perception.nav_detector import NavPage

from .nav_policy import Decision, Target, decide
from .stage_nav import NavHands, NavResult

LOOK_S = 0.15  # 多久看一次画面（和回编队看画面一致）


@dataclass(frozen=True)
class Step:
    """一个节点。``act`` 为空表示「到这一步就算走完」。"""

    match: str  # 说人话的「认什么」，只写日志和停下的说明
    kind: str  # 认哪个画面
    act: str | None  # 认到做什么；空 = 走完
    next: tuple[str, ...] = ()  # 做完去试哪些节点，按顺序先认出先用
    timeout_s: float = 8.0  # 这一步最多等多久
    dwell_s: float = 0.0  # 命中后最少等多久再动手
    done_code: str = "done"  # 走完时的结果码
    max_times: int = 1  # 这一步最多点几次


# 进关：地图点目标关 → 详情点演习 → 到蓝色演习编队就停
ENTER: Mapping[str, Step] = {
    "map": Step("地图上恰好一个目标关", "map", "点目标关", ("detail",), timeout_s=8.0),
    # 详情页淡入时提前一两帧就能认出，立刻点会打在动画上（实机 15:15 那把演习没点中）：
    # 认出后多等 0.3 秒再点，中途认不出/判断变了就重新计时
    "detail": Step("详情页代号对", "detail", "点演习", ("squad",), 8.0, 0.3),
    "squad": Step("蓝色演习编队", "squad", None, (), 8.0, done_code="on_squad"),
}

# 回编队：失败页 → 结算页 → 找关卡 → 详情 → 编队（离开战斗也走节点表，用户 2026-12-16 定）
BACK: Mapping[str, Step] = {
    # 失败页：稳定 1 秒再点；结算页：动画长，稳定 2 秒再点（实机 run_20261205_114046）
    "failed": Step("任务失败页", "failed", "失败页点空白", ("settle",), 20.0, 1.0),
    # 刚出结算页约 4~5 秒内点了游戏不理：还在就再点，连首次最多 4 下（12-05 定的最多补 3 下）
    "settle": Step("结算页", "settle", "结算页点空白", ("settle", "map"), 20.0, 2.0, max_times=4),
    **ENTER,
}
BACK_START = ("failed", "settle")

# 起跑点：认到哪个画面，从哪个节点起步。表里没有的画面不接（先走到能接的画面）
START: Mapping[str, tuple[str, ...]] = {
    "map": ("map",),
    "detail": ("detail",),
}


def entry_for(page: NavPage) -> tuple[str, ...] | None:
    """从当前画面起跑要走哪些节点；空元组 = 已经在编队；None = 这个画面不接。

    编队不看蓝 / 橙；认不出、又不是战斗画面的，从找关卡起步（用户 2026-12-16 定）。
    结算页、失败页、战斗中照旧不接：判成败要这一把的记录。
    """
    if page.kind == "squad":
        return ()
    if page.kind == "unknown" and page.hud is None:
        return ("map",)
    return START.get(page.kind)


def run_flow(
    flow: Mapping[str, Step],
    start: str | tuple[str, ...],
    target: Target,
    hands: NavHands,
    *,
    look: Callable[[], NavPage | None],
    capture: Callable[[], str | None],
    stopped: Callable[[], bool],
    on_event: Callable[[str, dict[str, Any]], None] = lambda _name, _data: None,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], None] = time.sleep,
    period_s: float = LOOK_S,
) -> NavResult:
    """按节点表走，认到就做；走完返回 ``done_code``，停就返回原因。

    候选节点的画面判断是「完成」（结算页三星）就返回 ``success``。
    """
    wanted: tuple[str, ...] = (start,) if isinstance(start, str) else start
    entered = {name: clock() for name in wanted}
    times: dict[str, int] = {}
    hit_key: tuple[str, str] | None = None
    hit_at = 0.0
    shown: tuple[str, str, tuple[str, ...]] | None = None
    last_note = ""

    while True:
        if stopped():
            return NavResult(False, "stopped", "自动重开已停")
        problem = capture()
        if problem is not None:
            return NavResult(False, "capture", problem)
        now = clock()
        page = look()
        if page is not None:
            decision = decide(page, target)
            key_shown = (page.kind, decision.verdict, decision.reasons)
            if key_shown != shown:
                shown = key_shown
                last_note = f"{page.kind}：{'；'.join(decision.reasons)}"
                on_event(
                    "page",
                    {"page": page.kind, "verdict": decision.verdict,
                     "reasons": list(decision.reasons)},  # fmt: skip
                )
            if decision.verdict == "done" and any(_sees(flow[n], page) for n in wanted):
                return NavResult(True, "success", "；".join(decision.reasons))
            name = _hit(flow, wanted, page, decision)
            if name is None:
                hit_key = None
            else:
                step = flow[name]
                key = (name, decision.action)
                if key != hit_key:
                    hit_key, hit_at = key, now
                if now - hit_at >= step.dwell_s:
                    if step.act is None:
                        return NavResult(True, step.done_code, f"到「{step.match}」了")
                    if times.get(name, 0) >= step.max_times:
                        return NavResult(
                            False, "again", f"「{step.act}」点了 {step.max_times} 次还在「{step.match}」"
                        )
                    problem = hands.problem()
                    if problem is not None:
                        return NavResult(False, "not_ready", f"没有{step.act}：{problem}")
                    times[name] = times.get(name, 0) + 1
                    assert decision.point is not None
                    hands.click(decision.point)
                    hands.park()
                    on_event(
                        "click",
                        {"action": step.act, "point": decision.point, "step": name},
                    )
                    if not step.next:
                        return NavResult(True, step.done_code, f"「{step.act}」做完就到这")
                    wanted = step.next
                    entered = {node: now for node in wanted}
                    hit_key = None
        late = _late(flow, wanted, entered, now)
        if late is not None:
            expect = flow[late]
            extra = f"，最后看到 {last_note}" if last_note else ""
            return NavResult(
                False, "timeout", f"停在「{expect.match}」{extra}"
            )
        sleep(period_s)


def _hit(
    flow: Mapping[str, Step], wanted: tuple[str, ...], page: NavPage, decision: Decision
) -> str | None:
    """候选里第一个「画面就是它、而且现在该点」的节点。"""
    for name in wanted:
        step = flow[name]
        if _sees(step, page) and decision.verdict == "click":
            if step.act is None or decision.action == step.act:
                return name
    return None


def _sees(step: Step, page: NavPage) -> bool:
    """找关卡那一步：认不出的画面读到字也算（读字结果由 ``decide`` 判断是不是目标关）。"""
    return step.kind == page.kind or (step.kind == "map" and page.kind == "unknown")


def _late(
    flow: Mapping[str, Step], wanted: tuple[str, ...], entered: dict[str, float], now: float
) -> str | None:
    for name in wanted:
        if now - entered[name] >= flow[name].timeout_s:
            return name
    return None
