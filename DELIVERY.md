# 交付说明 · 同图换牌搜索并发合并优化

日期：2026-12-05　分支/工作区：`main`（按约定未创建 git 提交，改动均在工作区）

任务：两位馆员对同一张图分别按“步行距离最短”和“少换牌”开单，重复执行换牌候选搜索。
优化 `POST /api/v1/plan` 与 `POST /api/v1/sessions`：单进程内同图并发请求只做一轮
候选搜索，排序口径各自不同；每笔仍返回所选口径的原方案，成功的开单请求各自入库；
调用方可指定等方案时限，超时只退回本笔、迟到方案不替它建单、同图其他请求仍可等；
无人等待后本轮继续并缓存供重试接续；同图不重叠开算，求解报错可重试；
原有请求与成功回包格式不变；Docker Compose 启动、`/docs` 演示。

## 已实现

- 新增 `app/coordinator.py`（纯标准库 + 现有 `app.graph`）：
  - `graph_key(spec)`：规范化图 JSON 的 sha256（保留 forks/edges 顺序与密封边方向，
    不含 objective），作为“同一张图”的身份键。
  - `PlanCoordinator` 单例（进程内）：`key -> Round` 注册表 + `threading.Condition`
    single-flight；首请求建轮并启动唯一守护线程执行 `graph.enumerate_candidates`，
    同图并发请求挂接同一轮；建轮/注册在同一把锁内原子完成，**同图不可能重叠开算**。
  - 一轮产出共享的 `list[Candidate]`；`app/graph.py` 抽出
    `build_plan_from_candidates(spec, candidates, objective)`（`build_plan` 变为
    “枚举 + 组装”的薄包装），各请求按自己的口径排序，输出与旧实现逐字段一致
    （含 `comparison` 双口径对照）。
  - 时限参数 `wait_timeout`（秒，0..600，query），别名 `timeout`（query），
    及请求头 `X-Plan-Wait-Timeout`；优先级 query `wait_timeout` > query `timeout` >
    header；不传 = 等待到底（旧行为）。越界/非数字由 FastAPI 422。
  - 超时：该请求抛 `PlanWaitTimeout` → service 映射 `504 plan_wait_timeout`
    （`retryable=true`、`wait_timeout_seconds`、`graph_key`、
    `timeout_scope=this_request_only`）；等待者计数退出，轮次与其他等待者不受影响。
    `POST /sessions` 在拿到方案后才写 SQLite，**超时路径零入库**，迟到方案不能替
    超时请求建单。
  - 无人等待策略（需求二选一，选“继续 + 缓存接续”）：工作线程不取消；成功轮缓存
    `PLAN_CACHE_TTL_SECONDS`（默认 300s），同图重试/后续请求缓存命中；
    `PLAN_CACHE_MAX_ROUNDS`（默认 64）按完成时间淘汰。
  - 求解异常：轮次置 failed 并唤醒等待者 → `500 plan_search_failed`；worker 用
    身份比对把失败轮从注册表摘除，同图重试启动新轮。
  - `GET /api/v1/coordinator/stats`：`rounds_started/search_runs/joined_waiters/
    cache_hits/timeout_waiters/failed_rounds` 与每轮状态/等待者/候选数。
  - 测试缝隙 `PLAN_SEARCH_DELAY_SECONDS`（默认 0）让每轮搜索前可确定性 sleep；
    `docker-compose.yml` 已透传该变量与 `PLAN_CACHE_TTL_SECONDS`，默认值不改行为。
- 接线：`app/main.py` 两个 POST 增加时限依赖与新统计端点（OpenAPI 可见）；
  `app/service.py` 增加 `plan_for_spec/plan_from_request/coordinator_stats`，
  `create_session(req, objective, wait_timeout=None)` 先取方案后入库；
  `tests/conftest.py` 每用例重置协调器。
- 自测资产：`tests/test_coordinator.py`（6 例）、
  `tests/test_concurrency_api.py`（5 例）；
  `scripts/demo_concurrency.py`（30 项真实 HTTP 检查）、
  `scripts/run_concurrency_demo.sh`（带慢缝隙起服+自检+自动关服）。
- 文档：`README.md` 第 1/2/3/4/5.5/6/7/8 节同步（含本报告的完整版）。
- 未改任何请求体字段与既有成功响应字段；未新增第三方依赖；Dockerfile 仅
  `COPY app ./app`，新模块自动入镜。

## 已验证（2026-12-05，本机 Python 3.11.2 + 固定依赖版本）

- `python3 -m pytest tests/`：**30 passed**（原 19 全绿 + 新增 11）；
  `bash scripts/run_tests.sh` 同样 30 passed。
- 旧回归：真实 uvicorn 跑 `scripts/demo_flow.py` → **21/21 通过**；
  `/docs` HTTP 200，`/openapi.json` 200、11 个路径，两个 POST 参数表含
  `wait_timeout/timeout/X-Plan-Wait-Timeout`。
- 新专项：`PY=<venv-python> bash scripts/run_concurrency_demo.sh`
  （`PLAN_SEARCH_DELAY_SECONDS=1.2`，端口 8011，独立 SQLite 库）→
  **30/30 项通过**，最终计数
  `rounds_started=3, search_runs=3, joined_waiters=8, cache_hits=1,
  timeout_waiters=2, failed_rounds=0`。关键实测：
  - 冲突图 4 并发（plan×2 双口径 + sessions×2 双口径）1.22s 全 200，
    1 块/104 与 3 块/5 不变，两会话各自入库，`search_runs=1`；
  - TRAP 建单 `wait_timeout=0.3` → 0.30s 返回 504 且会话数不变；
    同图 15s 长等待建单随后 200（3 块/12）；重试缓存接续再建 1 单；
    超时者无影子订单，两笔 TRAP 会话各 1 条 `session_created`；
  - 桥图 `/plan` 超时 504 后重试 200 且仍 `feasible=false` 留原牌，同图 1 轮。
- 单元层额外断言：共享候选组装结果与旧 `graph.build_plan` 逐字段相等；
  失败首轮后重试搜索计数=2；TTL/容量淘汰；图键对输入顺序的敏感性。
- 静态核对：全部 Python `compileall` 通过；三个 shell 脚本 `bash -n` 通过；
  `docker-compose.yml` YAML 解析通过。

复现命令（有依赖的环境）：

```bash
pip install -r requirements.txt -r requirements-dev.txt
python3 -m pytest tests/ -q                       # 30 passed
# 旧流程回归：
uvicorn app.main:app --port 8000 &
python3 scripts/demo_flow.py http://127.0.0.1:8000
# 并发/超时/重试专项（脚本自起自带慢缝隙的服务）：
bash scripts/run_concurrency_demo.sh
# Docker 路径（需 Docker 守护进程）：
PLAN_SEARCH_DELAY_SECONDS=1.2 docker compose up --build
python3 scripts/demo_concurrency.py http://127.0.0.1:8000
# 常规启动后从 http://localhost:8000/docs 手动体验 wait_timeout
```

## 待补事项 / 已知限制

1. **本沙箱无 Docker 二进制与守护进程**（无 docker/podman/nerdctl、
   无 docker.sock、无 root/sudo，文件系统内未找到容器运行时），未能在此实际执行
   `docker compose up --build`；已静态校验 Compose/Dockerfile，并以与容器 CMD
   完全相同的 uvicorn 命令在本机完成全部真实 HTTP 验证。请在有 Docker 的环境按上节
   命令做最终确认（预期 `/docs` 可用、并发自检 30/30）。
2. 合并仅限**单进程**；Compose 默认单 worker 满足前提。多 worker/多副本需把
   single-flight 与缓存下沉到 Redis/消息队列。
3. 超时不能强杀 CPU 搜索线程，策略是“超时退本笔、轮次跑完并缓存”；搜索规模被
   ≤6 岔口、≤21 条合法走廊封顶（最大稠密图实测约 1.5s/轮）。放开规模时需改为
   可取消进程池 + 并发上限。
4. 缓存为进程内 TTL/容量缓存，重启失效；缓存内容仅为纯计算候选，与 SQLite
   作业状态无关。
5. 沿用基线限制：无认证/角色权限；距离按箭头引导路线求和；规划为 ≤6 岔口穷举。
6. 未执行 git commit（遵循“仅在用户要求时提交”的约定）。
