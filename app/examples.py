"""演示与自测共用的标准图。

三个图都在“展厅 + 至多 6 个岔口”的约束内：

* CONFLICT_GRAPH  —— 换牌数最优与最远步行距离最优互相冲突的图；
* TRAP_GRAPH      —— 链式翻转图，错序先换会立刻形成箭头环；
* BRIDGE_GRAPH    —— 待封走廊是唯一通道（桥），无可行方案，只能留用原牌。
"""

from __future__ import annotations

CONFLICT_GRAPH: dict = {
    "hall": "H",
    "forks": ["A", "B", "C", "D"],
    "edges": [
        {"a": "H", "b": "A", "length": 5},    # 待封走廊（长 5）
        {"a": "A", "b": "B", "length": 2},
        {"a": "A", "b": "C", "length": 1},
        {"a": "C", "b": "D", "length": 1},
        {"a": "D", "b": "H", "length": 100},  # 长绕路
        {"a": "C", "b": "H", "length": 2},    # 近路
    ],
    # 原箭头：A 正沿待封走廊 H-A 指向展厅；B 跟着 A；C->D->H 走长绕路。
    "arrows": {"A": "H", "B": "A", "C": "D", "D": "H"},
    "sealed_edge": {"a": "H", "b": "A"},
}
# 预期：
#   objective=changes  -> 只换 A: H->C（1 块），但 B 的最远步行 = 2+1+1+100 = 104
#   objective=distance -> A:H->C, C:D->H, D:H->C（3 块），最远 = B: 2+1+2 = 5

TRAP_GRAPH: dict = {
    "hall": "H",
    "forks": ["A", "C", "D"],
    "edges": [
        {"a": "H", "b": "A", "length": 5},   # 待封走廊
        {"a": "A", "b": "C", "length": 1},
        {"a": "C", "b": "D", "length": 1},
        {"a": "D", "b": "H", "length": 10},
    ],
    # 原箭头是一条链 H <- A <- C <- D，A 直接使用待封走廊。
    "arrows": {"A": "H", "C": "A", "D": "C"},
    "sealed_edge": {"a": "H", "b": "A"},
}
# 唯一可行终态：A->C, C->D, D->H（三块都要换）。
# 安全顺序只能是 D -> C -> A（先换最靠近新出口的 D）；
# 若先换 A: A->C 而 C 仍指 A，A/C 立刻成环，确认必须被退回。

BRIDGE_GRAPH: dict = {
    "hall": "H",
    "forks": ["A", "B"],
    "edges": [
        {"a": "H", "b": "A", "length": 3},  # 待封走廊，也是 A/B 区域到展厅的唯一通道
        {"a": "A", "b": "B", "length": 4},
    ],
    "arrows": {"A": "H", "B": "A"},
    "sealed_edge": {"a": "H", "b": "A"},
}
# 封掉 H-A 后 {A,B} 与 H 彻底断开：不存在合规方案，接口应返回 feasible=false
# 并留用原牌；登记封廊应被拒绝且已换牌（若有）保留。

EXAMPLES: dict[str, dict] = {
    "conflict": CONFLICT_GRAPH,
    "order_trap": TRAP_GRAPH,
    "no_solution_bridge": BRIDGE_GRAPH,
}
