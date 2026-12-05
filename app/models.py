"""FastAPI 请求/响应模型（OpenAPI 文档用）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .examples import TRAP_GRAPH


class CorridorIn(BaseModel):
    a: str = Field(min_length=1, max_length=64, description="走廊一端的地点编号")
    b: str = Field(min_length=1, max_length=64, description="走廊另一端的地点编号")
    length: float = Field(gt=0, description="双向走廊长度（任意正数，单位如米）")


class SealedEdgeIn(BaseModel):
    a: str = Field(min_length=1, max_length=64)
    b: str = Field(min_length=1, max_length=64)


class GraphRequest(BaseModel):
    # 单数 example 会被 Swagger UI 用作请求体默认示例；
    # 更多示例可通过 GET /api/v1/examples 获取。
    model_config = ConfigDict(json_schema_extra={"example": TRAP_GRAPH})

    hall: str = Field(min_length=1, max_length=64, description="唯一展厅的地点编号")
    forks: list[str] = Field(
        min_length=1, max_length=6, description="岔口编号列表，最多 6 个；每个岔口一块箭头牌"
    )
    edges: list[CorridorIn] = Field(min_length=1, description="全部双向走廊及其长度")
    arrows: dict[str, str] = Field(
        description="各岔口【现有】箭头指向的相邻地点，键必须恰好是 forks"
    )
    sealed_edge: SealedEdgeIn = Field(description="待封走廊，必须是 edges 中登记过的走廊")


class ConfirmChangeIn(BaseModel):
    target: str = Field(
        min_length=1, max_length=64, description="馆员实际换好后，这块牌新指向的相邻地点编号"
    )


class SealRequestIn(BaseModel):
    operator: str | None = Field(default=None, description="登记封廊的馆员/操作人（审计用）")
    note: str | None = Field(default=None, description="备注")


class ApiErrorBody(BaseModel):
    error: str
    message: str
    extra: dict[str, Any] = Field(default_factory=dict)


Objective = Literal["changes", "distance"]
