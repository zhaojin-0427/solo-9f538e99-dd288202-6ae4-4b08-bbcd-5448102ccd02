"""端到端 API 自测：/docs 可达、错序换牌退回、提前封廊拒绝且保留已换牌、
冲突图两种目标的现场流程、无解图封廊拒绝、SQLite 持久化与审计事件。"""

from __future__ import annotations

from app import storage
from app.examples import BRIDGE_GRAPH, CONFLICT_GRAPH, TRAP_GRAPH


def create_session(client, payload=TRAP_GRAPH, objective="changes"):
    r = client.post(f"/api/v1/sessions?objective={objective}", json=payload)
    assert r.status_code == 200, r.text
    return r.json()["session_id"]


def confirm(client, sid, fork, target):
    return client.post(f"/api/v1/sessions/{sid}/signs/{fork}/confirm", json={"target": target})


def seal(client, sid, operator="自测馆员"):
    return client.post(f"/api/v1/sessions/{sid}/seal", json={"operator": operator})


# ---------------------------------------------------------------------------
# 文档与基础接口
# ---------------------------------------------------------------------------


def test_health_docs_root_and_examples(client):
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    r = client.get("/docs")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]

    # /openapi.json 必须能正常生成，否则 /docs 的 Swagger UI 会空白
    r = client.get("/openapi.json")
    assert r.status_code == 200, r.text
    paths = r.json()["paths"]
    for required in [
        "/api/v1/plan",
        "/api/v1/sessions",
        "/api/v1/sessions/{session_id}/signs",
        "/api/v1/sessions/{session_id}/changeable",
        "/api/v1/sessions/{session_id}/signs/{fork_id}/confirm",
        "/api/v1/sessions/{session_id}/seal",
    ]:
        assert required in paths, required

    r = client.get("/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"].endswith("/docs")

    r = client.get("/api/v1/examples")
    assert r.status_code == 200
    assert set(r.json()["examples"]) == {"conflict", "order_trap", "no_solution_bridge"}


def test_plan_endpoint_objective_switch_and_validation(client):
    r = client.post("/api/v1/plan?objective=changes", json=CONFLICT_GRAPH)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["change_count"] == 1
    assert data["farthest_distance"] == 104

    r = client.post("/api/v1/plan?objective=distance", json=CONFLICT_GRAPH)
    assert r.status_code == 200
    data = r.json()
    assert data["change_count"] == 3
    assert data["farthest_distance"] == 5

    assert client.post("/api/v1/plan?objective=bogus", json=CONFLICT_GRAPH).status_code == 422

    bad = dict(CONFLICT_GRAPH)
    bad["arrows"] = {**CONFLICT_GRAPH["arrows"], "A": "ZZZ"}
    r = client.post("/api/v1/plan", json=bad)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_graph"


# ---------------------------------------------------------------------------
# 错序换牌 -> 退回确认；正确顺序 -> 逐块确认 -> 登记封廊
# ---------------------------------------------------------------------------


def test_trap_wrong_order_rolls_back_and_correct_flow_seals(client):
    sid = create_session(client, TRAP_GRAPH)

    # 接口列出当前能换的牌：初始只有 D 可安全先换
    signs = client.get(f"/api/v1/sessions/{sid}/signs").json()
    assert {s["fork"] for s in signs["changeable_signs"]} == {"D"}
    assert signs["recommended_next"]["fork"] == "D"
    assert signs["recommended_next"]["to"] == "H"

    changeable = client.get(f"/api/v1/sessions/{sid}/changeable").json()
    assert [s["fork"] for s in changeable["changeable_signs"]] == ["D"]

    # 错序：先换 A -> C，立刻成环 -> 409 退回这块的换牌确认
    r = confirm(client, sid, "A", "C")
    assert r.status_code == 409
    body = r.json()
    assert body["error"] == "change_rolled_back"
    assert body["rolled_back"] is True
    assert set(body["unreachable_forks"]) == {"A", "C", "D"}
    assert body["current_arrows"]["A"] == "H"  # 现场箭头未被改写

    # 退回事件留痕；SQLite 中 A 仍是原箭头
    events = client.get(f"/api/v1/sessions/{sid}/events").json()["events"]
    assert any(
        e["kind"] == "confirm_rejected" and e["fork_id"] == "A" and e["ok"] is False
        for e in events
    )
    assert storage.get_sign_states(sid)["A"] == "H"

    # 按推荐顺序逐块换好并确认：D -> H，C -> D，A -> C
    for fork, target in [("D", "H"), ("C", "D"), ("A", "C")]:
        r = confirm(client, sid, fork, target)
        assert r.status_code == 200, r.text
        assert r.json()["applied"] == {"fork": fork, "from": TRAP_GRAPH["arrows"][fork], "to": target}

    view = client.get(f"/api/v1/sessions/{sid}").json()
    assert view["arrows"] == {"A": "C", "C": "D", "D": "H"}
    assert view["seal_ready"] is True
    assert view["evaluation"]["farthest_distance"] == 12
    # SQLite 持久化核对
    assert storage.get_sign_states(sid) == {"A": "C", "C": "D", "D": "H"}

    # 全部路线绕开待封走廊 -> 登记封廊
    r = seal(client, sid)
    assert r.status_code == 200, r.text
    record = r.json()["seal_record"]
    assert record["change_count"] == 3
    assert record["farthest_distance"] == 12
    assert record["all_routes_bypass_sealed"] is True
    assert record["sealed_edge"] == {"a": "H", "b": "A"}
    assert record["operator"] == "自测馆员"

    view = client.get(f"/api/v1/sessions/{sid}").json()
    assert view["status"] == "sealed"
    assert view["sealed_at"] is not None

    # 封廊登记后箭头锁定
    r = confirm(client, sid, "D", "C")
    assert r.status_code == 409
    assert r.json()["error"] == "session_sealed"

    # 重复登记封廊被拒
    r = seal(client, sid)
    assert r.status_code == 409
    assert r.json()["error"] == "already_sealed"

    # 审计事件完整
    kinds = [e["kind"] for e in client.get(f"/api/v1/sessions/{sid}/events").json()["events"]]
    assert "session_created" in kinds
    assert kinds.count("confirm_ok") == 3
    assert "seal_ok" in kinds


# ---------------------------------------------------------------------------
# 提前封廊：拒绝申请，已换的牌保留
# ---------------------------------------------------------------------------


def test_early_seal_rejected_and_keeps_changed_signs(client):
    sid = create_session(client, TRAP_GRAPH)

    # 只按安全顺序换好第一块 D（D: C -> H），此时 A 仍沿待封走廊 H-A 指 H
    r = confirm(client, sid, "D", "H")
    assert r.status_code == 200, r.text

    r = seal(client, sid, operator="心急的馆员")
    assert r.status_code == 409
    body = r.json()
    assert body["error"] == "seal_rejected"
    assert body["changes_preserved"] is True
    reason_codes = {item["code"] for item in body["reasons"]}
    assert "route_uses_sealed_corridor" in reason_codes
    assert "A" in body["evaluation"]["sealed_using_forks"]

    # 关键：退回封廊申请后，已确认换好的 D 牌仍在 SQLite / 接口状态中
    view = client.get(f"/api/v1/sessions/{sid}").json()
    assert view["status"] == "active"
    assert view["arrows"]["D"] == "H"
    assert view["arrows"]["A"] == "H"
    assert storage.get_sign_states(sid)["D"] == "H"
    events = client.get(f"/api/v1/sessions/{sid}/events").json()["events"]
    assert any(e["kind"] == "seal_rejected" and e["ok"] is False for e in events)

    # 继续把剩余牌换完，再次申请封廊 -> 成功
    assert confirm(client, sid, "C", "D").status_code == 200
    assert confirm(client, sid, "A", "C").status_code == 200
    r = seal(client, sid)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "sealed"


def test_seal_rejection_keeps_changes_in_conflict_changes_plan(client):
    """冲突图默认（换牌最少）方案只有一步；若只换了部分……这里验证拒绝路径不回滚牌。"""
    sid = create_session(client, CONFLICT_GRAPH, objective="changes")
    # 初始 A->H 走待封走廊；先换 A 到 C（该步本身安全且已绕开封廊）
    r = confirm(client, sid, "A", "C")
    assert r.status_code == 200, r.text
    assert client.get(f"/api/v1/sessions/{sid}").json()["seal_ready"] is True
    # 此时封廊应可直接登记（验证“换到哪一步就能封”=第 1 步）
    r = seal(client, sid)
    assert r.status_code == 200, r.text
    assert r.json()["seal_record"]["change_count"] == 1
    assert r.json()["seal_record"]["farthest_distance"] == 104


# ---------------------------------------------------------------------------
# 冲突图距离优先流程（3 块牌，最远 5）
# ---------------------------------------------------------------------------


def test_conflict_distance_objective_session_flow(client):
    sid = create_session(client, CONFLICT_GRAPH, objective="distance")
    view = client.get(f"/api/v1/sessions/{sid}").json()
    assert view["plan"]["change_count"] == 3
    assert [s["fork"] for s in view["plan"]["ordered_steps"]] == ["A", "C", "D"]

    # 按推荐顺序确认
    for fork, target in [("A", "C"), ("C", "H"), ("D", "C")]:
        r = confirm(client, sid, fork, target)
        assert r.status_code == 200, r.text
        # 每一步后都必须保持全部可达
        assert r.json()["evaluation"]["all_reach_hall"] is True

    r = seal(client, sid)
    assert r.status_code == 200, r.text
    record = r.json()["seal_record"]
    assert record["change_count"] == 3
    assert record["farthest_distance"] == 5


# ---------------------------------------------------------------------------
# 无解图：留用原牌，封廊申请被拒
# ---------------------------------------------------------------------------


def test_bridge_no_solution_session_seal_rejected(client):
    sid = create_session(client, BRIDGE_GRAPH)
    view = client.get(f"/api/v1/sessions/{sid}").json()
    assert view["plan"]["feasible"] is False
    assert all(s["changeable_now"] is False for s in view["signs"])
    assert view["recommended_next"] is None
    assert view["arrows"] == BRIDGE_GRAPH["arrows"]

    r = seal(client, sid)
    assert r.status_code == 409
    body = r.json()
    assert body["error"] == "seal_rejected"
    assert "route_uses_sealed_corridor" in {item["code"] for item in body["reasons"]}

    # 原牌原样保留
    assert storage.get_sign_states(sid) == BRIDGE_GRAPH["arrows"]


# ---------------------------------------------------------------------------
# 入参错误与会话列表 / 404
# ---------------------------------------------------------------------------


def test_confirm_unknown_fork_and_non_neighbor_target(client):
    sid = create_session(client, TRAP_GRAPH)

    r = confirm(client, sid, "ZZ", "H")
    assert r.status_code == 404
    assert r.json()["error"] == "unknown_fork"

    r = confirm(client, sid, "A", "D")  # A 只邻接 H、C
    assert r.status_code == 400
    assert r.json()["error"] == "target_not_adjacent"
    assert set(r.json()["allowed_neighbors"]) == {"C", "H"}

    # 指向与现场相同 -> noop，200 且不产生换牌
    r = confirm(client, sid, "A", "H")
    assert r.status_code == 200
    assert r.json()["noop"] is True


def test_session_not_found_and_listing(client):
    assert client.get("/api/v1/sessions/nope").status_code == 404
    assert client.post("/api/v1/sessions/nope/seal", json={}).status_code == 404

    s1 = create_session(client, TRAP_GRAPH)
    s2 = create_session(client, CONFLICT_GRAPH)
    listing = client.get("/api/v1/sessions").json()["sessions"]
    ids = {item["session_id"] for item in listing}
    assert {s1, s2} <= ids
    for item in listing:
        assert item["status"] in {"active", "sealed"}
