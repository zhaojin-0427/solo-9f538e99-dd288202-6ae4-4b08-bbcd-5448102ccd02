#!/usr/bin/env python3
"""对正在运行的服务做【同图搜索合并】并发自检（仅用标准库 + app 示例图）。

用法：
    python3 scripts/demo_concurrency.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8011

建议配合 scripts/run_concurrency_demo.sh 使用（它会以
PLAN_SEARCH_DELAY_SECONDS=1.2 启动一个带确定性慢搜索缝隙的本地服务，
让“并发重叠 / 等待超时 / 迟到方案 / 重试接续”可以稳定复现）。

覆盖需求点名的三个自测：
  A. 两种口径（changes=少换牌 / distance=步行距离）同时提交到 /plan 与 /sessions：
     同图只做一轮候选搜索（/api/v1/coordinator/stats 计数核对），
     每笔仍拿到各自口径的原方案，两笔建单各自入库为独立会话；
  B. 建单请求指定很短的 wait_timeout -> 504 plan_wait_timeout 且不建单；
     同图另一个长等待建单请求仍在轮次上等待并最终成功入库；
     迟到的方案不替超时请求建单；随后同图重试命中缓存接续、只新增一笔订单；
  C. /plan 的超时与重试（无解桥图）同样符合预期。
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

# 允许从仓库根目录直接运行
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.examples import BRIDGE_GRAPH, CONFLICT_GRAPH, TRAP_GRAPH  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8011"
CHECKS: list[tuple[str, bool, str]] = []
_print_lock = threading.Lock()


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    with _print_lock:
        print(f"[{mark}] {name}" + (f" —— {detail}" if detail else ""))


def call(method: str, path: str, payload: dict | None = None, *, timeout: float = 20.0):
    url = BASE + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body}
    except Exception as exc:  # noqa: BLE001 - 网络错误也要变成可断言结果
        return 0, {"_transport_error": repr(exc)}


def wait_health(retries: int = 40) -> None:
    for _ in range(retries):
        try:
            status, body = call("GET", "/api/v1/health", timeout=3)
            if status == 200 and body.get("status") == "ok":
                print(f"服务就绪：{BASE}（health={body}）\n")
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    raise SystemExit(f"服务在 {BASE} 等待健康检查超时")


def stats() -> dict:
    status, body = call("GET", "/api/v1/coordinator/stats", timeout=5)
    assert status == 200, f"stats 端点不可用：{status} {body}"
    return body


def sessions_count() -> int:
    status, body = call("GET", "/api/v1/sessions", timeout=5)
    assert status == 200, body
    return len(body["sessions"])


def run_concurrent(calls: list[tuple[str, str, dict]], *, label: str) -> dict[str, tuple[int, dict]]:
    """并行发起若干 (name, path, payload) 请求，返回 name -> (status, body)。"""
    results: dict[str, tuple[int, dict]] = {}

    def one(name: str, path: str, payload: dict) -> None:
        results[name] = call("POST", path, payload)

    threads = [threading.Thread(target=one, args=(name, path, payload), name=name)
               for name, path, payload in calls]
    print(f"  并发提交 {len(threads)} 笔请求（{label}）……")
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    print(f"  全部返回，耗时 {time.monotonic() - t0:.2f}s")
    return results


def main() -> int:
    wait_health()

    # ===================================================================
    # 场景 A：两种口径同时提交（/plan ×2 + /sessions ×2，同一张冲突图）
    # ===================================================================
    print("=" * 76)
    print("场景 A：同一张冲突图，changes 与 distance 同时提交（plan + 建单各两笔）")
    print("=" * 76)
    stats_before = stats()["stats"]
    count_before_a = sessions_count()

    results = run_concurrent(
        [
            ("plan_chg", "/api/v1/plan?objective=changes&wait_timeout=15", CONFLICT_GRAPH),
            ("plan_dist", "/api/v1/plan?objective=distance&wait_timeout=15", CONFLICT_GRAPH),
            ("sess_chg", "/api/v1/sessions?objective=changes&wait_timeout=15", CONFLICT_GRAPH),
            ("sess_dist", "/api/v1/sessions?objective=distance&wait_timeout=15", CONFLICT_GRAPH),
        ],
        label="冲突图双口径",
    )

    s_pc, p_pc = results["plan_chg"]
    s_pd, p_pd = results["plan_dist"]
    s_sc, s_sc_body = results["sess_chg"]
    s_sd, s_sd_body = results["sess_dist"]

    print(f"  plan changes   : HTTP {s_pc}, {p_pc.get('change_count')} 块 / 最远 {p_pc.get('farthest_distance')}")
    print(f"  plan distance  : HTTP {s_pd}, {p_pd.get('change_count')} 块 / 最远 {p_pd.get('farthest_distance')}")
    print(f"  session changes: HTTP {s_sc}, sid={s_sc_body.get('session_id')}, "
          f"plan={s_sc_body.get('plan', {}).get('change_count')} 块/{s_sc_body.get('plan', {}).get('farthest_distance')}")
    print(f"  session dist   : HTTP {s_sd}, sid={s_sd_body.get('session_id')}, "
          f"plan={s_sd_body.get('plan', {}).get('change_count')} 块/{s_sd_body.get('plan', {}).get('farthest_distance')}")

    check("A1 四个并发请求全部 200",
          all(r[0] == 200 for r in results.values()), str({k: v[0] for k, v in results.items()}))
    check("A2 /plan changes 仍为 1 块/104",
          s_pc == 200 and p_pc.get("change_count") == 1 and p_pc.get("farthest_distance") == 104)
    check("A3 /plan distance 仍为 3 块/5",
          s_pd == 200 and p_pd.get("change_count") == 3 and p_pd.get("farthest_distance") == 5)
    check("A4 两笔建单各自返回本口径方案",
          s_sc == 200 and s_sd == 200
          and s_sc_body.get("objective") == "changes"
          and s_sc_body["plan"]["change_count"] == 1
          and s_sd_body.get("objective") == "distance"
          and s_sd_body["plan"]["change_count"] == 3)
    sid_chg = s_sc_body.get("session_id")
    sid_dist = s_sd_body.get("session_id")
    check("A5 两笔建单生成两个不同会话（各自入库）",
          bool(sid_chg) and bool(sid_dist) and sid_chg != sid_dist,
          f"{sid_chg} vs {sid_dist}")
    check("A6 场景 A 后会话数恰好 +2", sessions_count() - count_before_a == 2)

    snap_a = stats()
    d_a = {k: snap_a["stats"][k] - stats_before[k] for k in stats_before}
    print(f"  合并计数增量：{d_a}；当前轮次：{[(r['graph_key'], r['status'], r['candidate_count']) for r in snap_a['rounds']]}")
    check("A7 同图并发只启动 1 轮（rounds_started +1）", d_a["rounds_started"] == 1, str(d_a))
    check("A8 候选搜索只执行 1 次（search_runs +1）", d_a["search_runs"] == 1, str(d_a))
    check("A9 4 笔请求全部挂到同一轮（joined_waiters +4）", d_a["joined_waiters"] == 4, str(d_a))
    check("A10 冲突图候选数=3 的完成轮在统计中可见",
          any(r["status"] == "done" and r["candidate_count"] == 3 for r in snap_a["rounds"]))

    # ===================================================================
    # 场景 B：建单超时（504 不建单）+ 同图长等待者成功 + 迟到方案不建单 + 重试接续
    # ===================================================================
    print("\n" + "=" * 76)
    print("场景 B：TRAP 图建单等待超时、其他请求继续等、迟到方案不建单、重试接续")
    print("=" * 76)
    stats_before_b = stats()["stats"]
    count_before_b = sessions_count()

    # B1：先放一笔“长等待”建单请求（15s 时限），它成为 TRAP 轮的发起者
    long_box: dict[str, tuple[int, dict]] = {}

    def long_session() -> None:
        long_box["long"] = call(
            "POST",
            "/api/v1/sessions?objective=changes&wait_timeout=15",
            TRAP_GRAPH,
            timeout=30,
        )

    long_thread = threading.Thread(target=long_session)
    long_thread.start()

    # 等共享轮次进入 running 且长请求已挂接
    running_seen = False
    for _ in range(50):
        snap = stats()
        if any(r["status"] == "running" for r in snap["rounds"]):
            running_seen = True
            break
        time.sleep(0.05)
    check("B1 同图轮次已开算（长等待请求挂接）", running_seen)

    # B2：另一笔建单只给 0.3s —— 服务端慢搜索缝隙 1.2s，必然超时
    t0 = time.monotonic()
    s_to, b_to = call(
        "POST",
        "/api/v1/sessions?objective=changes&wait_timeout=0.3",
        TRAP_GRAPH,
        timeout=10,
    )
    waited = time.monotonic() - t0
    print(f"  短时限建单 => HTTP {s_to} {b_to.get('error')}，客户端观察等待 {waited:.2f}s")
    check("B2 超时建单返回 504 plan_wait_timeout",
          s_to == 504 and b_to.get("error") == "plan_wait_timeout", str(b_to)[:200])
    check("B3 超时响应声明仅本请求退回且可重试",
          b_to.get("retryable") is True and b_to.get("timeout_scope") == "this_request_only")
    check("B4 超时很快返回（约 0.3s，而非等满搜索）", waited < 1.0, f"{waited:.2f}s")
    check("B5 超时请求没有建单（会话数不变）", sessions_count() == count_before_b)

    # B3：长等待者仍在等；放行后的共享轮完成后它成功建单
    long_thread.join(timeout=30)
    assert "long" in long_box
    s_long, b_long = long_box["long"]
    sid_long = b_long.get("session_id") if s_long == 200 else None
    print(f"  同图长等待建单 => HTTP {s_long}, sid={sid_long}, "
          f"plan={b_long.get('plan', {}).get('change_count')} 块/"
          f"{b_long.get('plan', {}).get('farthest_distance')}")
    check("B6 同图其他请求仍可等并最终成功建单",
          s_long == 200 and bool(sid_long)
          and b_long["plan"]["change_count"] == 3
          and b_long["plan"]["farthest_distance"] == 12, str(b_long)[:200])
    check("B7 长等待者成功后会话数恰好 +1（超时者无影子订单）",
          sessions_count() == count_before_b + 1)

    # 等轮次缓存落定
    for _ in range(50):
        snap = stats()
        if any(r["status"] == "done" for r in snap["rounds"]):
            break
        time.sleep(0.05)

    # B4：同图重试，充足时限 -> 缓存接续 -> 再建一笔
    s_retry, b_retry = call(
        "POST",
        "/api/v1/sessions?objective=changes&wait_timeout=10",
        TRAP_GRAPH,
        timeout=15,
    )
    sid_retry = b_retry.get("session_id") if s_retry == 200 else None
    print(f"  同图重试建单 => HTTP {s_retry}, sid={sid_retry}")
    check("B8 重试建单 200 且方案为 TRAP changes（3 块/12）",
          s_retry == 200 and sid_retry
          and b_retry["plan"]["change_count"] == 3
          and b_retry["plan"]["farthest_distance"] == 12, str(b_retry)[:200])
    check("B9 重试是独立的新会话（与长等待者不同）", sid_retry != sid_long)
    check("B10 最终会话数 = 场景前 + 2（长等待者 + 重试；超时者 0 笔）",
          sessions_count() == count_before_b + 2,
          f"before={count_before_b} after={sessions_count()}")

    snap_b = stats()
    d_b = {k: snap_b["stats"][k] - stats_before_b[k] for k in stats_before_b}
    print(f"  场景 B 合并计数增量：{d_b}")
    check("B11 TRAP 图只开 1 轮（rounds_started +1）", d_b["rounds_started"] == 1, str(d_b))
    check("B12 TRAP 候选搜索只执行 1 次（含超时与重试）", d_b["search_runs"] == 1, str(d_b))
    check("B13 超时计数 +1", d_b["timeout_waiters"] == 1, str(d_b))
    check("B14 重试命中缓存（cache_hits +1）", d_b["cache_hits"] >= 1, str(d_b))

    # 审计侧核对：超时请求没有产生任何会话事件（通过会话列表 id 集合间接核对已在 B10）
    # 再直接核对两笔 TRAP 会话各只有一条 session_created
    for sid in (sid_long, sid_retry):
        if sid:
            s_ev, ev_body = call("GET", f"/api/v1/sessions/{sid}/events", timeout=5)
            created = [e for e in ev_body.get("events", []) if e["kind"] == "session_created"]
            check(f"B15 会话 {sid} 恰有 1 条 session_created", s_ev == 200 and len(created) == 1)

    # ===================================================================
    # 场景 C：/plan 超时 + 重试（无解桥图）
    # ===================================================================
    print("\n" + "=" * 76)
    print("场景 C：/plan 对桥图的超时退回与重试接续")
    print("=" * 76)
    stats_before_c = stats()["stats"]
    s_to_c, b_to_c = call(
        "POST", "/api/v1/plan?objective=changes&wait_timeout=0.3", BRIDGE_GRAPH, timeout=10
    )
    print(f"  桥图短时限 plan => HTTP {s_to_c} {b_to_c.get('error')}")
    check("C1 /plan 超时同样返回 504 plan_wait_timeout",
          s_to_c == 504 and b_to_c.get("error") == "plan_wait_timeout")

    # 等第一轮完成后重试（给足时限；若轮次仍在跑也会直接挂接等待）
    s_re_c, b_re_c = call(
        "POST", "/api/v1/plan?objective=changes&wait_timeout=10", BRIDGE_GRAPH, timeout=15
    )
    print(f"  桥图重试 plan => HTTP {s_re_c}, feasible={b_re_c.get('feasible')}")
    check("C2 重试 /plan 200 且桥图仍 feasible=false、留用原牌",
          s_re_c == 200 and b_re_c.get("feasible") is False
          and b_re_c.get("final_arrows") == BRIDGE_GRAPH["arrows"], str(b_re_c)[:200])

    snap_c = stats()
    d_c = {k: snap_c["stats"][k] - stats_before_c[k] for k in stats_before_c}
    print(f"  场景 C 合并计数增量：{d_c}")
    check("C3 桥图只开 1 轮搜索（超时+重试共享）",
          d_c["rounds_started"] == 1 and d_c["search_runs"] == 1, str(d_c))
    check("C4 全局超时计数累计 >= 2", snap_c["stats"]["timeout_waiters"] >= 2)

    # ===================================================================
    # 汇总
    # ===================================================================
    print("\n" + "=" * 76)
    failed = [name for name, ok, _ in CHECKS if not ok]
    print(f"并发合并自检：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项通过")
    print(f"最终协调器计数：{stats()['stats']}")
    if failed:
        print("失败项：" + "；".join(failed))
        return 1
    print("全部并发合并场景符合预期。可打开 " + BASE + "/docs 手动体验 "
          "wait_timeout 与 /api/v1/coordinator/stats（Docker Compose 默认端口为 8000）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
