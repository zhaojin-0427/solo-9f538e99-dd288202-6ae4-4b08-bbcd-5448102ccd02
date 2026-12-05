# 展馆封廊 · 指路牌调度 API

展馆要封闭一条走廊，馆员需要知道：**先换哪块指路牌、按什么顺序换、换到第几步就可以封廊**。
本项目用 FastAPI 实现整套“规划 → 逐块换牌确认（不安全即退回）→ SQLite 留痕 → 全部绕开待封走廊后登记封廊”的流程，并用 Docker Compose 启动、从 `/docs` 交互演示。

---

## 1. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| 接收 1 个展厅、最多 6 个岔口、双向走廊长度、各岔口现有箭头、待封走廊 | `POST /api/v1/plan` 与 `POST /api/v1/sessions`，请求体 `GraphRequest`（`app/models.py`）；岔口数 Pydantic 限制 1..6，语义校验在 `app/graph.py:build_spec` |
| **同图并发只搜一轮、口径各自排序、超时只退本笔、重试可接续**（本次优化） | 新增 `app/coordinator.py`：单进程按规范化图键做 single-flight 合并，同图并发请求共享一轮 `enumerate_candidates`，各请求再按自己的 `objective` 组装**与旧实现逐字段一致**的方案；`wait_timeout`（或 `timeout` / `X-Plan-Wait-Timeout`）限定等待，超时 **504 `plan_wait_timeout`** 且会话请求**不写 SQLite**；成功轮结果缓存 300s 供同图重试接续；求解失败摘轮、可重试；`GET /api/v1/coordinator/stats` 可核对轮次/搜索/超时/缓存计数。详见第 5.5 节 |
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
| 自测冲突图、错序换牌、提前封廊，以及**双口径同时提交 / 建单超时 / 重试** | `tests/` **30 个用例全部通过**（原 19 + 并发合并 11）；`scripts/demo_flow.py` 对真实 HTTP 服务跑 21 项检查全部通过；`scripts/demo_concurrency.py` 对真实 uvicorn 跑 **30 项并发合并检查全部通过**（见第 6 节） |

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

并发合并专项自检（自动以 `PLAN_SEARCH_DELAY_SECONDS=1.2` 在 8011 端口起一个
带确定性慢搜索缝隙的服务，跑完自动关服；需要能 `python3 -m uvicorn` 的环境）：

```bash
bash scripts/run_concurrency_demo.sh              # 等价于对 http://127.0.0.1:8011 跑 30 项检查
# 也可以对任意已启动的服务直接跑（注意：内置图是毫秒级，超时场景建议配合慢缝隙）：
python3 scripts/demo_concurrency.py http://127.0.0.1:8000
```

在 Docker Compose 下要稳定复现“超时/重试”，可给 Compose 传入慢缝隙环境变量
（默认 `0`，不影响正常速度）：

```bash
PLAN_SEARCH_DELAY_SECONDS=1.2 docker compose up --build
# 然后另开终端：python3 scripts/demo_concurrency.py http://127.0.0.1:8000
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
8. 体验本次的同图合并与超时（两个馆员同一张图）：
   - 在 Swagger UI 里对 `POST /api/v1/plan` 或 `POST /api/v1/sessions` 填写
     query 参数 `wait_timeout`（秒，可选；也支持别名 `timeout` 或请求头
     `X-Plan-Wait-Timeout`，范围 0..600）。不传 = 一直等到本轮搜索完成，行为同旧版。
   - 用两个浏览器标签同时发 `objective=changes` 与 `objective=distance` 的同图请求，
     再调 `GET /api/v1/coordinator/stats`，可看到 `rounds_started=1 / search_runs=1 /
     joined_waiters=2`，而两笔响应分别是 1 块/104 与 3 块/5。
   - 把 `wait_timeout` 设得远小于搜索耗时（或用
     `PLAN_SEARCH_DELAY_SECONDS=1.2` 启动）可稳定看到
     `504 plan_wait_timeout`：该笔会话不会入库；稍后用相同图重试会命中缓存接续。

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
| `GET /api/v1/coordinator/stats` | **新增**：单进程同图搜索合并状态与计数（轮次/搜索次数/挂接等待者/缓存命中/超时/失败/各轮状态） |
| `POST /api/v1/plan?objective=changes\|distance&wait_timeout=秒` | 无状态规划，返回推荐方案 + 两种口径对照；同图并发合并为一轮搜索，`wait_timeout` 限时等待 |
| `POST /api/v1/sessions?objective=...&wait_timeout=秒` | 创建现场作业会话，图与初始箭头入 SQLite；共享搜索但每笔各自入库；超时 504 且不建单 |
| `GET /api/v1/sessions` | 列出全部会话 |
| `GET /api/v1/sessions/{id}` | 会话全貌：当前箭头、实时路线评估、各牌状态、封廊记录 |
| `GET /api/v1/sessions/{id}/signs` | 各牌当前/原/计划指向、`state`、`changeable_now`、安全预览 |
| `GET /api/v1/sessions/{id}/changeable` | **当前能换的牌**（仅 `changeable_now=true`）+ 推荐下一步 |
| `POST /api/v1/sessions/{id}/signs/{fork}/confirm` | 确认一块牌的新指向；不安全则 409 退回 |
| `POST /api/v1/sessions/{id}/seal` | 登记封廊；条件不满足 409 退回且保留已换牌 |
| `GET /api/v1/sessions/{id}/events` | 审计事件流 |

错误体统一为 `{"error": <code>, "message": <中文说明>, ...附加字段}`，常见 code：
`invalid_graph`(400)、`invalid_objective`(400)、`session_not_found`/`unknown_fork`(404)、
`target_not_adjacent`(400)、`change_rolled_back`(409)、`session_sealed`(409)、`seal_rejected`(409)、
`already_sealed`(409)、**`plan_wait_timeout`(504，`retryable=true`，仅本请求退回)**、
**`plan_search_failed`(500，`retryable=true`，轮次已摘除可重试)**。
`wait_timeout` 不是数字或超出 0..600 时由 FastAPI 直接返回 422。

### 并发合并与超时的命令行演示（冲突图双口径）

```bash
# 先从 /examples 取出两张图存成请求体文件
curl -s http://localhost:8000/api/v1/examples | python3 -c '
import json, sys
ex = json.load(sys.stdin)["examples"]
open("conflict.json", "w", encoding="utf-8").write(json.dumps(ex["conflict"], ensure_ascii=False))
open("order_trap.json", "w", encoding="utf-8").write(json.dumps(ex["order_trap"], ensure_ascii=False))'

# 两个馆员同一张图、两种口径同时提交（正常毫秒级图也会合并；可用
# PLAN_SEARCH_DELAY_SECONDS=1.2 启动服务放大并发窗口）
curl -s 'http://localhost:8000/api/v1/plan?objective=changes&wait_timeout=10' \
  -H 'Content-Type: application/json' -d @conflict.json &
curl -s 'http://localhost:8000/api/v1/plan?objective=distance&wait_timeout=10' \
  -H 'Content-Type: application/json' -d @conflict.json &
wait
curl -s http://localhost:8000/api/v1/coordinator/stats | python3 -m json.tool
# 期望 stats: rounds_started=1, search_runs=1, joined_waiters=2

# 只给 0.3s 时限（配合慢缝隙可稳定复现）：504 plan_wait_timeout，且不建会话
curl -s -w '\nHTTP %{http_code}\n' \
  -X POST 'http://localhost:8000/api/v1/sessions?wait_timeout=0.3' \
  -H 'Content-Type: application/json' -d @order_trap.json
# 稍候用相同图重试（时限给足）-> 200，缓存接续本轮，正常建单
curl -s -X POST 'http://localhost:8000/api/v1/sessions?wait_timeout=10' \
  -H 'Content-Type: application/json' -d @order_trap.json | python3 -m json.tool
```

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

### 同图并发搜索合并（本次优化，`app/coordinator.py`）

两位馆员对同一张图分别按“步行距离”和“少换牌”开单，旧实现会把
`enumerate_candidates`（穷举组合 + 每个可行解的安全换序 DFS；稠密 6 岔口图
实测约 1.5s）重复跑两遍。优化后的链路：

1. **图键**：`graph_key(spec) = sha256(紧凑 JSON(spec.to_dict(), sort_keys=True))`。
   字典键顺序不影响键，但 `forks/edges` 列表顺序与密封边端点方向保留——它们参与
   确定性平局排序与换序枚举；因此“输入相同”按规范化后完全一致判定，语义相同但
   顺序不同的图各自成轮（正确，只是少一次合并）。**键里不含 objective**，
   因为候选集合与排序口径无关。
2. **单飞一轮**：进程内单例 `PlanCoordinator` 维护 `key -> Round` 注册表；
   首个请求建 `Round` 并启动一个守护工作线程执行
   `graph.enumerate_candidates`，同图并发请求在 `Round.condition` 上挂接等待。
   注册表的“检查-建轮-注册”在同一把锁内完成，**同图不可能重叠开算**。
3. **口径各自排序**：一轮产出的是共享的 `list[Candidate]`；每个请求回到
   `graph.build_plan_from_candidates(spec, candidates, objective)` 按自己的口径
   选最优并组装（含 `comparison` 双口径对照）。该函数是从原 `build_plan`
   原样抽出的，并发测试断言共享候选组装结果与旧入口 `build_plan` **逐字段相等**。
4. **各自入库**：`POST /sessions` 只有在拿到本口径方案后才生成 sid 并
   `storage.create_session`；合并的是搜索，不是开单——两笔并发建单得到两个会话。
5. **等待时限**：`wait_timeout`（秒，`0..600`，query；别名 `timeout`；
   请求头 `X-Plan-Wait-Timeout`；优先级 query `wait_timeout` > query `timeout` > header；
   不传 = 无限等待，等同旧行为）。超时只让该请求收到
   `504 plan_wait_timeout`（响应带 `retryable`、`wait_timeout_seconds`、`graph_key`），
   等待者计数递减后退出；**会话路径在写库之前等待，所以超时绝不产生订单**，
   迟到的方案只发布给轮次/缓存，不能替超时请求建单；其他等待者照常被唤醒拿到结果。
6. **无人等待后的策略（需求二选一，本实现选“继续 + 缓存接续”）**：工作线程不取消
   （Python 无法安全强杀 CPU 线程，且搜索规模被 ≤6 岔口、≤21 条合法走廊封顶）；
   轮次成功后结果保留在注册表，TTL `PLAN_CACHE_TTL_SECONDS`（默认 300s）内的
   同图请求（含超时后的重试）直接缓存命中、不再开算；注册表容量
   `PLAN_CACHE_MAX_ROUNDS`（默认 64）按完成时间淘汰最旧轮。
7. **报错可重试**：搜索抛异常时轮次置 `failed`、唤醒所有等待者（HTTP 500
   `plan_search_failed`），并在注册表锁内用身份比对摘除该轮；之后同图请求会
   启动全新一轮（不会卡在失败轮上）。
8. **可观测**：`GET /api/v1/coordinator/stats` 返回
   `rounds_started / search_runs / joined_waiters / cache_hits / timeout_waiters /
   failed_rounds` 与每轮 `key 前缀、状态、等待者数、年龄、候选数`。
9. **测试/演示缝隙**：`PLAN_SEARCH_DELAY_SECONDS`（默认 0）让每轮搜索开算前
   sleep 指定秒数，用于稳定复现并发重叠与超时；Compose 已透传该变量。
10. **作用域**：仅单进程内合并。Compose 的 uvicorn 为单 worker（Dockerfile CMD
    未开 `--workers`）；多 worker/多副本需跨进程协调（见第 7 节待补项）。

---

## 6. 自测结果

### 自动化测试（`pytest tests/`）

```
30 passed, 2 warnings in ~2.0s
```

| 测试文件 | 覆盖点 |
| --- | --- |
| `tests/test_graph_engine.py`（10 例） | 冲突图双目标数值与冲突性质（1/104 vs 3/5）；终态确实绕开封廊；陷阱图唯一方案与安全顺序 `D→C→A`、错序 `A→C`/`C→D` 成环；桥图无解留原牌；非法箭头目标、未登记封廊、7 岔口、重复走廊、箭头键不匹配等校验 |
| `tests/test_api_workflow.py`（9 例） | `/docs`、`/openapi.json`（现 11 个路径）、根跳转、示例接口；规划端点口径切换与 422/400；**错序换牌 409 退回且 SQLite 原牌不变 + 事件留痕**；正确顺序三块确认后封廊成功、封后锁定与重复封廊 409；**只换 D 就提前封廊被 409 且 D 牌保留**；冲突图 changes 流程“换 1 步即可封”；冲突图 distance 三步流程；桥图会话封廊被拒；未知岔口 404、非邻接目标 400、同指向 noop；会话列表与 404 |
| `tests/test_coordinator.py`（6 例，**本次新增**） | 4 线程同图并发只搜 1 轮且四笔方案与旧 `build_plan` 逐字段相等；单笔 `wait_timeout` 超时只退自己、长等待者仍拿到结果、重试命中同一批候选缓存；求解报错摘轮后重试开新轮；TTL 过期重开；缓存容量上限淘汰；图键稳定性与口径无关 |
| `tests/test_concurrency_api.py`（5 例，**本次新增**） | TestClient 真实线程下两种口径同时 `/plan` 共享一轮且 1/104 vs 3/5 不变；两种口径同时 `/sessions` 共享搜索但各自入库、objective/牌状态/事件正确；**建单 504 后 SQLite 0 行、迟到方案不建单、放行后长等待建单成功、重试只新增 1 笔且 `search_runs=1`**；搜索 500 `plan_search_failed` 后重试 200；`wait_timeout/timeout/请求头` 与 422 校验、OpenAPI 文档化、stats 端点计数 |

> 运行方式不变：`bash scripts/run_tests.sh`（或 `python3 -m pytest tests/ -v`）。
> `tests/conftest.py` 现在每个用例前重置协调器单例，保证计数/注册表隔离。

### 真实 HTTP 端到端（`scripts/demo_flow.py`，对 uvicorn 实跑）

```
演示自检：21/21 项通过
```

实跑输出关键结果（2026-12-05，Python 3.11.2 + FastAPI 0.165.1 + uvicorn 0.55.0，
依赖版本与 `requirements.txt` 固定一致）：

- 冲突图：`changes` → 1 块 / 最远 104 / 步骤 `A:H->C`；`distance` → 3 块 / 最远 5 / 步骤 `A:H->C, C:D->H, D:H->C`。
- 陷阱图：初始当前能换的牌仅 `['D']`；错序 `A->C` → `409 change_rolled_back`，不可达 `['A','C','D']`，现场 `A` 仍为 `H`；按序确认后封廊 200，记录 3 块 / 最远 12。
- 提前封廊：只换 `D->H` 后申请 → `409 seal_rejected`（`route_uses_sealed_corridor`），退回后 `D->H` 保留、会话仍 active。
- 桥图：`feasible=False`、留用 `{A:H,B:A}`、封廊 409。
- SQLite 核对：3 个会话、8 行牌状态、11 条事件；事件统计 `confirm_ok×4、confirm_rejected×1、seal_ok×1、seal_rejected×2、session_created×3`，与脚本场景一致。
- 本次优化后用同一套脚本对新代码重跑：**仍为 21/21 通过**，证明原有请求与成功回包格式不变。

### 并发合并专项真实 HTTP 自检（`scripts/demo_concurrency.py` + `scripts/run_concurrency_demo.sh`）

启动方式：`PY=<venv-python> bash scripts/run_concurrency_demo.sh`
（脚本以 `PLAN_SEARCH_DELAY_SECONDS=1.2`、独立库 `data/concurrency_check.db`、
端口 8011 起 uvicorn，跑完自动关服；本次实跑结果）：

```
并发合并自检：30/30 项通过
最终协调器计数：{'rounds_started': 3, 'search_runs': 3, 'joined_waiters': 8,
                'cache_hits': 1, 'timeout_waiters': 2, 'failed_rounds': 0}
```

三个场景的实测关键计数（与需求逐条对应）：

- **场景 A 两种口径同时提交**：4 个并发请求（`/plan` changes/distance +
  `/sessions` changes/distance，同一冲突图）1.22s 内全部 200；
  响应分别为 1 块/104 与 3 块/5；两个建单生成不同 `session_id` 且会话数 +2；
  stats 增量 `rounds_started=1, search_runs=1, joined_waiters=4`
  （即“只做一轮候选搜索，排序口径不同，开单各自入库”）。
- **场景 B 建单超时与重试**：先放 1 笔 `wait_timeout=15` 的 TRAP 建单挂接轮次，
  再发 `wait_timeout=0.3` 的同图建单 → **0.30s 返回 `504 plan_wait_timeout`**；
  超时后会话数不变（**未建单**）；长等待者在慢搜索完成后 200 建单（3 块/12）；
  随后同图重试 200、缓存接续、生成另一个会话；最终会话数恰为场景前 +2
  （超时者 0 笔，**迟到方案没有替它建单**）。stats 增量
  `rounds_started=1, search_runs=1, joined_waiters=2, timeout_waiters=1, cache_hits=1`；
  两笔 TRAP 会话各只有 1 条 `session_created` 事件。
- **场景 C `/plan` 超时/重试**：桥图 `wait_timeout=0.3` → 504；重试（时限 10s，
  此时轮次仍在跑则直接挂接）→ 200 且仍 `feasible=false`、留用原牌；
  桥图同样只开 1 轮搜索。

另对实跑服务核对：`GET /docs` → 200（Swagger UI 壳），`/openapi.json` → 200、
共 11 个路径，`/api/v1/plan` 与 `/api/v1/sessions` 的参数表均含
`objective / wait_timeout / timeout / X-Plan-Wait-Timeout`。

> 过程中发现并修复了一个真实缺陷：Pydantic `json_schema_extra` 中使用 dict 形式的 `examples`
> 会使 FastAPI 0.165 的 `/openapi.json` 生成 500（Swagger UI 将无法加载接口）；
> 已改为单数 `example`，并在测试中加入 `/openapi.json` 200 与全部路径存在性断言防回归。

---

## 7. 交付说明（本次“同图并发搜索合并”优化）

### 已实现（对照需求逐条）

1. **同图并发只做一轮候选搜索**：新增 `app/coordinator.py` 单进程协调器，
   以规范化图内容的 sha256 为键，`Round` + 条件变量实现 single-flight；
   `POST /api/v1/plan` 与 `POST /api/v1/sessions` 都改为先走协调器取共享候选，
   再由 `app/graph.py` 中从 `build_plan` 抽出的 `build_plan_from_candidates`
   按各请求自己的 `objective` 排序组装。排序口径可以不同，搜索只跑一轮。
2. **每笔仍返回所选口径的原方案**：候选集合与排序无关；单元测试断言共享候选
   组装出的 changes/distance 方案与旧 `graph.build_plan` 输出**逐字段相等**
   （含 `comparison` 双口径对照、`ranking_note`、安全换序）；原有 19 个测试与
   21 项 HTTP 演示全部原样通过；成功回包未增删字段，仅新增可选查询/头参数与
   一个新的只读统计端点。
3. **拿到方案的开单请求各自入库**：`service.create_session` 在方案返回后才建
   sid 并写 SQLite；并发双口径建单实测产生两个会话、各自 objective/方案/事件正确。
4. **调用方可指定等方案时限**：`wait_timeout`（秒，0..600）query 参数，
   另支持 `timeout` 别名与 `X-Plan-Wait-Timeout` 请求头；不传则等待到底（旧行为）。
5. **超时只退回这笔请求**：超时返回 `504 plan_wait_timeout`（`retryable=true`）；
   会话路径在写库之前等待，超时请求零数据库写入；共享轮次与其他等待者不受影响，
   迟到方案只发布给轮次/缓存，不能替超时请求建单（HTTP 专项测试与 30 项实跑
   检查均核对会话数与事件数）。
6. **无人等待后的轮次策略**：采用“继续跑完 + 结果缓存”（需求允许的两选一），
   TTL 默认 300s（`PLAN_CACHE_TTL_SECONDS`）、容量默认 64 轮
   （`PLAN_CACHE_MAX_ROUNDS`）；同图重试在窗口内缓存接续、不再开算。
7. **同图不重叠开算、报错可重试**：建轮/注册在同一把锁内原子完成；搜索异常的
   轮次置失败、唤醒等待者（500 `plan_search_failed`）并身份比对摘除；之后重试
   启动新轮（单元 + HTTP 双层测试覆盖“首次报错、第二次成功、搜索计数=2”）。
8. **可核对的改动与演示入口**：新增 `GET /api/v1/coordinator/stats` 计数端点；
   新增 `scripts/demo_concurrency.py`（30 项检查）与
   `scripts/run_concurrency_demo.sh`（带慢缝隙起服+自检+自动关服）；
   `docker-compose.yml` 透传 `PLAN_SEARCH_DELAY_SECONDS` / `PLAN_CACHE_TTL_SECONDS`
   （默认值不改变生产行为）；本 README 第 4/5.5/6 节已同步。

### 已验证（2026-12-05，交付沙箱本机）

- 环境：Python 3.11.2（系统无 pip/venv，用独立 uv 建 `/tmp/museum-venv`，
  按 `requirements.txt` 安装 FastAPI 0.165.1 / Pydantic 2.14.4 /
  uvicorn 0.55.0 / httpx 0.29.0 / pytest 9.2.0，与固定版本一致）。
- `python3 -m pytest tests/`：**30 passed**（原 19 全绿 + 新增 11），
  `bash scripts/run_tests.sh` 同样 30 passed；`app/ scripts/ tests/` 全部
  `compileall` 通过；`docker-compose.yml` YAML 解析通过。
- 真实 uvicorn（127.0.0.1:8012，无慢缝隙）跑 `scripts/demo_flow.py`：
  **21/21 通过**；`/docs` HTTP 200、`/openapi.json` 200 且含 11 个路径与
  三个时限参数。
- 真实 uvicorn（127.0.0.1:8011，`PLAN_SEARCH_DELAY_SECONDS=1.2`，独立库）跑
  `scripts/run_concurrency_demo.sh`：**30/30 通过**，关键计数
  `rounds_started=3, search_runs=3, joined_waiters=8, cache_hits=1,
  timeout_waiters=2, failed_rounds=0`；场景 A/B/C 的去重、双口径、超时不建单、
  长等待者成功、迟到不建单、重试缓存接续、报错路径（pytest）全部实测符合预期。
- 性能背景：冲突/陷阱/桥三套演示图单次搜索亚毫秒~0.3ms；最大规模稠密 6 岔口图
  （7 节点完全图、12005 个可行候选）单轮枚举+换序约 1.5s——合并对并发同图的
  节省与该量级一致；超时测试通过确定性慢缝隙而非依赖偶然调度。

### 待补事项 / 已知限制

1. **本交付沙箱没有 Docker 二进制与守护进程（无 docker/podman/nerdctl，
   无 `/var/run/docker.sock`，无 root/sudo），未能在此实际执行
   `docker compose up --build` 与容器内 `/docs` 演示**。已做的替代核对：
   Compose YAML/Dockerfile 静态校验、Dockerfile 仅 `COPY app ./app`
   （新增 `app/coordinator.py` 自动入镜）、依赖版本与本机实跑一致、
   容器 CMD 与我们实跑的 `uvicorn app.main:app --host ... --port ...`
   同一条命令。请在有 Docker 的环境执行
   `docker compose up --build` 后打开 <http://localhost:8000/docs> 做最终确认；
   想在容器里稳定演示超时可 `PLAN_SEARCH_DELAY_SECONDS=1.2 docker compose up --build`，
   再跑 `python3 scripts/demo_concurrency.py http://127.0.0.1:8000`。
2. **合并是单进程内的**：Compose 默认单 uvicorn worker 满足前提；若改为
   `--workers N` 或多副本部署，同图请求可能落到不同进程，需要把单飞/缓存下沉到
   Redis 或消息队列（并给超时等待做跨进程通知），当前协调器不跨进程。
3. 超时采用“ best-effort 等待 + 后台轮次继续”：CPU 密集搜索无法被请求超时强杀
   （Python 线程限制），因此超时后那一轮仍会跑完（规模硬封顶秒级）；若未来图规模
   放开，需要把搜索放进可取消的进程池并加信号量/排队上限。
4. 缓存为进程内 TTL + 容量淘汰，重启即失效；缓存内容是纯计算候选，不含会话状态，
   不影响 SQLite 里的作业数据。
5. 认证/多馆员权限与操作人鉴权未做（沿用基线的单馆演示定位；SQLite 写锁 +
   短连接 + 进程内写锁对当前规模足够）。
6. 步行距离仍按箭头引导路线的走廊长度求和；规划仍为 ≤6 岔口精确穷举（需求硬约束）。
7. 按仓库约定**未创建 git 提交**；本次改动全部在工作区（新增
   `app/coordinator.py`、两个测试文件、两个并发脚本，修改 `app/graph.py`、
   `app/service.py`、`app/main.py`、`tests/conftest.py`、`docker-compose.yml`、
   `README.md`），可直接 `git diff`/核对后再决定提交。

---

## 8. 目录结构

```
/workspace
├── Dockerfile                 # python:3.11-slim + uvicorn + 健康检查
├── docker-compose.yml         # 8000 端口、SIGN_DB_PATH、./data 卷、慢缝隙/缓存环境变量透传
├── requirements.txt           # 运行依赖（按自测版本固定）
├── requirements-dev.txt       # pytest + httpx
├── .dockerignore / .gitignore
├── README.md                  # 本文档（含交付报告：已实现/已验证/待补）
├── app/
│   ├── main.py                # FastAPI 路由、wait_timeout 解析、异常处理、/coordinator/stats
│   ├── models.py              # Pydantic 请求模型（/docs 示例）
│   ├── graph.py               # 图校验、路线评估、穷举规划、双目标、安全换序（含共享候选组装入口）
│   ├── coordinator.py         # 【新增】单进程同图搜索 single-flight 合并、超时、缓存、计数
│   ├── storage.py             # SQLite 表与读写
│   ├── service.py             # 规划合并用例、会话/确认退回/封廊登记业务用例
│   └── examples.py            # 三套演示图（测试与 /examples 共用）
├── tests/                     # 30 个 pytest 用例（原 19 + test_coordinator 6 + test_concurrency_api 5）
├── scripts/
│   ├── demo_flow.py           # 真实 HTTP 端到端演示自检（21 项，旧流程回归）
│   ├── demo_concurrency.py    # 【新增】并发合并/建单超时/重试真实 HTTP 自检（30 项）
│   ├── run_concurrency_demo.sh# 【新增】带慢缝隙起 uvicorn 并跑 demo_concurrency.py
│   ├── demo.sh                # 包装 demo_flow.py
│   └── run_tests.sh           # 运行 pytest
└── data/                      # 挂载给容器的 SQLite 目录（仅 .gitkeep，库文件不入库）
```
