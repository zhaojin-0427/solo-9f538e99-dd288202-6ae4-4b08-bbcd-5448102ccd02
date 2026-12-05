"""展馆封廊指路牌 —— 核心领域引擎（纯标准库，无外部依赖）。

领域模型
--------
* 一个展厅 ``hall``（箭头链路的终点，自身没有箭头）。
* 最多 6 个岔口 ``forks``，每个岔口恰好有一块指路牌、一个箭头，
  箭头只指向一个相邻地点（展厅或另一个岔口）。
* 若干条双向走廊 ``edges``，每条带正长度。
* 一条待封走廊 ``sealed_edge``（必须是已登记走廊之一）。

最终方案要求：把若干岔口的箭头改到别的相邻地点后，
从任一岔口沿箭头都能到达展厅，且任何箭头路线都不经过待封走廊。

由于岔口 ≤ 6、每个箭头的可选目标 ≤ 节点数-1，直接穷举全部箭头组合
（最坏约 6^6 ≈ 4.7 万）即可得到精确最优解，无需启发式。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from itertools import product
from typing import Any, Iterable

MAX_FORKS = 6


class GraphError(ValueError):
    """输入图不合法（语义校验失败）。"""


# ---------------------------------------------------------------------------
# 数据结构与规范化
# ---------------------------------------------------------------------------


def edge_key(a: str, b: str) -> tuple[str, str]:
    """无向走廊的规范化键。"""
    return (a, b) if a <= b else (b, a)


def normalize_length(value: Any) -> int | float:
    """长度尽量保持为整数，便于演示与断言（5.0 -> 5）。"""
    if isinstance(value, bool):
        raise GraphError("走廊长度不能是布尔值")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise GraphError(f"走廊长度必须是正数：{value!r}") from exc
    if not math.isfinite(num) or num <= 0:
        raise GraphError(f"走廊长度必须是正数：{value!r}")
    return int(num) if num.is_integer() else num


@dataclass
class Corridor:
    a: str
    b: str
    length: int | float

    @property
    def key(self) -> tuple[str, str]:
        return edge_key(self.a, self.b)

    def to_dict(self) -> dict[str, Any]:
        return {"a": self.a, "b": self.b, "length": self.length}


@dataclass
class GraphSpec:
    hall: str
    forks: list[str]
    corridors: list[Corridor]
    arrows: dict[str, str]
    sealed: tuple[str, str]
    adj: dict[str, dict[str, int | float]] = field(default_factory=dict)
    sealed_orientation: tuple[str, str] = ("", "")  # 输入时的端点顺序，仅用于回显

    @property
    def nodes(self) -> list[str]:
        return [self.hall, *self.forks]

    @property
    def node_set(self) -> set[str]:
        return set(self.nodes)

    @property
    def sealed_key(self) -> tuple[str, str]:
        return edge_key(*self.sealed)

    def length_between(self, a: str, b: str) -> int | float:
        return self.adj[a][b]

    def to_dict(self) -> dict[str, Any]:
        return {
            "hall": self.hall,
            "forks": list(self.forks),
            "edges": [c.to_dict() for c in self.corridors],
            "arrows": dict(self.arrows),
            "sealed_edge": {"a": self.sealed_orientation[0], "b": self.sealed_orientation[1]},
        }


def build_spec(
    *,
    hall: str,
    forks: Iterable[str],
    edges: Iterable[dict[str, Any] | Corridor],
    arrows: dict[str, str],
    sealed_edge: dict[str, str] | tuple[str, str],
) -> GraphSpec:
    """把原始输入规范化为 :class:`GraphSpec`，并做全部语义校验。"""
    if not isinstance(hall, str) or not hall.strip():
        raise GraphError("展厅编号 hall 不能为空")
    hall = hall.strip()

    fork_list = [f.strip() if isinstance(f, str) else f for f in forks]
    if not 1 <= len(fork_list) <= MAX_FORKS:
        raise GraphError(f"岔口数量必须在 1..{MAX_FORKS} 之间，收到 {len(fork_list)} 个")
    if any(not isinstance(f, str) or not f for f in fork_list):
        raise GraphError("岔口编号必须是非空字符串")
    if len(set(fork_list)) != len(fork_list):
        raise GraphError("岔口编号不能重复")
    if hall in fork_list:
        raise GraphError(f"展厅 {hall!r} 不能同时作为岔口")

    corridors: list[Corridor] = []
    seen_keys: set[tuple[str, str]] = set()
    for raw in edges:
        if isinstance(raw, Corridor):
            corr = raw
        else:
            try:
                a, b, length = raw["a"], raw["b"], raw["length"]
            except (KeyError, TypeError) as exc:
                raise GraphError("每条走廊必须包含 a、b、length 三个字段") from exc
            if not isinstance(a, str) or not a.strip() or not isinstance(b, str) or not b.strip():
                raise GraphError("走廊端点必须是非空字符串")
            corr = Corridor(a.strip(), b.strip(), normalize_length(length))
        if corr.a == corr.b:
            raise GraphError(f"走廊不能是自环：{corr.a}")
        if corr.key in seen_keys:
            raise GraphError(f"重复登记的双向走廊：{corr.a}-{corr.b}")
        seen_keys.add(corr.key)
        corridors.append(corr)
    if not corridors:
        raise GraphError("至少需要一条走廊")

    nodes = {hall, *fork_list}
    adj: dict[str, dict[str, int | float]] = {n: {} for n in nodes}
    for corr in corridors:
        for end in (corr.a, corr.b):
            if end not in nodes:
                raise GraphError(
                    f"走廊 {corr.a}-{corr.b} 的端点 {end!r} 既不是展厅 {hall!r} 也不是已登记岔口"
                )
        if corr.b in adj[corr.a]:
            raise GraphError(f"重复登记的双向走廊：{corr.a}-{corr.b}")
        adj[corr.a][corr.b] = corr.length
        adj[corr.b][corr.a] = corr.length

    if not isinstance(arrows, dict) or not arrows:
        raise GraphError("arrows 必须是每个岔口现有箭头指向的映射")
    if set(arrows.keys()) != set(fork_list):
        missing = sorted(set(fork_list) - set(arrows.keys()))
        extra = sorted(set(arrows.keys()) - set(fork_list))
        raise GraphError(f"arrows 的键必须恰好是全部岔口；缺失={missing}，多余={extra}")
    for f in fork_list:
        target = arrows[f]
        if not isinstance(target, str) or not target:
            raise GraphError(f"岔口 {f} 的箭头指向必须是非空地点编号")
        if target not in adj[f]:
            raise GraphError(
                f"岔口 {f} 的现有箭头指向 {target!r}，但二者之间没有登记走廊"
                f"（相邻地点：{sorted(adj[f])}）"
            )

    if isinstance(sealed_edge, dict):
        try:
            sa, sb = sealed_edge["a"], sealed_edge["b"]
        except KeyError as exc:
            raise GraphError("sealed_edge 必须包含 a、b") from exc
    else:
        sa, sb = sealed_edge
    if not isinstance(sa, str) or not isinstance(sb, str) or not sa or not sb:
        raise GraphError("待封走廊 sealed_edge 的端点必须是非空字符串")
    sealed_orientation = (sa.strip(), sb.strip())
    sealed_key = edge_key(*sealed_orientation)
    if sealed_key not in seen_keys:
        raise GraphError(f"待封走廊 {sealed_orientation[0]}-{sealed_orientation[1]} 不在已登记走廊列表中")

    return GraphSpec(
        hall=hall,
        forks=fork_list,
        corridors=corridors,
        arrows={f: arrows[f] for f in fork_list},
        sealed=sealed_key,  # 规范化后的无向键 (min, max)，用于路线比对
        adj=adj,
        sealed_orientation=sealed_orientation,
    )


# ---------------------------------------------------------------------------
# 箭头路线评估
# ---------------------------------------------------------------------------


@dataclass
class RouteInfo:
    fork: str
    path: list[str]
    distance: int | float
    reach_hall: bool
    cycle: bool
    bad_arrow: bool
    crosses_sealed: bool
    sealed_crossings: list[list[str]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "distance": _json_num(self.distance),
            "reach_hall": self.reach_hall,
            "cycle": self.cycle,
            "bad_arrow": self.bad_arrow,
            "crosses_sealed": self.crosses_sealed,
            "sealed_crossings": self.sealed_crossings,
        }


@dataclass
class Evaluation:
    routes: dict[str, RouteInfo]

    @property
    def all_reach_hall(self) -> bool:
        return all(r.reach_hall for r in self.routes.values())

    @property
    def all_avoid_sealed(self) -> bool:
        return all(not r.crosses_sealed for r in self.routes.values())

    @property
    def seal_ready(self) -> bool:
        return self.all_reach_hall and self.all_avoid_sealed

    @property
    def farthest_distance(self) -> int | float | None:
        reached = [r.distance for r in self.routes.values() if r.reach_hall]
        return max(reached) if reached else None

    def unreachable_forks(self) -> list[str]:
        return [f for f, r in self.routes.items() if not r.reach_hall]

    def sealed_using_forks(self) -> list[str]:
        return [f for f, r in self.routes.items() if r.crosses_sealed]

    def to_dict(self) -> dict[str, Any]:
        farthest = self.farthest_distance
        return {
            "all_reach_hall": self.all_reach_hall,
            "all_avoid_sealed": self.all_avoid_sealed,
            "seal_ready": self.seal_ready,
            "farthest_distance": _json_num(farthest) if farthest is not None else None,
            "unreachable_forks": self.unreachable_forks(),
            "sealed_using_forks": self.sealed_using_forks(),
            "routes": {f: r.to_dict() for f, r in self.routes.items()},
        }


def _json_num(value: int | float | None) -> int | float | None:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def evaluate(spec: GraphSpec, arrows: dict[str, str]) -> Evaluation:
    """沿箭头模拟每个岔口的步行路线。

    箭头图中每个岔口出度恰为 1，展厅是唯一无箭头终点；
    因此一条路线要么到展厅，要么落入环（含指向非法邻接的情况）。
    """
    routes: dict[str, RouteInfo] = {}
    node_budget = len(spec.node_set) + 1

    for fork in spec.forks:
        path = [fork]
        position = {fork: 0}
        current = fork
        distance: int | float = 0
        reach_hall = False
        cycle = False
        bad_arrow = False

        while True:
            nxt = arrows.get(current)
            if nxt is None:
                # 只有展厅（或缺失箭头的异常岔口）会走到这里
                reach_hall = current == spec.hall
                break
            if nxt not in spec.adj.get(current, {}):
                bad_arrow = True
                break
            distance += spec.length_between(current, nxt)

            if nxt == spec.hall:
                path.append(nxt)
                reach_hall = True
                break
            if nxt in position:
                path.append(nxt)
                cycle = True
                break
            position[nxt] = len(path)
            path.append(nxt)
            current = nxt
            if len(path) > node_budget:  # 防御性兜底
                cycle = True
                break

        crossings: list[list[str]] = []
        for i in range(len(path) - 1):
            if edge_key(path[i], path[i + 1]) == spec.sealed_key:
                crossings.append([path[i], path[i + 1]])

        routes[fork] = RouteInfo(
            fork=fork,
            path=path,
            distance=distance,
            reach_hall=reach_hall,
            cycle=cycle,
            bad_arrow=bad_arrow,
            crosses_sealed=bool(crossings),
            sealed_crossings=crossings,
        )

    return Evaluation(routes=routes)


# ---------------------------------------------------------------------------
# 穷举方案 + 安全换牌顺序
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    target: dict[str, str]
    evaluation: Evaluation
    changed: list[str]
    change_count: int
    farthest: int | float
    order: list[str] | None


def _final_choices(spec: GraphSpec) -> dict[str, list[str]]:
    """最终箭头可选目标：相邻地点，但排除待封走廊另一端。"""
    choices: dict[str, list[str]] = {}
    for fork in spec.forks:
        blocked = {
            nb
            for nb in spec.adj[fork]
            if edge_key(fork, nb) == spec.sealed_key
        }
        choices[fork] = [nb for nb in spec.adj[fork] if nb not in blocked]
    return choices


def enumerate_candidates(spec: GraphSpec) -> list[Candidate]:
    """穷举所有满足“绕开待封走廊且全部可达展厅”的最终箭头组合。"""
    choices = _final_choices(spec)
    domains = [choices[f] for f in spec.forks]
    candidates: list[Candidate] = []

    for combo in product(*domains):
        target = dict(zip(spec.forks, combo))
        ev = evaluate(spec, target)
        if not ev.all_reach_hall:
            continue
        changed = [f for f in spec.forks if target[f] != spec.arrows[f]]
        farthest = ev.farthest_distance
        assert farthest is not None
        order = find_permutation_order(spec, target)
        candidates.append(
            Candidate(
                target=target,
                evaluation=ev,
                changed=changed,
                change_count=len(changed),
                farthest=farthest,
                order=order,
            )
        )
    return candidates


def find_permutation_order(spec: GraphSpec, target: dict[str, str]) -> list[str] | None:
    """找一个“每块牌只换一次、直接换到最终指向”的安全顺序。

    按该顺序逐块更换时，每个前缀状态（已换牌用新指向、未换牌保留原指向）
    都必须让所有岔口沿箭头到达展厅（换牌过程中待封走廊尚未登记封闭）。
    岔口最多 6 个，直接 DFS 枚举排列即可。找不到返回 None。
    """
    changed = [f for f in spec.forks if target[f] != spec.arrows[f]]
    if not changed:
        return []

    failed: set[frozenset[str]] = set()

    def dfs(placed: frozenset[str]) -> list[str] | None:
        if placed == frozenset(changed):
            return []
        if placed in failed:
            return None
        for fork in spec.forks:  # 按输入顺序尝试，结果确定、便于演示
            if fork not in changed or fork in placed:
                continue
            arrows = dict(spec.arrows)
            for done in placed:
                arrows[done] = target[done]
            arrows[fork] = target[fork]
            if not evaluate(spec, arrows).all_reach_hall:
                continue
            tail = dfs(placed | {fork})
            if tail is not None:
                return [fork, *tail]
        failed.add(placed)
        return None

    return dfs(frozenset())


def _steps_for(spec: GraphSpec, candidate: Candidate) -> list[dict[str, Any]]:
    if candidate.order is None:
        return []
    return [
        {
            "step": idx + 1,
            "fork": fork,
            "from": spec.arrows[fork],
            "to": candidate.target[fork],
        }
        for idx, fork in enumerate(candidate.order)
    ]


def _candidate_plan(spec: GraphSpec, candidate: Candidate, objective: str) -> dict[str, Any]:
    ev_dict = candidate.evaluation.to_dict()
    steps = _steps_for(spec, candidate)

    # 沿推荐换序模拟每个前缀，找出“最早换到第几步即可登记封廊”：
    # 该前缀下所有路线都可达展厅且不经过待封走廊。
    seal_ready_after_step: int | None = None
    prefix_arrows = dict(spec.arrows)
    if evaluate(spec, prefix_arrows).seal_ready:
        seal_ready_after_step = 0
    for step in steps:
        prefix_arrows[step["fork"]] = step["to"]
        if evaluate(spec, prefix_arrows).seal_ready:
            seal_ready_after_step = step["step"]
            break
    if seal_ready_after_step is None:
        # 候选终态本身满足要求，理论上最后一步后必然就绪（兜底）。
        seal_ready_after_step = len(steps)

    return {
        "objective": objective,
        "feasible": True,
        "change_count": candidate.change_count,
        "farthest_distance": _json_num(candidate.farthest),
        "changes": [
            {"fork": f, "from": spec.arrows[f], "to": candidate.target[f]}
            for f in candidate.changed
        ],
        "final_arrows": {f: candidate.target[f] for f in spec.forks},
        "ordered_steps": steps,
        "executable": candidate.order is not None,
        "seal_ready_after_step": seal_ready_after_step,
        "evaluation": ev_dict,
        "routes": ev_dict["routes"],
    }


def _retained_original_plan(spec: GraphSpec, reason: str) -> dict[str, Any]:
    ev = evaluate(spec, dict(spec.arrows))
    return {
        "objective": "changes",
        "feasible": False,
        "message": reason,
        "change_count": 0,
        "farthest_distance": _json_num(ev.farthest_distance),
        "changes": [],
        "final_arrows": dict(spec.arrows),
        "ordered_steps": [],
        "executable": False,
        "seal_ready_after_step": None,
        "evaluation": ev.to_dict(),
        "routes": ev.to_dict()["routes"],
        "comparison": None,
    }


def build_plan_from_candidates(
    spec: GraphSpec,
    candidates: list[Candidate],
    objective: str = "changes",
) -> dict[str, Any]:
    """基于一轮已穷举的候选集合，按指定口径组装响应。

    并发合并（``app.coordinator``）时，同一张图只做一次
    :func:`enumerate_candidates`，不同 objective 的请求各自调用本函数，
    因此每笔请求拿到的都是“按自己所选口径、原本会得到的方案”
    （排序/兜底规则与 :func:`build_plan` 完全一致）。
    """
    if objective not in ("changes", "distance"):
        raise GraphError(f"未知 objective：{objective!r}（支持 changes / distance）")

    if not candidates:
        return _retained_original_plan(
            spec,
            "穷举全部箭头组合后仍无方案：移除待封走廊后，至少有岔口所在区域与展厅不连通"
            "（或所有改法都形成箭头环）。按规则留用原牌，不能登记封廊。",
        )

    arrow_tuple = lambda c: tuple(c.target[f] for f in spec.forks)  # noqa: E731

    best_changes = min(
        candidates,
        key=lambda c: (c.change_count, c.farthest, arrow_tuple(c)),
    )
    best_distance = min(
        candidates,
        key=lambda c: (c.farthest, c.change_count, arrow_tuple(c)),
    )

    chosen = best_changes if objective == "changes" else best_distance
    plan = _candidate_plan(spec, chosen, objective)
    plan["hall"] = spec.hall
    plan["sealed_edge"] = {
        "a": spec.sealed_orientation[0],
        "b": spec.sealed_orientation[1],
    }
    plan["forks"] = list(spec.forks)
    plan["comparison"] = {
        "changes": _candidate_plan(spec, best_changes, "changes"),
        "distance": _candidate_plan(spec, best_distance, "distance"),
    }
    plan["ranking_note"] = (
        "默认按【换牌数最少】排序，换牌数相同时以【最远步行距离更短】兜底；"
        "传 objective=distance 可改为按【最远步行距离最短】排序，距离相同时以换牌数更少兜底。"
    )
    return plan


def build_plan(spec: GraphSpec, objective: str = "changes") -> dict[str, Any]:
    """计算推荐方案，并同时给出两种排序口径下的最优解用于对照。

    ``objective="changes"``：换牌数最少；换牌数相同时取最远步行距离更短者。
    ``objective="distance"``：最远步行距离最短；距离相同时取换牌数更少者。

    并发场景请走 :mod:`app.coordinator` 合并同一图的
    :func:`enumerate_candidates` 搜索，再用
    :func:`build_plan_from_candidates` 按口径组装。
    """
    candidates = enumerate_candidates(spec)
    return build_plan_from_candidates(spec, candidates, objective)
