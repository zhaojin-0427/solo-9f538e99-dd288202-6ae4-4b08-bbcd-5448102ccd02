"""HTTP 层并发合并自测（FastAPI TestClient + 真实线程）。

与 tests/test_coordinator.py 的区别：这里经过完整的
FastAPI 路由 → service → coordinator → SQLite/响应序列化链路，
验证需求点名的三件事：
1. 两种口径（changes / distance）同时提交，同图只搜一轮，回包仍是各自原方案；
2. 建单请求等待超时 -> 504 且 SQLite 不建单；迟到方案不替它建单；同图重试成功；
3. 求解报错后可重试；wait_timeout 参数（query/别名/请求头）与 422 校验、
   /openapi.json 文档与 /api/v1/coordinator/stats 可核对。
"""

from __future__ import annotations

import threading
import time

from app import coordinator, graph, storage
from app.examples import CONFLICT_GRAPH, TRAP_GRAPH


def _slow_real_search(calls: dict, delay: float = 0.3):
    real_search = graph.enumerate_candidates

    def slow_search(spec):
        calls["n"] += 1
        time.sleep(delay)  # 强制并发窗口重叠
        return real_search(spec)

    return slow_search


def _post_in_thread(client, url: str, payload: dict, box: dict, key: str) -> threading.Thread:
    def runner() -> None:
        try:
            box[key] = client.post(url, json=payload)
        except BaseException as exc:  # noqa: BLE001
            box[key] = exc

    thread = threading.Thread(target=runner)
    thread.start()
    return thread


# ---------------------------------------------------------------------------
# 1) 两种口径同时提交 /plan：一轮搜索，两份原口径方案
# ---------------------------------------------------------------------------


def test_two_objective_plans_submitted_concurrently_share_one_search(client, monkeypatch):
    calls = {"n": 0}
    monkeypatch.setattr(coordinator, "run_candidate_search", _slow_real_search(calls))

    box: dict = {}
    t1 = _post_in_thread(
        client, "/api/v1/plan?objective=changes&wait_timeout=10", CONFLICT_GRAPH, box, "changes"
    )
    t2 = _post_in_thread(
        client, "/api/v1/plan?objective=distance&wait_timeout=10", CONFLICT_GRAPH, box, "distance"
    )
    t1.join(15)
    t2.join(15)
    assert not t1.is_alive() and not t2.is_alive()

    r_chg = box["changes"]
    r_dist = box["distance"]
    assert not isinstance(r_chg, BaseException), r_chg
    assert not isinstance(r_dist, BaseException), r_dist
    assert r_chg.status_code == 200, r_chg.text
    assert r_dist.status_code == 200, r_dist.text

    p_chg = r_chg.json()
    p_dist = r_dist.json()
    # 每笔仍按所选口径返回原本会得到的方案
    assert (p_chg["change_count"], p_chg["farthest_distance"]) == (1, 104)
    assert (p_dist["change_count"], p_dist["farthest_distance"]) == (3, 5)
    assert p_chg["final_arrows"] != p_dist["final_arrows"]
    # 成功回包的既有字段结构保持不变（comparison 双口径对照仍在）
    assert p_chg["comparison"]["distance"]["farthest_distance"] == 5
    assert p_dist["comparison"]["changes"]["change_count"] == 1

    # 同图只做了一轮候选搜索
    assert calls["n"] == 1
    stats = client.get("/api/v1/coordinator/stats").json()
    assert stats["mode"] == "single_process_coalescing"
    assert stats["stats"]["rounds_started"] == 1
    assert stats["stats"]["search_runs"] == 1
    assert stats["stats"]["joined_waiters"] == 2
    assert len(stats["rounds"]) == 1
    assert stats["rounds"][0]["status"] == "done"
    assert stats["rounds"][0]["candidate_count"] == 3  # 冲突图恰有 3 个可行组合


# ---------------------------------------------------------------------------
# 2) 两种口径同时建单：共享搜索，但各自入库为独立会话
# ---------------------------------------------------------------------------


def test_concurrent_sessions_two_objectives_each_persist_own_order(client, monkeypatch):
    calls = {"n": 0}
    monkeypatch.setattr(coordinator, "run_candidate_search", _slow_real_search(calls))

    box: dict = {}
    t1 = _post_in_thread(
        client, "/api/v1/sessions?objective=changes&wait_timeout=10", CONFLICT_GRAPH, box, "chg"
    )
    t2 = _post_in_thread(
        client, "/api/v1/sessions?objective=distance&wait_timeout=10", CONFLICT_GRAPH, box, "dist"
    )
    t1.join(15)
    t2.join(15)

    r_chg, r_dist = box["chg"], box["dist"]
    assert r_chg.status_code == 200, r_chg.text
    assert r_dist.status_code == 200, r_dist.text

    s_chg = r_chg.json()
    s_dist = r_dist.json()
    sid_chg, sid_dist = s_chg["session_id"], s_dist["session_id"]
    assert sid_chg != sid_dist  # 两笔开单各自建单

    assert s_chg["objective"] == "changes"
    assert s_chg["plan"]["change_count"] == 1
    assert s_chg["plan"]["farthest_distance"] == 104
    assert s_dist["objective"] == "distance"
    assert s_dist["plan"]["change_count"] == 3
    assert s_dist["plan"]["farthest_distance"] == 5

    # SQLite 中两笔会话与各自口径都在
    rows = {row["id"]: row for row in storage.list_session_rows()}
    assert set(rows) >= {sid_chg, sid_dist}
    assert rows[sid_chg]["objective"] == "changes"
    assert rows[sid_dist]["objective"] == "distance"
    assert storage.get_sign_states(sid_chg) == CONFLICT_GRAPH["arrows"]
    assert storage.get_sign_states(sid_dist) == CONFLICT_GRAPH["arrows"]
    # 每个会话各有一条 session_created 事件
    for sid in (sid_chg, sid_dist):
        kinds = [e["kind"] for e in storage.list_events(sid)]
        assert kinds.count("session_created") == 1

    assert calls["n"] == 1  # 搜索合并；入库没有合并


# ---------------------------------------------------------------------------
# 3) 建单等待超时：504、不建单；轮次继续；迟到方案不替它建单；重试接续成功
# ---------------------------------------------------------------------------


def test_session_wait_timeout_creates_nothing_and_retry_attaches_to_late_round(client, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    real_search = graph.enumerate_candidates

    def blocking_search(spec):
        calls["n"] += 1
        started.set()
        assert release.wait(10), "阻塞搜索未被释放"
        return real_search(spec)

    monkeypatch.setattr(coordinator, "run_candidate_search", blocking_search)

    assert len(storage.list_session_rows()) == 0

    # 这笔建单只愿等 50ms，而搜索被我们故意阻塞 -> 超时退回
    r = client.post(
        "/api/v1/sessions?objective=changes&wait_timeout=0.05",
        json=TRAP_GRAPH,
    )
    assert r.status_code == 504, r.text
    body = r.json()
    assert body["error"] == "plan_wait_timeout"
    assert body["retryable"] is True
    assert body["timeout_scope"] == "this_request_only"
    assert body["wait_timeout_seconds"] == 0.05

    # 关键：超时的建单请求没有写入任何会话/牌状态/事件
    assert storage.list_session_rows() == []
    assert client.get("/api/v1/sessions").json()["sessions"] == []

    # 共享轮次仍在跑（超时请求退出后 waiters 归零，但搜索线程未被取消）
    assert started.wait(2)
    stats = client.get("/api/v1/coordinator/stats").json()
    assert stats["stats"]["timeout_waiters"] == 1
    assert len(stats["rounds"]) == 1
    assert stats["rounds"][0]["status"] == "running"
    assert stats["rounds"][0]["waiters"] == 0

    # 放行“迟到的方案”：它只能发布给仍在等待/缓存的轮次，不能替超时请求建单
    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        snap = client.get("/api/v1/coordinator/stats").json()
        trap_rounds = [r for r in snap["rounds"] if r["status"] == "done"]
        if trap_rounds:
            break
        time.sleep(0.02)
    assert len(storage.list_session_rows()) == 0  # 迟到方案落地后仍无订单

    # 同图重试：时限充足 -> 命中已完成轮次缓存，拿到 TRAP 的 changes 方案并建单
    r_retry = client.post(
        "/api/v1/sessions?objective=changes&wait_timeout=5",
        json=TRAP_GRAPH,
    )
    assert r_retry.status_code == 200, r_retry.text
    view = r_retry.json()
    sid = view["session_id"]
    assert view["plan"]["feasible"] is True
    assert view["plan"]["change_count"] == 3
    assert view["plan"]["farthest_distance"] == 12
    assert [s["fork"] for s in view["plan"]["ordered_steps"]] == ["D", "C", "A"]

    # 恰好只有重试这一笔订单；超时请求没有“影子建单”
    rows = storage.list_session_rows()
    assert [row["id"] for row in rows] == [sid]
    events = storage.list_events(sid)
    assert [e["kind"] for e in events].count("session_created") == 1

    # 整个过程同图只开了一轮搜索（重试是缓存接续）
    assert calls["n"] == 1
    stats_after = client.get("/api/v1/coordinator/stats").json()
    assert stats_after["stats"]["search_runs"] == 1
    assert stats_after["stats"]["cache_hits"] >= 1


# ---------------------------------------------------------------------------
# 4) 求解报错 -> 500 且轮次摘除 -> 重试成功（同图不重叠开算、报错可重试）
# ---------------------------------------------------------------------------


def test_plan_search_failure_returns_500_and_retry_starts_fresh_round(client, monkeypatch):
    state = {"n": 0}
    real_search = graph.enumerate_candidates

    def flaky_search(spec):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("solver exploded")
        return real_search(spec)

    monkeypatch.setattr(coordinator, "run_candidate_search", flaky_search)

    r1 = client.post("/api/v1/plan?objective=changes&wait_timeout=5", json=CONFLICT_GRAPH)
    assert r1.status_code == 500
    assert r1.json()["error"] == "plan_search_failed"
    assert r1.json()["retryable"] is True

    stats = client.get("/api/v1/coordinator/stats").json()
    assert stats["stats"]["failed_rounds"] == 1
    assert stats["rounds"] == []  # 失败轮已摘除

    r2 = client.post("/api/v1/plan?objective=distance&wait_timeout=5", json=CONFLICT_GRAPH)
    assert r2.status_code == 200, r2.text
    assert r2.json()["change_count"] == 3
    assert r2.json()["farthest_distance"] == 5
    assert state["n"] == 2  # 重试开了新轮，而不是卡在旧轮上


# ---------------------------------------------------------------------------
# 5) 时限参数：query / 别名 / 请求头都可用；越界 -> 422；OpenAPI 已文档化
# ---------------------------------------------------------------------------


def test_wait_timeout_aliases_validation_and_openapi(client):
    # 合法：query wait_timeout
    r = client.post("/api/v1/plan?wait_timeout=5", json=CONFLICT_GRAPH)
    assert r.status_code == 200, r.text

    # 合法：别名 timeout
    r = client.post("/api/v1/plan?timeout=5", json=CONFLICT_GRAPH)
    assert r.status_code == 200, r.text

    # 合法：请求头
    r = client.post(
        "/api/v1/plan",
        json=CONFLICT_GRAPH,
        headers={"X-Plan-Wait-Timeout": "5"},
    )
    assert r.status_code == 200, r.text

    # 越界 / 非法 -> 422（Pydantic/FastAPI 校验，不进入搜索）
    assert client.post("/api/v1/plan?wait_timeout=-1", json=CONFLICT_GRAPH).status_code == 422
    assert client.post("/api/v1/plan?wait_timeout=1000", json=CONFLICT_GRAPH).status_code == 422
    assert client.post("/api/v1/sessions?timeout=not-a-number", json=CONFLICT_GRAPH).status_code == 422
    assert client.post(
        "/api/v1/plan", json=CONFLICT_GRAPH, headers={"X-Plan-Wait-Timeout": "abc"}
    ).status_code == 422

    # OpenAPI 暴露新端点与时限参数，/docs 可直接填写演示
    schema = client.get("/openapi.json").json()
    assert "/api/v1/coordinator/stats" in schema["paths"]
    for path in ("/api/v1/plan", "/api/v1/sessions"):
        param_names = {p["name"] for p in schema["paths"][path]["post"].get("parameters", [])}
        assert "wait_timeout" in param_names
        assert "timeout" in param_names
        assert "X-Plan-Wait-Timeout" in param_names
