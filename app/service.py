"""馆员现场作业流程的服务层：把图引擎与 SQLite 串成业务用例。

关键业务规则（与需求逐条对应）
------------------------------
1. 创建作业会话时落库图规格、推荐方案与全部岔口的【现场箭头】。
2. ``list_signs`` 对每块牌给出 ``changeable_now``：
   若此刻把该牌直接换成方案中的新指向，模拟后的箭头图仍让所有岔口
   到达展厅，则它“当前能换”；否则不能换（错序时通常会形成环）。
3. ``confirm_change`` 只在【换后状态】仍满足“所有岔口沿新旧箭头到达展厅”
   时才写入 SQLite；否则返回 409 并退回本次确认，现场箭头保持原样。
4. ``register_seal`` 只有在当前现场箭头的所有路线都到展厅且都不经过
   待封走廊时才登记封廊；否则退回封廊申请，**已确认换好的牌全部保留**。
"""

from __future__ import annotations

import json
from typing import Any

from . import coordinator, graph, storage
from .models import GraphRequest


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra


# ---------------------------------------------------------------------------
# 构造 / 读取会话
# ---------------------------------------------------------------------------


def spec_from_request(req: GraphRequest) -> graph.GraphSpec:
    try:
        return graph.build_spec(
            hall=req.hall,
            forks=req.forks,
            edges=[e.model_dump() for e in req.edges],
            arrows=dict(req.arrows),
            sealed_edge={"a": req.sealed_edge.a, "b": req.sealed_edge.b},
        )
    except graph.GraphError as exc:
        raise ApiError(400, "invalid_graph", f"图数据校验失败：{exc}") from exc


def plan_for_spec(
    spec: graph.GraphSpec,
    objective: str,
    wait_timeout: float | None = None,
) -> dict[str, Any]:
    """对已校验的图执行合并搜索并按口径组装方案。

    超时/求解失败在此翻译成统一的 :class:`ApiError`；超时路径不会写任何库，
    因此 ``POST /sessions`` 调用本函数超时后绝不会替该请求建单。
    """
    try:
        candidates = coordinator.coordinator.get_candidates(spec, wait_timeout)
    except coordinator.PlanWaitTimeout as exc:
        raise ApiError(
            504,
            "plan_wait_timeout",
            f"同图换牌候选搜索在 {exc.timeout:g} 秒等待时限内未完成，本笔请求已按超时退回；"
            "共享搜索轮次仍在继续，同图的其他请求不受影响，稍后重试可直接接续本轮结果。",
            wait_timeout_seconds=exc.timeout,
            graph_key=exc.key[:16],
            retryable=True,
            timeout_scope="this_request_only",
        ) from exc
    except coordinator.PlanSearchFailed as exc:
        raise ApiError(
            500,
            "plan_search_failed",
            f"同图换牌候选搜索求解失败：{exc.cause}；该轮已结束并摘除，同图请求现在可以重新开算。",
            graph_key=exc.key[:16],
            retryable=True,
        ) from exc

    try:
        return graph.build_plan_from_candidates(spec, candidates, objective)
    except graph.GraphError as exc:  # 正常由 FastAPI Literal 拦截，这里兜底
        raise ApiError(400, "invalid_objective", f"排序口径无效：{exc}") from exc


def plan_from_request(
    req: GraphRequest,
    objective: str,
    wait_timeout: float | None = None,
) -> dict[str, Any]:
    """规划用例：校验请求体后走合并搜索（``POST /api/v1/plan`` 使用）。"""
    return plan_for_spec(spec_from_request(req), objective, wait_timeout)


def create_session(
    req: GraphRequest,
    objective: str,
    wait_timeout: float | None = None,
) -> dict[str, Any]:
    # 先拿到本口径方案（可能在等待时限上超时并在此抛出，此时尚未触碰 SQLite），
    # 成功后才生成会话并各自入库 —— 合并搜索只共享候选，不共享开单。
    spec = spec_from_request(req)
    plan = plan_for_spec(spec, objective, wait_timeout)
    sid = storage.new_session_id()
    storage.create_session(
        session_id=sid,
        objective=objective,
        spec_dict=spec.to_dict(),
        plan=plan,
    )
    return get_session(sid)


def coordinator_stats() -> dict[str, Any]:
    """同图搜索合并的运行状态与计数（供 /api/v1/coordinator/stats 核对）。"""
    return coordinator.coordinator.stats_snapshot()


def _load_session(session_id: str) -> tuple[Any, graph.GraphSpec, dict[str, Any]]:
    row = storage.get_session_row(session_id)
    if row is None:
        raise ApiError(404, "session_not_found", f"作业会话 {session_id} 不存在")
    spec_dict = json.loads(row["spec_json"])
    plan = json.loads(row["plan_json"])
    spec = graph.build_spec(
        hall=spec_dict["hall"],
        forks=spec_dict["forks"],
        edges=spec_dict["edges"],
        arrows=spec_dict["arrows"],
        sealed_edge=spec_dict["sealed_edge"],
    )
    return row, spec, plan


def _sign_views(
    spec: graph.GraphSpec,
    plan: dict[str, Any],
    current: dict[str, str],
    sealed: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    feasible = bool(plan.get("feasible"))
    final_arrows = plan.get("final_arrows", dict(spec.arrows))
    steps_by_fork = {s["fork"]: s for s in plan.get("ordered_steps", [])}

    signs: list[dict[str, Any]] = []
    for fork in spec.forks:
        original = spec.arrows[fork]
        now_target = current[fork]
        planned = final_arrows[fork]

        # 预检：此刻把这块牌换成“方案终态指向”后是否仍全部可达展厅。
        candidate = dict(current)
        candidate[fork] = planned
        preview = graph.evaluate(spec, candidate)
        changeable = (
            not sealed
            and feasible
            and now_target != planned
            and preview.all_reach_hall
        )

        if sealed:
            state = "locked_sealed"
        elif now_target == planned and planned != original:
            state = "done"
        elif now_target != original:
            state = "changed_deviated"  # 换过但不是方案终态（可能是中间值/自由调整）
        else:
            state = "pending"

        step = steps_by_fork.get(fork)
        signs.append(
            {
                "fork": fork,
                "current_target": now_target,
                "original_target": original,
                "planned_target": planned,
                "direction": f"{fork} → {now_target}",
                "planned_direction": f"{fork} → {planned}",
                "state": state,
                "changeable_now": changeable,
                "safety_preview": preview.to_dict(),
                "plan_step": step,
                "allowed_neighbors": sorted(spec.adj[fork].keys()),
            }
        )

    recommended_next: dict[str, Any] | None = None
    for step in plan.get("ordered_steps", []):
        fork = step["fork"]
        if current.get(fork) != step["to"]:
            recommended_next = dict(step)
            # 附上该步此刻是否安全
            rec = next((s for s in signs if s["fork"] == fork), None)
            if rec is not None:
                recommended_next["changeable_now"] = rec["changeable_now"]
            break

    return signs, recommended_next


def get_session(session_id: str) -> dict[str, Any]:
    row, spec, plan = _load_session(session_id)
    current = storage.get_sign_states(session_id)
    evaluation = graph.evaluate(spec, current)
    sealed = row["status"] == "sealed"
    signs, recommended_next = _sign_views(spec, plan, current, sealed)

    seal_record = None
    if row["seal_record_json"]:
        seal_record = json.loads(row["seal_record_json"])

    return {
        "session_id": session_id,
        "status": row["status"],
        "objective": row["objective"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "sealed_at": row["sealed_at"],
        "hall": spec.hall,
        "sealed_edge": {"a": spec.sealed_orientation[0], "b": spec.sealed_orientation[1]},
        "spec": spec.to_dict(),
        "plan": plan,
        "arrows": current,
        "evaluation": evaluation.to_dict(),
        "seal_ready": evaluation.seal_ready,
        "signs": signs,
        "changeable_signs": [s for s in signs if s["changeable_now"]],
        "recommended_next": recommended_next,
        "seal_record": seal_record,
    }


def list_sessions() -> list[dict[str, Any]]:
    result = []
    for row in storage.list_session_rows():
        result.append(
            {
                "session_id": row["id"],
                "status": row["status"],
                "objective": row["objective"],
                "hall": row["hall"],
                "sealed_edge": {"a": row["sealed_a"], "b": row["sealed_b"]},
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "sealed_at": row["sealed_at"],
            }
        )
    return result


def list_events(session_id: str) -> list[dict[str, Any]]:
    _load_session(session_id)  # 404 校验
    return storage.list_events(session_id)


# ---------------------------------------------------------------------------
# 逐块换牌 + 确认（含退回）
# ---------------------------------------------------------------------------


def confirm_change(session_id: str, fork: str, target: str) -> dict[str, Any]:
    row, spec, plan = _load_session(session_id)
    if row["status"] == "sealed":
        raise ApiError(
            409,
            "session_sealed",
            "封廊已登记，现场箭头已锁定，不能再换牌。",
        )

    if fork not in spec.forks:
        raise ApiError(
            404,
            "unknown_fork",
            f"岔口 {fork!r} 不在本会话的岔口列表 {spec.forks} 中。",
            allowed_forks=spec.forks,
        )
    if target not in spec.adj[fork]:
        raise ApiError(
            400,
            "target_not_adjacent",
            f"箭头只能指向相邻地点；{fork} 的相邻地点为 {sorted(spec.adj[fork])}，"
            f"不能指向 {target!r}。",
            fork=fork,
            requested_target=target,
            allowed_neighbors=sorted(spec.adj[fork].keys()),
        )

    current = storage.get_sign_states(session_id)
    old_target = current[fork]

    if target == old_target:
        storage.add_event(
            session_id,
            "confirm_noop",
            ok=True,
            fork_id=fork,
            from_target=old_target,
            to_target=target,
            detail={"reason": "target_equals_current"},
        )
        view = get_session(session_id)
        view["applied"] = None
        view["noop"] = True
        view["message"] = f"{fork} 的现场箭头已经指向 {target}，无需换牌。"
        return view

    candidate = dict(current)
    candidate[fork] = target
    preview = graph.evaluate(spec, candidate)

    if not preview.all_reach_hall:
        # 核心退回规则：不写库 = 这块牌的换牌确认被退回，现场箭头维持旧值。
        storage.add_event(
            session_id,
            "confirm_rejected",
            ok=False,
            fork_id=fork,
            from_target=old_target,
            to_target=target,
            detail={
                "unreachable_forks": preview.unreachable_forks(),
                "evaluation": preview.to_dict(),
            },
        )
        raise ApiError(
            409,
            "change_rolled_back",
            f"单换 {fork} 这块牌为 {target} 后，岔口 {preview.unreachable_forks()} "
            f"沿现场新旧箭头走不到展厅；本次换牌确认已退回，{fork} 的箭头保持 "
            f"{old_target}，请把牌换回后按推荐顺序操作。",
            fork=fork,
            requested_target=target,
            rolled_back=True,
            current_arrows=current,
            unreachable_forks=preview.unreachable_forks(),
            evaluation=preview.to_dict(),
        )

    storage.update_sign_target(session_id, fork, target)
    storage.add_event(
        session_id,
        "confirm_ok",
        ok=True,
        fork_id=fork,
        from_target=old_target,
        to_target=target,
        detail={"farthest_distance": preview.farthest_distance},
    )

    view = get_session(session_id)
    view["applied"] = {"fork": fork, "from": old_target, "to": target}
    view["noop"] = False
    view["message"] = (
        f"{fork} 的箭头已确认改为 {target}；当前所有岔口均可沿箭头到达展厅。"
    )
    return view


# ---------------------------------------------------------------------------
# 登记封廊（严格前置条件；退回申请但保留已换牌）
# ---------------------------------------------------------------------------


def register_seal(session_id: str, operator: str | None, note: str | None) -> dict[str, Any]:
    row, spec, _plan = _load_session(session_id)
    if row["status"] == "sealed":
        existing = json.loads(row["seal_record_json"] or "{}")
        raise ApiError(
            409,
            "already_sealed",
            f"会话 {session_id} 已登记封廊（{row['sealed_at']}），不能重复登记。",
            seal_record=existing,
        )

    current = storage.get_sign_states(session_id)
    evaluation = graph.evaluate(spec, current)
    original = storage.get_original_arrows(session_id)

    reasons: list[dict[str, Any]] = []
    if not evaluation.all_reach_hall:
        reasons.append(
            {
                "code": "unreachable_forks",
                "message": f"以下岔口沿当前箭头到不了展厅：{evaluation.unreachable_forks()}",
                "forks": evaluation.unreachable_forks(),
            }
        )
    if not evaluation.all_avoid_sealed:
        bad = []
        for fork in evaluation.sealed_using_forks():
            info = evaluation.routes[fork]
            bad.append(
                {
                    "fork": fork,
                    "crossings": info.sealed_crossings,
                    "path": info.path,
                }
            )
        reasons.append(
            {
                "code": "route_uses_sealed_corridor",
                "message": (
                    "仍有现场箭头路线经过待封走廊 "
                    f"{spec.sealed_orientation[0]}-{spec.sealed_orientation[1]}："
                    + "；".join(
                        f"{item['fork']} 经过 {item['crossings']}" for item in bad
                    )
                ),
                "routes": bad,
            }
        )

    if reasons:
        # 退回封廊申请：不改动任何 sign_states —— 已逐块换好并确认的牌全部保留。
        storage.add_event(
            session_id,
            "seal_rejected",
            ok=False,
            detail={"reasons": reasons, "arrows": current, "evaluation": evaluation.to_dict()},
        )
        raise ApiError(
            409,
            "seal_rejected",
            "封廊登记被退回：所有现场路线必须绕开待封走廊且都能到达展厅。"
            "已确认更换的指路牌全部保留，可继续换牌后再次申请。",
            reasons=reasons,
            arrows=current,
            evaluation=evaluation.to_dict(),
            changes_preserved=True,
        )

    changed_signs = [
        {"fork": f, "from": original[f], "to": current[f]}
        for f in spec.forks
        if current[f] != original[f]
    ]
    record = {
        "session_id": session_id,
        "registered_at": storage._now(),  # noqa: SLF001 - 同包内复用时间格式
        "operator": operator,
        "note": note,
        "sealed_edge": {"a": spec.sealed_orientation[0], "b": spec.sealed_orientation[1]},
        "hall": spec.hall,
        "final_arrows": dict(current),
        "changed_signs": changed_signs,
        "change_count": len(changed_signs),
        "farthest_distance": evaluation.farthest_distance,
        "routes": evaluation.to_dict()["routes"],
        "all_routes_bypass_sealed": True,
    }
    storage.mark_sealed(session_id, record)
    storage.add_event(
        session_id,
        "seal_ok",
        ok=True,
        detail={
            "sealed_edge": record["sealed_edge"],
            "change_count": record["change_count"],
            "farthest_distance": record["farthest_distance"],
            "operator": operator,
        },
    )
    view = get_session(session_id)
    view["seal_record"] = record
    view["message"] = "所有现场路线均绕开待封走廊并到达展厅，封廊已登记。"
    return view
