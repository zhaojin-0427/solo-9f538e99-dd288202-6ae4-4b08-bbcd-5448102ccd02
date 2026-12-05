# 展馆封廊 · 指路牌调度 API

展馆要封闭一条走廊，馆员需要知道：**先换哪块指路牌、按什么顺序换、换到第几步就可以封廊**。
本项目用 FastAPI 实现整套“规划 → 逐块换牌确认（不安全即退回）→ SQLite 留痕 → 全部绕开待封走廊后登记封廊”的流程，并用 Docker Compose 启动、从 `/docs` 交互演示。

---

## 1. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| 接收 1 个展厅、最多 6 个岔口、双向走廊长度、各岔口现有箭头、待封走廊 | `POST /api/v1/plan` 与 `POST /api/v1/sessions`，请求体 `GraphRequest`（`app/models.py`）；岔口数 Pydantic 限制 1..6，语义校验在 `app/graph.py:build_spec` |
| 每个箭头只指一个相邻地点 | 箭头目标必须在该岔口的邻接表中，否则 400 `target_not_adjacent` / `invalid_graph` |
| 换完后任一岔口沿箭头绕开待封走廊到达展厅 | 规划空间直接排除“指向待封走廊另一端”的箭头选择；方案终态再做路线模拟，要求 `all_reach_hall && all_avoid_sealed` |
| 回包列出各牌新指向、换牌数、最远步行距离 | 响应含 `final_arrows`（每块牌的新指向，含未换的牌）、`changes`（仅变动牌 from→to）、`change_count`、`farthest_distance`、每条路线 `routes` |
| 按换牌数最少或最远步行距离最短排序，实现一种并注明 | **两种都实现**，`?objective=changes`（默认，换牌数最少；同数时最远距离更短兜底）与 `?objective=distance`（最远距离最短；同距时换牌更少兜底）；响应 `ranking_note` 与 `comparison` 同时给出两种口径最优解 |
| 找不到方案时留用原牌 | 穷举无可行组合时返回 `feasible:false`、`final_arrows=原箭头`、`change_count=0`，并说明原因（如待封走廊是桥） |
| 接口列出当前能换的牌 | `GET /api/v1/sessions/{id}/signs` 每块牌带 `changeable_now` 与安全预览；另有 `GET /api/v1/sessions/{id}/changeable` 只列当前可换的牌，并给 `recommended_next` |
| 单换一块后有岔口沿新旧箭头到不了展厅，就退回这块的换牌确认 | `POST .../signs/{fork}/confirm` 先模拟换后状态；不可达则返回 **409 `change_rolled_back`**，**不写 SQLite**，现场箭头保持旧值，并记录 `confirm_rejected` 事件 |
| 馆员逐块换好再确认，现场箭头存 SQLite | `sign_states` 表持久化每个岔口的 `current_target`；每次确认落 `events` 审计表；DB 路径 `SIGN_DB_PATH`，Compose 挂载 `./data` |
| 所有现场路线都绕开待封走廊才登记封廊；退回申请时保留已换的牌 | `POST .../seal` 严格校验可达 + 不经过封廊；不满足返回 409 `seal_rejected` 与原因，**不改动任何已确认箭头**；通过后会话置 `sealed` 并写封廊记录，之后换牌/重复封廊均被拒 |
| Docker Compose 启动，从 /docs 演示 | `Dockerfile` + `docker-compose.yml`（端口 8000、SQLite 卷、健康检查）；`http://localhost:8000/docs` |
| 自测冲突图、错序换牌、提前封廊 | `tests/` 19 个用例全部通过；`scripts/demo_flow.py` 对真实 HTTP 服务跑 21 项检查全部通过（见第 6 节） |

---

## 2. 启动

### 方式 A：Docker Compose（交付主路径）

```bash
docker compose up --build
```

启动后：

- 交互文档（演示入口）：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/api/v1/health>
- OpenAPI：<http://localhost:8000/openapi.json>

SQLite 数据库保存在宿主机 `./data/signs.db`（容器内 `/app/data/signs.db`），
容器重建后作业会话、现场箭头与审计事件仍在。停止：`docker compose down`（加 `-v` 不会删宿主机 `./data` 目录里的库文件）。

### 方式 B：本机直接运行（已在交付沙箱验证）

要求 Python 3.11+：

```bash
python3 -m pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或：python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

跑自测：

```bash
python3 -m pip install -r requirements-dev.txt   # pytest、httpx（TestClient）
bash scripts/run_tests.sh                      # 等价 python3 -m pytest tests/ -v
```

对正在运行的服务做端到端演示自检：

```bash
bash scripts/demo.sh                             # 默认 http://127.0.0.1:8000
# 或 python3 scripts/demo_flow.py http://127.0.0.1:8000
```

---

## 3. 从 /docs 演示的推荐路线

1. 打开 <http://localhost:8000/docs>，先调用 `GET /api/v1/examples`，里面有三套现成图（也可直接复制下面的 JSON）。
2. 调 `POST /api/v1/plan?objective=changes`（只规划、不落库）看方案与 `comparison`。
3. 调 `POST /api/v1/sessions` 创建现场作业单（图与初始箭头写入 SQLite），响应里即带推荐换序。
4. 调 `GET /api/v1/sessions/{id}/changeable` 看“当前能换的牌”和 `recommended_next`。
5. 馆员每换好一块牌，调 `POST /api/v1/sessions/{id}/signs/{岔口}/confirm`，body `{"target": "新指向"}`：
   - 换后仍全部可达 → 200，箭头入库；
   - 换后有岔口不可达 → 409 `change_rolled_back`，确认被退回、原牌不动。
6. 全部换完（或当前现场已满足绕开条件）后调 `POST /api/v1/sessions/{id}/seal`：
   - 通过 → 200，返回封廊登记记录（终态箭头、换牌数、最远距离、各路线）；
   - 不满足 → 409 `seal_rejected`，已换的牌全部保留，可继续换牌再申请。
7. 随时 `GET /api/v1/sessions/{id}/events` 查看确认/退回/封廊审计轨迹。

### 内置三套图（`app/examples.py`，与测试共用）

**① `conflict` —— 换牌数与步行距离冲突图（4 岔口）**

```json
{
  "hall": "H",
  "forks": ["A", "B", "C", "D"],
  "edges": [
    {"a": "H", "b": "A", "length": 5},
    {"a": "A", "b": "B", "length": 2},
    {"a": "A", "b": "C", "length": 1},
    {"a": "C", "b": "D", "length": 1},
    {"a": "D", "b": "H", "length": 100},
    {"a": "C", "b": "H", "length": 2}
  ],
  "arrows": {"A": "H", "B": "A", "C": "D", "D": "H"},
  "sealed_edge": {"a": "H", "b": "A"}
}
```

| 口径 | 方案 | 换牌数 | 最远步行距离 |
| --- | --- | --- | --- |
| `changes`（默认） | 只换 `A: H→C`；B 沿 `B→A→C→D→H` | **1** | **104**（B：2+1+1+100） |
| `distance` | `A:H→C`、`C:D→H`、`D:H→C` | 3 | **5**（B：2+1+2） |

少换 2 块牌的方案反而让最远步行多走 99 米——这正是需求要求自测的冲突。

**② `order_trap` —— 错序换牌陷阱（3 岔口）**

链状原图 `H ← A ← C ← D`，待封 `H-A`（长 5），另有 `A-C=1、C-D=1、D-H=10`。
唯一可行终态是 `A→C、C→D、D→H`，三块都要换；安全顺序只有 **D→H、C→D、A→C**。
若一开始就错换 `A→C`，而 C 仍指向 A，`A↔C` 立刻成环、三个岔口全部到不了展厅，确认被退回。

**③ `no_solution_bridge` —— 无解桥图（2 岔口）**

`H-A`（待封，长 3）是 `{A,B}` 区域到展厅的唯一走廊，另有 `A-B=4`。封掉后区域与展厅断开，
穷举无可行方案 → `feasible:false`、留用原牌，封廊登记被拒。

---

## 4. API 一览

| 方法与路径 | 作用 |
| --- | --- |
| `GET /api/v1/health` | 健康检查 + SQLite 连通性 |
| `GET /api/v1/examples` | 三套内置演示图 |
| `POST /api/v1/plan?objective=changes\|distance` | 无状态规划，返回推荐方案 + 两种口径对照 |
| `POST /api/v1/sessions?objective=...` | 创建现场作业会话，图与初始箭头入 SQLite |
| `GET /api/v1/sessions` | 列出全部会话 |
| `GET /api/v1/sessions/{id}` | 会话全貌：当前箭头、实时路线评估、各牌状态、封廊记录 |
| `GET /api/v1/sessions/{id}/signs` | 各牌当前/原/计划指向、`state`、`changeable_now`、安全预览 |
| `GET /api/v1/sessions/{id}/changeable` | **当前能换的牌**（仅 `changeable_now=true`）+ 推荐下一步 |
| `POST /api/v1/sessions/{id}/signs/{fork}/confirm` | 确认一块牌的新指向；不安全则 409 退回 |
| `POST /api/v1/sessions/{id}/seal` | 登记封廊；条件不满足 409 退回且保留已换牌 |
| `GET /api/v1/sessions/{id}/events` | 审计事件流 |

错误体统一为 `{"error": <code>, "message": <中文说明>, ...附加字段}`，常见 code：
`invalid_graph`(400)、`session_not_found`/`unknown_fork`(404)、`target_not_adjacent`(400)、
`change_rolled_back`(409)、`session_sealed`(409)、`seal_rejected`(409)、`already_sealed`(409)。

### 命令行完整走一遍（order_trap）

```bash
# 建会话
SID=$(curl -s -X POST 'http://localhost:8000/api/v1/sessions' \
  -H 'Content-Type: application/json' \
  -d @<(curl -s http://localhost:8000/api/v1/examples | python3 -c 'import json,sys;print(json.dumps(json.load(sys.stdin)["examples"]["order_trap"]))') \
  | python3 -c 'import json,sys;print(json.load(sys.stdin)["session_id"])')

# 看当前能换的牌（初始只有 D）
curl -s "http://localhost:8000/api/v1/sessions/$SID/changeable" | python3 -m json.tool

# 错序：先换 A -> C，预期 409 change_rolled_back
curl -s -X POST "http://localhost:8000/api/v1/sessions/$SID/signs/A/confirm" \
  -H 'Content-Type: application/json' -d '{"target":"C"}' | python3 -m json.tool

# 正确顺序逐块确认
for pair in 'D H' 'C D' 'A C'; do
  set -- $pair
  curl -s -X POST "http://localhost:8000/api/v1/sessions/$SID/signs/$1/confirm" \
    -H 'Content-Type: application/json' -d "{\"target\":\"$2\"}" | python3 -m json.tool
done

# 登记封廊
curl -s -X POST "http://localhost:8000/api/v1/sessions/$SID/seal" \
  -H 'Content-Type: application/json' -d '{"operator":"馆员甲"}' | python3 -m json.tool
```

---

## 5. 算法与关键规则

- **建模**：节点 = 展厅 + 岔口（≤7）；走廊为无向带权边；每个岔口出度恰为 1，展厅为终点。
- **路线评估**（`app/graph.py:evaluate`）：从每个岔口沿箭头确定性行走，带环检测，
  输出路径、步行长度（沿走廊长度求和）、是否到展厅、是否经过待封走廊（按无向边键比对）。
- **精确穷举**：最终箭头在每个岔口的相邻地点中选择，并剔除待封走廊另一端
  （从根上保证终态不可能沿封廊行走）。组合数最坏 `6^6=46656`，毫秒级；
  过滤出“全部可达展厅”的组合，计算 `change_count`（与原箭头不同的牌数）与
  `farthest_distance`（各岔口到展厅路线长度的最大值）。
- **双目标优选**：见第 1 节排序口径；`comparison` 永远同时返回两个口径的最优解，便于核对冲突。
- **安全换序**（`find_permutation_order`）：对需要变动的牌做 DFS 排列搜索，
  要求“每块牌只换一次、直接换到终态指向”的每个前缀状态都全部可达展厅。
  找不到这种顺序时方案仍返回但 `executable=false`（确认接口本身只按换后安全性裁决，不强制顺序）。
  响应字段 `seal_ready_after_step` 沿推荐顺序模拟前缀，给出**最早换到第几步就能登记封廊**
  （例如冲突图的距离最优方案虽要换 3 块，但第 1 步 A 改道后即已绕开封廊，后两步只为缩短步行；
  陷阱图则必须到第 3 步换掉 A 才行）。
- **确认退回**：服务端以 SQLite 中的**当前现场箭头**为基准构造候选状态；
  只有 `all_reach_hall` 才 `UPDATE sign_states`，否则只写一条 `confirm_rejected` 事件并返回 409。
- **封廊门槛**：`all_reach_hall && all_avoid_sealed` 才 `mark_sealed`；
  退回路径不触碰 `sign_states`，所以已换的牌天然保留。

### SQLite 表

- `sessions`：会话 id、目标口径、状态 `active/sealed`、图规格 JSON、方案 JSON、封廊时间与封廊记录。
- `sign_states`：`(session_id, fork_id)` 主键，存 `original_target` 与现场 `current_target`。
- `events`：`session_created / confirm_ok / confirm_noop / confirm_rejected / seal_ok / seal_rejected`，
  含前后指向、是否成功与详情 JSON。

---

## 6. 自测结果

### 自动化测试（`pytest tests/`）

```
19 passed, 2 warnings in ~0.9s
```

| 测试文件 | 覆盖点 |
| --- | --- |
| `tests/test_graph_engine.py`（10 例） | 冲突图双目标数值与冲突性质（1/104 vs 3/5）；终态确实绕开封廊；陷阱图唯一方案与安全顺序 `D→C→A`、错序 `A→C`/`C→D` 成环；桥图无解留原牌；非法箭头目标、未登记封廊、7 岔口、重复走廊、箭头键不匹配等校验 |
| `tests/test_api_workflow.py`（9 例） | `/docs`、`/openapi.json`（10 个路径）、根跳转、示例接口；规划端点口径切换与 422/400；**错序换牌 409 退回且 SQLite 原牌不变 + 事件留痕**；正确顺序三块确认后封廊成功、封后锁定与重复封廊 409；**只换 D 就提前封廊被 409 且 D 牌保留**；冲突图 changes 流程“换 1 步即可封”；冲突图 distance 三步流程；桥图会话封廊被拒；未知岔口 404、非邻接目标 400、同指向 noop；会话列表与 404 |

### 真实 HTTP 端到端（`scripts/demo_flow.py`，对 uvicorn 实跑）

```
演示自检：21/21 项通过
```

实跑输出关键结果（2026-12-05，Python 3.11 + FastAPI 0.165.1 + uvicorn 0.55.0）：

- 冲突图：`changes` → 1 块 / 最远 104 / 步骤 `A:H->C`；`distance` → 3 块 / 最远 5 / 步骤 `A:H->C, C:D->H, D:H->C`。
- 陷阱图：初始当前能换的牌仅 `['D']`；错序 `A->C` → `409 change_rolled_back`，不可达 `['A','C','D']`，现场 `A` 仍为 `H`；按序确认后封廊 200，记录 3 块 / 最远 12。
- 提前封廊：只换 `D->H` 后申请 → `409 seal_rejected`（`route_uses_sealed_corridor`），退回后 `D->H` 保留、会话仍 active。
- 桥图：`feasible=False`、留用 `{A:H,B:A}`、封廊 409。
- SQLite 核对：3 个会话、8 行牌状态、11 条事件；事件统计 `confirm_ok×4、confirm_rejected×1、seal_ok×1、seal_rejected×2、session_created×3`，与脚本场景一致。

> 过程中发现并修复了一个真实缺陷：Pydantic `json_schema_extra` 中使用 dict 形式的 `examples`
> 会使 FastAPI 0.165 的 `/openapi.json` 生成 500（Swagger UI 将无法加载接口）；
> 已改为单数 `example`，并在测试中加入 `/openapi.json` 200 与全部路径存在性断言防回归。

---

## 7. 交付说明

### 做成了什么

1. 一个可直接 `docker compose up --build` 启动的 FastAPI 服务（含 Dockerfile、Compose、健康检查、SQLite 卷）。
2. 完整的精确规划引擎：≤6 岔口全组合穷举、双目标排序（默认换牌数最少，可切距离最短）、
   每牌新指向/换牌数/最远步行距离/逐路线里程、可执行安全换序。
3. 完整现场作业闭环：会话与现场箭头持久化到 SQLite、“当前能换的牌”接口、
   单块确认的安全性闸门与退回、审计事件流、封廊严格登记与退回保留已换牌、封后锁定。
4. 三套教学/自测图、19 个 pytest 用例、零依赖的 21 项 HTTP 演示自检脚本与本文档。

### 测了什么

- 需求点名的三类场景均有自动化 + 真实服务双重验证：
  **换牌数与步行距离冲突图**（断言 1 块/104 与 3 块/5 的目标分化）、
  **错序换牌**（陷阱图错序 409 退回、原牌入库不变、正确顺序成功）、
  **提前封廊**（未绕开时 409、已换牌保留、补齐后成功）。
- 额外覆盖无解桥图留牌、输入校验、OpenAPI/文档可用性、SQLite 落库与事件统计、封后锁定。
- 所有测试在交付沙箱本机 Python 3.11 实际运行通过；并以 uvicorn 真实 HTTP 服务跑通 `scripts/demo_flow.py` 21/21。

### 待补项 / 已知限制

1. **本交付沙箱没有 Docker 守护进程（也无 podman/nerdctl），未能在此实际执行 `docker compose build/up`**；
   Compose YAML 结构与 Dockerfile 已静态校验，容器启动命令与本地实跑的 uvicorn 完全一致，
   依赖版本在 `requirements.txt` 中按本机验证版本固定。请在有 Docker 的环境执行
   `docker compose up --build` 做最终确认（预期 `http://localhost:8000/docs` 可用）。
2. 认证/多馆员权限与并发锁未做（当前为单馆演示规模，SQLite 写锁 + 短连接足够；
   生产化可加 token、角色与操作人审计）。
3. 步行距离目前严格按箭头路线的走廊长度求和；若后续要按“实际最短步行路径”而非“指路牌引导路径”
   计量，需要另加最短路口径（当前需求语境是沿箭头走，二者一致）。
4. 规划为穷举法，岔口上限 6 是需求硬约束；若未来放开规模，需改为图搜索/整数规划。
5. 尚未创建 git 提交（按约定仅在用户要求时提交）；全部交付物在工作区未提交状态，可直接核对。

---

## 8. 目录结构

```
/workspace
├── Dockerfile                 # python:3.11-slim + uvicorn + 健康检查
├── docker-compose.yml         # 8000 端口、SIGN_DB_PATH、./data 卷
├── requirements.txt           # 运行依赖（按自测版本固定）
├── requirements-dev.txt       # pytest + httpx
├── .dockerignore / .gitignore
├── README.md                  # 本文档（含交付报告）
├── app/
│   ├── main.py                # FastAPI 路由与异常处理
│   ├── models.py              # Pydantic 请求模型（/docs 示例）
│   ├── graph.py               # 图校验、路线评估、穷举规划、双目标、安全换序
│   ├── storage.py             # SQLite 表与读写
│   ├── service.py             # 会话/确认退回/封廊登记业务用例
│   └── examples.py            # 三套演示图（测试与 /examples 共用）
├── tests/                     # 19 个 pytest 用例
├── scripts/
│   ├── demo_flow.py           # 真实 HTTP 端到端演示自检（21 项）
│   ├── demo.sh                # 包装 demo_flow.py
│   └── run_tests.sh           # 运行 pytest
└── data/                      # 挂载给容器的 SQLite 目录（仅 .gitkeep，库文件不入库）
```
