"""单进程内的同图换牌候选搜索合并（single-flight + 结果缓存）。

要解决的问题
------------
两位馆员拿着**同一张图**分别开单：一位按步行距离试算（``objective=distance``），
一位按少换牌开单（``objective=changes``）。旧实现里每个
``POST /api/v1/plan`` / ``POST /api/v1/sessions`` 都各自跑一轮
``graph.enumerate_candidates``（最坏 6^6 组合 + 每个可行解的安全换序 DFS，
稠密 6 岔口图实测约 1.5s），同图并发请求会重复搜索。

本模块在**单个进程**内按“图的规范化内容”建立键：

1. 同一张图的并发请求只启动**一轮**候选搜索（``Round`` + 条件变量），
   后到者直接挂到同一轮上等待；
2. 搜索产出的是与排序口径无关的完整候选集合，各请求拿到同一份候选后，
   由 ``graph.build_plan_from_candidates`` 按各自的 ``objective`` 排序，
   返回的仍是该口径“原本会得到的方案”（``comparison`` 双口径对照也照旧）；
3. 调用方可以用 ``wait_timeout`` 指定等待时限：
   - 超时只让**这一笔**请求收到 :class:`PlanWaitTimeout`（HTTP 504）；
   - 共享轮次与其他等待者不受影响，后台搜索继续；
   - 超时的会话请求不会触达 SQLite —— 迟到的方案不能替它建单；
4. 一轮成功后结果在 ``PLAN_CACHE_TTL_SECONDS``（默认 300s）内缓存，
   同图的重试/后续请求直接命中缓存“接续”本轮，不再开算；
5. 求解抛错的轮次会被立即从注册表摘除（仅当注册表中仍是该轮），
   随后同图重试会启动**新的一轮**；同图同一时刻不可能重叠开算。

策略选择（需求允许“继续供重试接续”或“中止求解”二选一）：
    我们选择**继续跑完并缓存结果**。Python 无法安全强杀 CPU 线程，
    而搜索规模被“岔口 ≤ 6、合法走廊 ≤ C(7,2)=21”硬约束封顶（秒级），
    继续运行的成本可控，且天然支持超时后的同图重试接续。

注意：本合并只在单进程内有效。Docker Compose 的 uvicorn 以单 worker 运行
（见 ``Dockerfile`` CMD）；若将来用多 worker/多副本部署，需要把合并下沉到
Redis/消息队列等跨进程协调层（见 README“待补事项”）。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import graph

# 成功轮次的结果缓存时长（秒）；超时后的同图重试在此窗口内可直接接续。
DEFAULT_CACHE_TTL_SECONDS = float(os.environ.get("PLAN_CACHE_TTL_SECONDS", "300") or "300")
# 注册表中最多保留多少个已完成轮次（按完成时间淘汰最旧的）。
DEFAULT_CACHE_MAX_ROUNDS = int(os.environ.get("PLAN_CACHE_MAX_ROUNDS", "64") or "64")


class PlanWaitTimeout(Exception):
    """某笔请求等待共享搜索超过了它自己指定的时限（仅该请求被退回）。"""

    def __init__(self, key: str, timeout: float):
        self.key = key
        self.timeout = timeout
        super().__init__(f"等待同图换牌候选搜索超过 {timeout:g}s（graph_key={key[:16]}）")


class PlanSearchFailed(Exception):
    """共享轮次的候选搜索本身抛错；该轮已摘除，同图可重试。"""

    def __init__(self, key: str, cause: BaseException):
        self.key = key
        self.cause = cause
        super().__init__(f"同图换牌候选搜索失败（graph_key={key[:16]}）：{cause}")


def graph_key(spec: graph.GraphSpec) -> str:
    """由已校验的规范化图生成稳定身份键。

    使用 ``GraphSpec.to_dict()`` 的紧凑 JSON：字典键排序（不受 JSON 字段
    书写顺序影响），但 **forks 列表顺序、edges 列表顺序、sealed_edge 的
    端点方向保留**——这些会影响确定性的平局排序/安全换序枚举顺序，
    因此“输入相同”的严格含义是规范化后完全一致；语义相同但顺序不同的图
    会各自成轮（不影响正确性，只少一次合并机会）。
    """
    canonical = json.dumps(
        spec.to_dict(),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def run_candidate_search(spec: graph.GraphSpec) -> list[graph.Candidate]:
    """执行一轮与口径无关的候选搜索（默认实现 = 全量穷举 + 安全换序）。

    ``PLAN_SEARCH_DELAY_SECONDS`` 是并发/超时演示与自测用的确定性慢搜索
    缝隙：设置后每轮开算前先等待指定秒数，使“并发合并 / 等待超时 / 重试
    接续”可以被稳定复现；生产部署不设置该变量即为零额外延迟。
    """
    delay = float(os.environ.get("PLAN_SEARCH_DELAY_SECONDS", "0") or "0")
    if delay > 0:
        time.sleep(delay)
    return graph.enumerate_candidates(spec)


@dataclass
class Round:
    """同一张图的一轮搜索及其全部等待者状态。"""

    key: str
    created_monotonic: float
    condition: threading.Condition = field(default_factory=threading.Condition)
    status: str = "running"  # running | done | failed
    candidates: list[graph.Candidate] | None = None
    error: BaseException | None = None
    finished_monotonic: float | None = None
    waiters: int = 0
    candidate_count: int = 0


class PlanCoordinator:
    """按图键合并候选搜索的单进程协调器（线程安全）。"""

    def __init__(
        self,
        *,
        search_fn: Callable[[graph.GraphSpec], list[graph.Candidate]] | None = None,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        max_cached_rounds: int = DEFAULT_CACHE_MAX_ROUNDS,
    ) -> None:
        self._registry: dict[str, Round] = {}
        self._registry_lock = threading.Lock()
        # None 时在 _run 中按调用时的模块全局名解析 run_candidate_search，
        # 以便测试 monkeypatch app.coordinator.run_candidate_search 生效。
        self._search_fn = search_fn
        self._ttl = cache_ttl_seconds
        self._max_cached = max_cached_rounds
        self._stats_lock = threading.Lock()
        self.stats: dict[str, int] = {
            "rounds_started": 0,   # 为某图新建的轮次数（= 实际开算轮次上限）
            "search_runs": 0,      # 候选搜索实际执行完成的轮数
            "joined_waiters": 0,   # 挂到运行中轮次/作为发起者等待的请求数
            "cache_hits": 0,       # 直接复用已完成缓存轮次的请求数
            "timeout_waiters": 0,  # 等待超时被退回的请求数
            "failed_rounds": 0,     # 求解报错的轮次数
        }

    # -- 测试/运维辅助 -------------------------------------------------------

    def reset(self) -> None:
        """清空注册表与计数（pytest 每个用例隔离用；不影响已在跑的守护线程）。"""
        with self._registry_lock:
            self._registry.clear()
        with self._stats_lock:
            for name in self.stats:
                self.stats[name] = 0

    def _bump(self, name: str, increment: int = 1) -> None:
        with self._stats_lock:
            self.stats[name] += increment

    def _is_fresh_done(self, round_: Round, now: float) -> bool:
        return (
            round_.status == "done"
            and round_.finished_monotonic is not None
            and now - round_.finished_monotonic <= self._ttl
        )

    def _evict_locked(self, now: float) -> None:
        """淘汰过期完成轮，并在超过上限时按完成时间淘汰最旧的完成轮。"""
        expired = [
            key
            for key, round_ in self._registry.items()
            if round_.status == "done" and not self._is_fresh_done(round_, now)
        ]
        for key in expired:
            self._registry.pop(key, None)

        done = [
            (round_.finished_monotonic or 0.0, key)
            for key, round_ in self._registry.items()
            if round_.status == "done"
        ]
        excess = len(done) - self._max_cached
        if excess > 0:
            done.sort()
            for _, key in done[:excess]:
                self._registry.pop(key, None)

    # -- 主入口 --------------------------------------------------------------

    def get_candidates(
        self,
        spec: graph.GraphSpec,
        wait_timeout: float | None,
    ) -> list[graph.Candidate]:
        """取得该图的一轮候选集合；同图并发请求共享同一轮搜索。

        ``wait_timeout=None`` 表示一直等到本轮完成（与旧的同步行为一致）；
        否则最多等待该秒数，超时抛 :class:`PlanWaitTimeout`。
        """
        key = graph_key(spec)
        now = time.monotonic()

        with self._registry_lock:
            self._evict_locked(now)
            round_ = self._registry.get(key)

            # 1) 已完成且在缓存窗口内：直接接续，不再开算。
            if round_ is not None and self._is_fresh_done(round_, now):
                with round_.condition:
                    candidates = round_.candidates
                self._bump("cache_hits")
                assert candidates is not None
                return candidates

            # 2) 异常残留的失败轮（worker 通常已自行摘除）：丢弃后重开。
            if round_ is not None and round_.status == "failed":
                self._registry.pop(key, None)
                round_ = None

            # 3) 没有可挂的轮次：成为发起者，建轮并启动唯一的搜索线程。
            if round_ is None:
                # 为新轮次腾出缓存名额：已完成轮达到上限时，先淘汰最旧的完成轮，
                # 保证新轮完成后注册表中的完成轮也不超过上限。
                done_oldest = sorted(
                    (old_round.finished_monotonic or 0.0, old_key)
                    for old_key, old_round in self._registry.items()
                    if old_round.status == "done"
                )
                while len(done_oldest) >= self._max_cached and done_oldest:
                    _, old_key = done_oldest.pop(0)
                    self._registry.pop(old_key, None)

                round_ = Round(key=key, created_monotonic=now)
                self._registry[key] = round_
                self._bump("rounds_started")
                worker = threading.Thread(
                    target=self._run_round,
                    args=(round_, spec),
                    name=f"plan-search-{key[:8]}",
                    daemon=True,
                )
                worker.start()
            # 其余情况：round_.status == "running"，直接挂接。

        deadline = None if wait_timeout is None else time.monotonic() + max(0.0, float(wait_timeout))

        with round_.condition:
            round_.waiters += 1
            self._bump("joined_waiters")
            try:
                while round_.status == "running":
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        self._bump("timeout_waiters")
                        raise PlanWaitTimeout(key, float(wait_timeout if wait_timeout is not None else 0.0))
                    round_.condition.wait(remaining)

                if round_.status == "done":
                    assert round_.candidates is not None
                    return round_.candidates

                raise PlanSearchFailed(
                    key,
                    round_.error if isinstance(round_.error, BaseException)
                    else RuntimeError("候选搜索失败但未携带异常"),
                )
            finally:
                round_.waiters -= 1

    def _run_round(self, round_: Round, spec: graph.GraphSpec) -> None:
        search = self._search_fn or run_candidate_search
        try:
            candidates = search(spec)
        except Exception as exc:  # 求解报错：通知所有等待者并摘除轮次，允许同图重试
            with round_.condition:
                round_.status = "failed"
                round_.error = exc
                round_.finished_monotonic = time.monotonic()
                round_.condition.notify_all()
            with self._registry_lock:
                if self._registry.get(round_.key) is round_:
                    self._registry.pop(round_.key, None)
            self._bump("failed_rounds")
            return

        with round_.condition:
            round_.candidates = candidates
            round_.candidate_count = len(candidates)
            round_.status = "done"
            round_.finished_monotonic = time.monotonic()
            round_.condition.notify_all()
        self._bump("search_runs")

    # -- 观测 ----------------------------------------------------------------

    def stats_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._registry_lock:
            rounds = [
                {
                    "graph_key": round_.key[:16],
                    "status": round_.status,
                    "waiters": round_.waiters,
                    "age_seconds": round(now - round_.created_monotonic, 3),
                    "cached": self._is_fresh_done(round_, now),
                    "candidate_count": round_.candidate_count,
                }
                for round_ in self._registry.values()
            ]
        with self._stats_lock:
            stats = dict(self.stats)
        return {
            "mode": "single_process_coalescing",
            "policy_when_no_waiters": "continue_round_and_cache_result",
            "cache_ttl_seconds": self._ttl,
            "cache_max_rounds": self._max_cached,
            "search_delay_seconds": float(os.environ.get("PLAN_SEARCH_DELAY_SECONDS", "0") or "0"),
            "stats": stats,
            "rounds": rounds,
        }


# 进程内单例：FastAPI 单 worker 下所有请求共享。
coordinator = PlanCoordinator()
