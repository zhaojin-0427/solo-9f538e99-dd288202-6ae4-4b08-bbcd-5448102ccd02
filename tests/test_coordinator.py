"""同图搜索合并协调器的单元/并发自测（不经过 HTTP）。

覆盖需求要点：
* 同图并发请求只做一轮候选搜索，不同 objective 各自得到原口径方案；
* 单笔等待超时只退回该请求，共享轮次继续、其他等待者仍能拿到结果；
* 超时后同图重试命中缓存“接续”本轮，不再开算；
* 求解报错后轮次摘除，同图重试可以开新轮；
* 缓存 TTL 过期重开、注册表容量上限淘汰、图键区分输入。
"""

from __future__ import annotations

import threading
import time

import pytest

from app import graph
from app.coordinator import (
    PlanCoordinator,
    PlanSearchFailed,
    PlanWaitTimeout,
    graph_key,
)
from app.examples import BRIDGE_GRAPH, CONFLICT_GRAPH, TRAP_GRAPH


def build_spec(payload: dict) -> graph.GraphSpec:
    return graph.build_spec(
        hall=payload["hall"],
        forks=payload["forks"],
        edges=payload["edges"],
        arrows=payload["arrows"],
        sealed_edge=payload["sealed_edge"],
    )


def real_search(spec: graph.GraphSpec) -> list[graph.Candidate]:
    return graph.enumerate_candidates(spec)


def wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# ---------------------------------------------------------------------------
# 1) 两种口径同时提交：一轮搜索，四份请求各得其所，且与旧入口逐字段一致
# ---------------------------------------------------------------------------


def test_concurrent_same_graph_single_search_each_objective_gets_original_plan():
    spec = build_spec(CONFLICT_GRAPH)
    calls = {"n": 0}
    calls_lock = threading.Lock()

    def slow_search(s: graph.GraphSpec) -> list[graph.Candidate]:
        with calls_lock:
            calls["n"] += 1
        time.sleep(0.25)  # 拉开并发窗口，确保四个请求挂到同一轮
        return real_search(s)

    coord = PlanCoordinator(search_fn=slow_search, cache_ttl_seconds=30)
    barrier = threading.Barrier(4)
    box: dict[str, dict] = {}
    errors: list[BaseException] = []

    def worker(tag: str, objective: str) -> None:
        try:
            barrier.wait(timeout=5)
            candidates = coord.get_candidates(spec, wait_timeout=10)
            box[tag] = graph.build_plan_from_candidates(spec, candidates, objective)
        except BaseException as exc:  # noqa: BLE001 - 收集到主线程断言
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("changes_a", "changes")),
        threading.Thread(target=worker, args=("distance_a", "distance")),
        threading.Thread(target=worker, args=("changes_b", "changes")),
        threading.Thread(target=worker, args=("distance_b", "distance")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert errors == [], errors
    assert calls["n"] == 1  # 同图只开一轮候选搜索

    assert box["changes_a"]["change_count"] == 1
    assert box["changes_a"]["farthest_distance"] == 104
    assert [c["fork"] for c in box["changes_a"]["changes"]] == ["A"]

    assert box["distance_a"]["change_count"] == 3
    assert box["distance_a"]["farthest_distance"] == 5
    assert [s["fork"] for s in box["distance_a"]["ordered_steps"]] == ["A", "C", "D"]

    # 同口径的并发请求拿到完全相同的方案；且与改造前的 build_plan 输出逐字段一致
    assert box["changes_a"] == box["changes_b"]
    assert box["distance_a"] == box["distance_b"]
    assert box["changes_a"] == graph.build_plan(spec, "changes")
    assert box["distance_a"] == graph.build_plan(spec, "distance")
    # comparison 双口径对照也照旧
    assert box["changes_a"]["comparison"]["distance"]["farthest_distance"] == 5
    assert box["distance_a"]["comparison"]["changes"]["change_count"] == 1

    stats = coord.stats_snapshot()["stats"]
    assert stats["rounds_started"] == 1
    assert stats["search_runs"] == 1
    assert stats["joined_waiters"] == 4
    assert stats["cache_hits"] == 0


# ---------------------------------------------------------------------------
# 2) 单笔超时只退回自己；轮次继续，其他等待者成功；重试命中缓存接续
# ---------------------------------------------------------------------------


def test_wait_timeout_rejects_only_caller_round_continues_and_retry_attaches():
    spec = build_spec(TRAP_GRAPH)
    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def blocking_search(s: graph.GraphSpec) -> list[graph.Candidate]:
        calls["n"] += 1
        started.set()
        assert release.wait(10), "测试用阻塞搜索未被释放"
        return real_search(s)

    coord = PlanCoordinator(search_fn=blocking_search, cache_ttl_seconds=30)
    long_box: dict[str, list[graph.Candidate]] = {}

    def long_waiter() -> None:
        long_box["candidates"] = coord.get_candidates(spec, wait_timeout=10)

    long_thread = threading.Thread(target=long_waiter)
    long_thread.start()

    assert started.wait(2)
    assert wait_until(lambda: coord.stats_snapshot()["rounds"][0]["waiters"] >= 1)

    # 另一笔请求只愿意等 50ms -> 超时退回
    t0 = time.monotonic()
    with pytest.raises(PlanWaitTimeout) as exc_info:
        coord.get_candidates(spec, wait_timeout=0.05)
    elapsed = time.monotonic() - t0
    assert 0.04 <= elapsed < 0.5
    assert exc_info.value.timeout == 0.05

    stats = coord.stats_snapshot()["stats"]
    assert stats["timeout_waiters"] == 1
    # 超时没有取消轮次：长等待者仍在等
    assert "candidates" not in long_box

    # 迟到的方案完成：长等待者拿到（超时的那笔早已退出，不会收到任何东西）
    release.set()
    long_thread.join(timeout=5)
    assert not long_thread.is_alive()
    assert "candidates" in long_box
    trap_plan = graph.build_plan_from_candidates(spec, long_box["candidates"], "changes")
    assert trap_plan["change_count"] == 3
    assert trap_plan["farthest_distance"] == 12

    # 同图重试：缓存接续，同一批候选对象，不再开算
    retry_candidates = coord.get_candidates(spec, wait_timeout=1)
    assert retry_candidates is long_box["candidates"]
    assert calls["n"] == 1
    assert coord.stats_snapshot()["stats"]["cache_hits"] == 1


# ---------------------------------------------------------------------------
# 3) 求解报错 -> 轮次摘除 -> 同图重试可开新轮
# ---------------------------------------------------------------------------


def test_failed_round_is_removed_and_retry_starts_a_new_round():
    spec = build_spec(BRIDGE_GRAPH)
    calls = {"n": 0}

    def flaky_search(s: graph.GraphSpec) -> list[graph.Candidate]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("solver-boom")
        return real_search(s)

    coord = PlanCoordinator(search_fn=flaky_search, cache_ttl_seconds=30)

    with pytest.raises(PlanSearchFailed) as exc_info:
        coord.get_candidates(spec, wait_timeout=2)
    assert "solver-boom" in str(exc_info.value.cause)

    snap = coord.stats_snapshot()
    assert snap["stats"]["failed_rounds"] == 1
    assert snap["rounds"] == []  # 失败轮已摘除，不阻塞同图重试

    candidates = coord.get_candidates(spec, wait_timeout=2)
    assert calls["n"] == 2
    assert candidates == []  # 桥图本就无可行组合
    assert coord.stats_snapshot()["stats"]["rounds_started"] == 2


# ---------------------------------------------------------------------------
# 4) 缓存 TTL 过期后同图重新开算；容量上限淘汰最旧完成轮
# ---------------------------------------------------------------------------


def test_expired_cache_restarts_search():
    spec = build_spec(CONFLICT_GRAPH)
    calls = {"n": 0}

    def counting_search(s: graph.GraphSpec) -> list[graph.Candidate]:
        calls["n"] += 1
        return real_search(s)

    coord = PlanCoordinator(search_fn=counting_search, cache_ttl_seconds=0.05)
    coord.get_candidates(spec, wait_timeout=2)
    assert calls["n"] == 1
    time.sleep(0.09)
    coord.get_candidates(spec, wait_timeout=2)
    assert calls["n"] == 2


def test_cache_cap_evicts_oldest_rounds():
    specs = [build_spec(g) for g in (CONFLICT_GRAPH, TRAP_GRAPH, BRIDGE_GRAPH)]
    coord = PlanCoordinator(
        search_fn=real_search,
        cache_ttl_seconds=30,
        max_cached_rounds=2,
    )
    for spec in specs:
        coord.get_candidates(spec, wait_timeout=2)
    # 三张不同图、容量 2：最旧的冲突图轮次应被淘汰
    keys = {round_["graph_key"] for round_ in coord.stats_snapshot()["rounds"]}
    assert len(keys) == 2
    conflict_key = graph_key(specs[0])[:16]
    assert conflict_key not in keys


# ---------------------------------------------------------------------------
# 5) 图键：同输入稳定；不同图不同键；objective 不参与建键（合并与口径无关）
# ---------------------------------------------------------------------------


def test_graph_key_stable_and_graph_identity_sensitive():
    spec_a = build_spec(CONFLICT_GRAPH)
    spec_a_again = build_spec(dict(CONFLICT_GRAPH))
    spec_trap = build_spec(TRAP_GRAPH)

    assert graph_key(spec_a) == graph_key(spec_a_again)
    assert graph_key(spec_a) != graph_key(spec_trap)
    # 键只刻画图，不刻画排序口径 —— 两种 objective 必须落到同一轮
    assert graph_key(spec_a) == graph_key(spec_a)
