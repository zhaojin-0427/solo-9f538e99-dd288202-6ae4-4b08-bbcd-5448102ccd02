"""领域引擎自测：重点覆盖“换牌数 vs 步行距离冲突图”、错序换牌、无解留牌。"""

from __future__ import annotations

import copy

import pytest

from app import graph
from app.examples import BRIDGE_GRAPH, CONFLICT_GRAPH, TRAP_GRAPH


def build_spec(payload: dict) -> graph.GraphSpec:
    return graph.build_spec(
        hall=payload["hall"],
        forks=payload["forks"],
        edges=payload["edges"],
        arrows=payload["arrows"],
        sealed_edge=payload["sealed_edge"],
    )


# ---------------------------------------------------------------------------
# 1) 换牌数与最远步行距离冲突的图
# ---------------------------------------------------------------------------


def test_conflict_graph_two_objectives_pick_different_plans():
    spec = build_spec(CONFLICT_GRAPH)

    p_changes = graph.build_plan(spec, "changes")
    p_distance = graph.build_plan(spec, "distance")

    assert p_changes["feasible"] is True
    assert p_distance["feasible"] is True

    # 换牌数最优：只换 A 一块（H -> C），但 B 要走 2+1+1+100=104
    assert p_changes["change_count"] == 1
    assert p_changes["changes"] == [{"fork": "A", "from": "H", "to": "C"}]
    assert p_changes["farthest_distance"] == 104
    assert p_changes["routes"]["B"]["path"] == ["B", "A", "C", "D", "H"]
    assert p_changes["routes"]["B"]["distance"] == 104
    assert [s["fork"] for s in p_changes["ordered_steps"]] == ["A"]
    # 只换 A 这一步后现场就已绕开待封走廊 -> 第 1 步即可封廊
    assert p_changes["seal_ready_after_step"] == 1

    # 距离最优：换 A/C/D 三块，最远只有 B 的 2+1+2=5
    assert p_distance["change_count"] == 3
    assert {c["fork"] for c in p_distance["changes"]} == {"A", "C", "D"}
    assert p_distance["farthest_distance"] == 5
    assert p_distance["routes"]["B"]["distance"] == 5
    assert p_distance["routes"]["A"]["distance"] == 3
    # 距离方案的第 1 步（A 改道）同样已绕开封廊；后两步只为缩短步行
    assert [s["fork"] for s in p_distance["ordered_steps"]] == ["A", "C", "D"]
    assert p_distance["seal_ready_after_step"] == 1

    # 冲突本身：少换牌的方案反而更远
    assert p_changes["change_count"] < p_distance["change_count"]
    assert p_changes["farthest_distance"] > p_distance["farthest_distance"]

    # 对照块里两种口径的最优值一致
    assert p_changes["comparison"]["distance"]["farthest_distance"] == 5
    assert p_changes["comparison"]["changes"]["change_count"] == 1
    assert p_distance["comparison"]["changes"]["change_count"] == 1
    assert p_distance["comparison"]["distance"]["farthest_distance"] == 5


def test_conflict_changes_plan_final_state_actually_bypasses_seal():
    spec = build_spec(CONFLICT_GRAPH)
    plan = graph.build_plan(spec, "changes")
    ev = graph.evaluate(spec, plan["final_arrows"])
    assert ev.all_reach_hall is True
    assert ev.all_avoid_sealed is True
    assert ev.seal_ready is True


# ---------------------------------------------------------------------------
# 2) 错序换牌陷阱：唯一方案必须按 D -> C -> A，先换 A 必成环
# ---------------------------------------------------------------------------


def test_trap_graph_safe_order_and_wrong_first_move():
    spec = build_spec(TRAP_GRAPH)
    plan = graph.build_plan(spec, "changes")

    assert plan["change_count"] == 3
    assert plan["final_arrows"] == {"A": "C", "C": "D", "D": "H"}
    assert [s["fork"] for s in plan["ordered_steps"]] == ["D", "C", "A"]
    assert plan["farthest_distance"] == 12  # A: 1+1+10
    # 前两步后 A 仍沿待封 H-A 指向 H，必须到第 3 步（换 A）才能封廊
    assert plan["seal_ready_after_step"] == 3

    # 推荐顺序的每个前缀状态都必须全部可达展厅
    arrows = dict(spec.arrows)
    for step in plan["ordered_steps"]:
        arrows[step["fork"]] = step["to"]
        ev = graph.evaluate(spec, arrows)
        assert ev.all_reach_hall, f"第 {step['step']} 步后出现不可达：{ev.unreachable_forks()}"

    # 错序：一开始就把 A 换成 C，而 C 仍指向 A -> A/C 环，全部不可达
    wrong_first = dict(spec.arrows)
    wrong_first["A"] = "C"
    ev = graph.evaluate(spec, wrong_first)
    assert ev.all_reach_hall is False
    assert set(ev.unreachable_forks()) == {"A", "C", "D"}
    assert ev.routes["A"].cycle is True


def test_trap_wrong_order_changing_c_first_creates_cycle():
    spec = build_spec(TRAP_GRAPH)
    # 错序：先换 C -> D，而 D 仍保留原箭头 D -> C => C/D 成环
    bad = dict(spec.arrows)
    bad["C"] = "D"
    ev = graph.evaluate(spec, bad)
    assert ev.all_reach_hall is False
    assert {"C", "D"} <= set(ev.unreachable_forks())


# ---------------------------------------------------------------------------
# 3) 无解图：待封走廊是桥，留用原牌
# ---------------------------------------------------------------------------


def test_bridge_graph_has_no_solution_and_keeps_original():
    spec = build_spec(BRIDGE_GRAPH)
    plan = graph.build_plan(spec, "changes")

    assert plan["feasible"] is False
    assert plan["final_arrows"] == BRIDGE_GRAPH["arrows"]
    assert plan["changes"] == []
    assert plan["change_count"] == 0
    assert plan["ordered_steps"] == []
    # 原箭头在封廊前其实都能到展厅（只是走了待封走廊）
    assert plan["evaluation"]["all_reach_hall"] is True
    assert plan["evaluation"]["all_avoid_sealed"] is False
    assert "H-A" in plan["message"] or "不连通" in plan["message"]


# ---------------------------------------------------------------------------
# 4) 输入校验
# ---------------------------------------------------------------------------


def test_arrow_pointing_to_non_neighbor_rejected():
    payload = copy.deepcopy(CONFLICT_GRAPH)
    payload["arrows"]["A"] = "Z"
    with pytest.raises(graph.GraphError):
        build_spec(payload)


def test_sealed_edge_must_be_registered():
    payload = copy.deepcopy(TRAP_GRAPH)
    payload["sealed_edge"] = {"a": "A", "b": "D"}  # 没有 A-D 走廊
    with pytest.raises(graph.GraphError):
        build_spec(payload)


def test_more_than_six_forks_rejected():
    payload = copy.deepcopy(BRIDGE_GRAPH)
    payload["forks"] = [f"F{i}" for i in range(7)]
    payload["edges"] = [{"a": "H", "b": "F0", "length": 1}]
    payload["arrows"] = {f"F{i}": "H" for i in range(7)}
    payload["sealed_edge"] = {"a": "H", "b": "F0"}
    with pytest.raises(graph.GraphError):
        build_spec(payload)


def test_duplicate_corridor_rejected():
    payload = copy.deepcopy(BRIDGE_GRAPH)
    payload["edges"].append({"a": "A", "b": "H", "length": 9})  # 与 H-A 重复
    with pytest.raises(graph.GraphError):
        build_spec(payload)


def test_arrow_keys_must_match_forks():
    payload = copy.deepcopy(BRIDGE_GRAPH)
    del payload["arrows"]["B"]
    with pytest.raises(graph.GraphError):
        build_spec(payload)
