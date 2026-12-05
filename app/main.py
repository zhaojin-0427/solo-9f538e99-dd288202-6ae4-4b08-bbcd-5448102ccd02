"""FastAPI 应用入口。

启动（本地）：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
启动（Compose）：
    docker compose up --build
然后打开 http://localhost:8000/docs 交互式演示。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse, RedirectResponse

from . import examples, service, storage
from .models import ConfirmChangeIn, GraphRequest, SealRequestIn


@asynccontextmanager
async def lifespan(app: FastAPI):
    storage.init_db()
    yield


app = FastAPI(
    title="展馆封廊 · 指路牌调度 API",
    version="1.0.0",
    description=(
        "输入 1 个展厅、最多 6 个岔口、双向走廊长度、各岔口现有箭头与待封走廊；\n"
        "计算换牌方案（默认换牌数最少，可切换最远步行距离最短），\n"
        "并支持馆员逐块换牌确认（不安全即退回）、SQLite 现场箭头持久化、\n"
        "以及“全部路线绕开待封走廊”后才登记封廊的作业流程。\n\n"
        "从 **/docs** 开始：先调 `GET /api/v1/examples` 取示例，"
        "再 `POST /api/v1/sessions` 建作业单，按 `GET .../signs` 的 "
        "`changeable_now` / `recommended_next` 逐块 `confirm`，最后 `seal`。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(service.ApiError)
async def api_error_handler(request, exc: service.ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "message": exc.message, **exc.extra},
    )


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs", status_code=307)


@app.get("/api/v1/health", tags=["基础"], summary="健康检查（含 SQLite 连通性）")
def health() -> dict[str, Any]:
    db_ok = False
    try:
        db_ok = storage.ping()
    except Exception:  # noqa: BLE001
        db_ok = False
    return {"status": "ok" if db_ok else "degraded", "database": "ok" if db_ok else "error"}


@app.get(
    "/api/v1/examples",
    tags=["基础"],
    summary="获取三套内置演示图（冲突图 / 错序陷阱图 / 无解桥图）",
)
def get_examples() -> dict[str, Any]:
    return {
        "description": (
            "conflict：换牌数最优(1块/最远104)与步行距离最优(3块/最远5)冲突；"
            "order_trap：安全换序只能 D→C→A，先换 A 会成环被退回；"
            "no_solution_bridge：待封走廊是唯一通道，无方案、留用原牌。"
        ),
        "examples": examples.EXAMPLES,
    }


# ---------------------------------------------------------------------------
# 无状态规划
# ---------------------------------------------------------------------------


@app.post(
    "/api/v1/plan",
    tags=["规划"],
    summary="计算换牌方案（不落库）",
    description=(
        "穷举全部合法箭头组合并返回推荐方案、两种排序口径的对照、"
        "每块牌的新指向、换牌数、最远步行距离与可执行的安全换序。"
        "无解时 feasible=false 并留用原牌。"
    ),
)
def create_plan(
    req: GraphRequest,
    objective: Literal["changes", "distance"] = Query(
        default="changes",
        description="changes=换牌数最少（默认，同数取距离短）；distance=最远步行距离最短（同距取换牌少）",
    ),
) -> dict[str, Any]:
    spec = service.spec_from_request(req)
    return service.graph.build_plan(spec, objective)


# ---------------------------------------------------------------------------
# 作业会话（SQLite 现场流程）
# ---------------------------------------------------------------------------


@app.post(
    "/api/v1/sessions",
    tags=["现场作业"],
    summary="创建封廊换牌作业会话（图与现场箭头写入 SQLite）",
)
def create_session(
    req: GraphRequest,
    objective: Literal["changes", "distance"] = Query(default="changes"),
) -> dict[str, Any]:
    return service.create_session(req, objective)


@app.get("/api/v1/sessions", tags=["现场作业"], summary="列出全部作业会话")
def list_sessions() -> dict[str, Any]:
    return {"sessions": service.list_sessions()}


@app.get("/api/v1/sessions/{session_id}", tags=["现场作业"], summary="查看会话全貌（当前箭头/评估/方案）")
def get_session(session_id: str) -> dict[str, Any]:
    return service.get_session(session_id)


@app.get(
    "/api/v1/sessions/{session_id}/signs",
    tags=["现场作业"],
    summary="列出各岔口的牌：当前指向、方案新指向、此刻能否换",
)
def list_signs(session_id: str) -> dict[str, Any]:
    view = service.get_session(session_id)
    return {
        "session_id": session_id,
        "status": view["status"],
        "seal_ready": view["seal_ready"],
        "recommended_next": view["recommended_next"],
        "changeable_signs": view["changeable_signs"],
        "signs": view["signs"],
    }


@app.get(
    "/api/v1/sessions/{session_id}/changeable",
    tags=["现场作业"],
    summary="接口列出【当前能换的牌】（只返回 changeable_now=true 的牌）",
)
def list_changeable(session_id: str) -> dict[str, Any]:
    view = service.get_session(session_id)
    return {
        "session_id": session_id,
        "status": view["status"],
        "recommended_next": view["recommended_next"],
        "changeable_signs": [
            {
                "fork": s["fork"],
                "current_target": s["current_target"],
                "planned_target": s["planned_target"],
                "direction": s["direction"],
                "planned_direction": s["planned_direction"],
                "plan_step": s["plan_step"],
                "allowed_neighbors": s["allowed_neighbors"],
            }
            for s in view["signs"]
            if s["changeable_now"]
        ],
    }


@app.post(
    "/api/v1/sessions/{session_id}/signs/{fork_id}/confirm",
    tags=["现场作业"],
    summary="馆员换好一块牌后确认；若换后有岔口到不了展厅则退回本次确认",
)
def confirm_sign(session_id: str, fork_id: str, body: ConfirmChangeIn) -> dict[str, Any]:
    return service.confirm_change(session_id, fork_id, body.target)


@app.post(
    "/api/v1/sessions/{session_id}/seal",
    tags=["封廊登记"],
    summary="登记封廊：所有现场路线绕开待封走廊且可达展厅才受理；退回时保留已换牌",
)
def register_seal(session_id: str, body: SealRequestIn | None = None) -> dict[str, Any]:
    return service.register_seal(
        session_id,
        operator=body.operator if body else None,
        note=body.note if body else None,
    )


@app.get(
    "/api/v1/sessions/{session_id}/events",
    tags=["现场作业"],
    summary="查看换牌确认/退回/封廊登记的审计事件（SQLite）",
)
def list_events(session_id: str) -> dict[str, Any]:
    return {"session_id": session_id, "events": service.list_events(session_id)}
