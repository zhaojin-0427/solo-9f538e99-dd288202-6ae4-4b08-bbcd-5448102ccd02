#!/usr/bin/env python3
"""对正在运行的服务走一遍完整演示流程（仅用标准库）。

用法：
    python3 scripts/demo_flow.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

覆盖：
  1. 冲突图两种排序口径（换牌数 1/最远 104  vs  换牌数 3/最远 5）；
  2. 错序换牌被退回（TRAP 图先换 A -> C 成环，409 且原牌保留）；
  3. 按推荐顺序 D->H、C->D、A->C 逐块确认后登记封廊；
  4. 提前封廊被拒且已换牌保留（另开 TRAP 会话，只换 D 就申请封廊）；
  5. 无解桥图：feasible=false、留用原牌、封廊被拒。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# 允许从仓库根目录直接运行
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.examples import BRIDGE_GRAPH, CONFLICT_GRAPH, TRAP_GRAPH  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" —— {detail}" if detail else ""))


def call(method: str, path: str, payload: dict | None = None):
    url = BASE + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body}


def wait_health(retries: int = 30) -> None:
    for _ in range(retries):
        try:
            status, body = call("GET", "/api/v1/health")
            if status == 200 and body.get("status") == "ok":
                print(f"服务就绪：{BASE}（health={body}）\n")
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    raise SystemExit(f"服务在 {BASE} 等待健康检查超时")


def main() -> int:
    wait_health()

    # ---- 1. 冲突图：两种目标 -------------------------------------------------
    print("=" * 72)
    print("场景 1：换牌数与最远步行距离冲突的图")
    print("=" * 72)
    s_chg, p_chg = call("POST", "/api/v1/plan?objective=changes", CONFLICT_GRAPH)
    s_dist, p_dist = call("POST", "/api/v1/plan?objective=distance", CONFLICT_GRAPH)
    print(f"  changes 口径: HTTP {s_chg}, 换牌 {p_chg.get('change_count')} 块, "
          f"最远 {p_chg.get('farthest_distance')}, 步骤 "
          f"{[s['fork'] + ':' + s['from'] + '->' + s['to'] for s in p_chg.get('ordered_steps', [])]}")
    print(f"  distance 口径: HTTP {s_dist}, 换牌 {p_dist.get('change_count')} 块, "
          f"最远 {p_dist.get('farthest_distance')}, 步骤 "
          f"{[s['fork'] + ':' + s['from'] + '->' + s['to'] for s in p_dist.get('ordered_steps', [])]}")
    check("冲突图 changes 最优=1块/104",
          s_chg == 200 and p_chg["change_count"] == 1 and p_chg["farthest_distance"] == 104)
    check("冲突图 distance 最优=3块/5",
          s_dist == 200 and p_dist["change_count"] == 3 and p_dist["farthest_distance"] == 5)
    check("两种口径确实给出不同方案",
          p_chg["final_arrows"] != p_dist["final_arrows"])

    # ---- 2. 错序换牌 + 正确流程 + 封廊 --------------------------------------
    print("\n" + "=" * 72)
    print("场景 2：错序换牌被退回，按推荐顺序逐块确认后封廊（TRAP 图）")
    print("=" * 72)
    _, sess = call("POST", "/api/v1/sessions", TRAP_GRAPH)
    sid = sess["session_id"]
    print(f"  会话 {sid}")

    _, signs = call("GET", f"/api/v1/sessions/{sid}/signs")
    changeable = [s["fork"] for s in signs["changeable_signs"]]
    print(f"  当前能换的牌：{changeable}；推荐下一步：{signs['recommended_next']}")
    check("初始只有 D 可安全先换", changeable == ["D"], str(changeable))

    s_bad, bad = call("POST", f"/api/v1/sessions/{sid}/signs/A/confirm", {"target": "C"})
    print(f"  错序尝试 A->C => HTTP {s_bad} {bad.get('error')}: {bad.get('message', '')[:80]}")
    check("错序 A->C 被 409 退回", s_bad == 409 and bad.get("error") == "change_rolled_back")
    check("退回响应列出不可达岔口", set(bad.get("unreachable_forks", [])) == {"A", "C", "D"})

    _, view = call("GET", f"/api/v1/sessions/{sid}")
    check("退回后现场 A 仍是 H（SQLite 未改写）", view["arrows"]["A"] == "H", str(view["arrows"]))

    for fork, target in [("D", "H"), ("C", "D"), ("A", "C")]:
        s, r = call("POST", f"/api/v1/sessions/{sid}/signs/{fork}/confirm", {"target": target})
        print(f"  确认 {fork} -> {target}: HTTP {s} "
              f"{'applied=' + str(r.get('applied')) if s == 200 else r.get('message', r)}")
        check(f"正确换牌 {fork}->{target} 通过", s == 200, str(r)[:200])

    _, view = call("GET", f"/api/v1/sessions/{sid}")
    print(f"  最终箭头 {view['arrows']}，seal_ready={view['seal_ready']}，"
          f"最远 {view['evaluation']['farthest_distance']}")
    check("最终全部可达且绕开封廊", view["seal_ready"] is True)

    s_seal, seal = call("POST", f"/api/v1/sessions/{sid}/seal", {"operator": "demo-馆员"})
    print(f"  登记封廊 => HTTP {s_seal}: change_count="
          f"{seal.get('seal_record', {}).get('change_count')}, "
          f"farthest={seal.get('seal_record', {}).get('farthest_distance')}")
    check("满足条件后封廊登记成功", s_seal == 200 and seal.get("seal_record", {}).get("all_routes_bypass_sealed"))

    # ---- 3. 提前封廊，拒绝且保留已换牌 --------------------------------------
    print("\n" + "=" * 72)
    print("场景 3：提前封廊被退回，已换的 D 牌保留")
    print("=" * 72)
    _, sess2 = call("POST", "/api/v1/sessions", TRAP_GRAPH)
    sid2 = sess2["session_id"]
    s1, r1 = call("POST", f"/api/v1/sessions/{sid2}/signs/D/confirm", {"target": "H"})
    print(f"  仅换第一块 D->H: HTTP {s1}")
    check("第一块 D 换牌确认成功", s1 == 200)

    s_early, early = call("POST", f"/api/v1/sessions/{sid2}/seal", {"operator": "心急馆员"})
    codes = [x.get("code") for x in early.get("reasons", [])]
    print(f"  提前申请封廊 => HTTP {s_early} {early.get('error')}，原因 {codes}")
    check("提前封廊被 409 拒绝", s_early == 409 and early.get("error") == "seal_rejected")
    check("拒绝原因包含路线使用待封走廊", "route_uses_sealed_corridor" in codes)
    check("退回申请声明保留已换牌", early.get("changes_preserved") is True)

    _, view2 = call("GET", f"/api/v1/sessions/{sid2}")
    print(f"  退回后现场箭头：{view2['arrows']}")
    check("已换的 D->H 仍然保留", view2["arrows"]["D"] == "H")
    check("会话仍为 active", view2["status"] == "active")

    # ---- 4. 无解桥图 ---------------------------------------------------------
    print("\n" + "=" * 72)
    print("场景 4：待封走廊是唯一通道 -> 无方案，留用原牌")
    print("=" * 72)
    _, sess3 = call("POST", "/api/v1/sessions", BRIDGE_GRAPH)
    sid3 = sess3["session_id"]
    _, view3 = call("GET", f"/api/v1/sessions/{sid3}")
    print(f"  feasible={view3['plan']['feasible']}，留用箭头 {view3['arrows']}")
    check("无解图 feasible=false", view3["plan"]["feasible"] is False)
    check("留用原牌", view3["arrows"] == BRIDGE_GRAPH["arrows"])

    s_seal3, seal3 = call("POST", f"/api/v1/sessions/{sid3}/seal", {})
    print(f"  申请封廊 => HTTP {s_seal3} {seal3.get('error')}")
    check("无解图封廊登记被拒", s_seal3 == 409 and seal3.get("error") == "seal_rejected")

    # ---- 汇总 ---------------------------------------------------------------
    print("\n" + "=" * 72)
    failed = [name for name, ok, _ in CHECKS if not ok]
    print(f"演示自检：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项通过")
    if failed:
        print("失败项：" + "；".join(failed))
        return 1
    print("全部演示流程符合预期。可打开 http://localhost:8000/docs 继续手动操作。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
