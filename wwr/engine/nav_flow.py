"""按节点表跑战斗外的导航（照 MaaFramework 的 Pipeline 结构重写，不用它的代码）。

一个节点 = 认哪个画面 + 认到做什么 + 做完去试哪些节点 + 这一步最多等多久 + 命中后最少等多久。
一次认出就动手，不等第二次；点过的不回退；不补点。
认不出来就原地等，到这一步的超时就停，报停在哪个节点。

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


# 进关：地图点目标关 → 详情点演习 → 到蓝色演习编队就停
ENTER: Mapping[str, Step] = {
    "map": Step("地图上恰好一个目标关", "map", "点目标关", ("detail",), timeout_s=8.0),
    # 详情页淡入时提前一两帧就能认出，立刻点会打在动画上（实机 15:15 那把演习没点中）：
    # 认出后多等 0.3 秒再点，中途认不出/判断变了就重新计时
    "detail": Step("详情页代号、名字、难度、代理全对", "detail", "点演习", ("squad",), 8.0, 0.3),
    "squad": Step("蓝色演习编队", "squad", None, (), 8.0, done_code="on_squad"),
}

# 起跑点：认到哪个画面，从哪个节点起步。表里没有的画面不接（先走到能接的画面）
START: Mapping[str, tuple[str, ...]] = {
    "map": ("map",),
    "detail": ("detail",),
}


def entry_for(page: NavPage) -> tuple[str, ...] | None:
    """从当前画面起跑要走哪些节点；空元组 = 已经在编队；None = 这个画面不接。"""
    if page.kind == "squad":
        return () if page.squad_mode == "practice" else None
    return START.get(page.kind)


def run_flow(
    flow: Mapping[str, Step],
    start: str,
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
    """按节点表走，认到就做；走完返回 ``done_code``，停就返回原因。"""
    wanted: tuple[str, ...] = (start,)
    entered = {name: clock() for name in wanted}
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
                    problem = hands.problem()
                    if problem is not None:
                        return NavResult(False, "not_ready", f"没有{step.act}：{problem}")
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
        if flow[name].kind == page.kind and decision.verdict == "click":
            return name
    return None


def _late(
    flow: Mapping[str, Step], wanted: tuple[str, ...], entered: dict[str, float], now: float
) -> str | None:
    for name in wanted:
        if now - entered[name] >= flow[name].timeout_s:
            return name
    return None
