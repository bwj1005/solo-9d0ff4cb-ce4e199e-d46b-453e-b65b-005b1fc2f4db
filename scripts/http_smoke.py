#!/usr/bin/env python3
"""对运行中的服务做端到端 HTTP 冒烟（仅用标准库）。

用法：python3 scripts/http_smoke.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000
覆盖：健康检查、示例、标准场景逐步确认全完成、机位阻断、多数阻断+事件恢复。
"""

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES = []


def call(method, path, payload=None, expect_status=None):
    url = BASE + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read().decode("utf-8")
    try:
        parsed = json.loads(body) if body else None
    except json.JSONDecodeError:
        parsed = None
    if expect_status is not None and status != expect_status:
        FAILURES.append(f"{method} {path}: 期望 HTTP {expect_status}，实际 {status}，body={body[:300]}")
    return status, parsed


def check(name, condition, detail=""):
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" -- {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name + (f": {detail}" if detail else ""))


def drive_all(sid):
    for _ in range(60):
        _, data = call("GET", f"/api/sessions/{sid}")
        s = data["session"]
        if s["status"] == "completed" or not s["steps"]:
            return s
        active = s["steps"][0]["id"]
        status, data = call("POST", f"/api/sessions/{sid}/confirm",
                           {"step_id": active, "outcome": "success", "detail": "http smoke"})
        if status != 200:
            raise RuntimeError(f"confirm failed {status}: {data}")
    raise RuntimeError("too many steps")


def main():
    status, h = call("GET", "/api/health")
    check("health 200", status == 200 and h["status"] == "running", str(h))

    status, ex = call("GET", "/api/examples")
    keys = {e["key"] for e in ex["examples"]}
    check("examples 含四个场景", status == 200 and
          {"standard", "capacity_blocked", "quorum_blocked", "rack_concentration"} <= keys, str(keys))

    _, std = call("GET", "/api/examples/standard")
    status, created = call("POST", "/api/sessions", std, expect_status=201)
    s = created["session"]
    sid = s["id"]
    check("标准会话创建且 12 步", status == 201 and len(s["steps"]) == 12, f"steps={len(s['steps'])}")
    check("首步为加入 learner", s["steps"][0]["kind"] == "add_learner")

    # 乱序确认应被拒
    if len(s["steps"]) > 1:
        st, bad = call("POST", f"/api/sessions/{sid}/confirm",
                       {"step_id": s["steps"][1]["id"], "outcome": "success"}, expect_status=409)
        check("提前确认后续步骤返回 409", st == 409 and bad["error"]["code"] == "STEP_NOT_ACTIVE", str(bad))

    final = drive_all(sid)
    check("标准场景全部完成", final["status"] == "completed", final["status"])
    check("完成 12 步记录", final["counts"]["completed_steps"] == 12, str(final["counts"]))
    check("最终 3 投票 3 在线", final["metrics"]["voters_total"] == 3 and
          final["metrics"]["voters_online"] == 3, str(final["metrics"]))
    check("最终各机架故障均过半", all(r["safe"] for r in final["rack_fault"]),
          json.dumps(final["rack_fault"], ensure_ascii=False))
    check("最终机位 1/2 每机架", [(r["used"], r["capacity"]) for r in final["occupancy"]] ==
          [(1, 2), (1, 2), (1, 2)], str([(r["used"], r["capacity"]) for r in final["occupancy"]]))

    # 追平失败链路（新会话）
    _, std2 = call("GET", "/api/examples/standard")
    _, c2 = call("POST", "/api/sessions", std2, expect_status=201)
    sid2 = c2["session"]["id"]
    s0 = c2["session"]
    call("POST", f"/api/sessions/{sid2}/confirm",
         {"step_id": s0["steps"][0]["id"], "outcome": "success"})
    _, cur = call("GET", f"/api/sessions/{sid2}")
    catch_id = cur["session"]["steps"][0]["id"]
    check("加入后当前步是追平", cur["session"]["steps"][0]["kind"] == "wait_catchup")
    st, failed = call("POST", f"/api/sessions/{sid2}/confirm",
                      {"step_id": catch_id, "outcome": "failed", "detail": "smoke 追平失败"})
    check("追平失败返回 200 并重排", st == 200 and failed["session"]["steps"][0]["kind"] == "wait_catchup")
    new_id = failed["session"]["steps"][0]["id"]
    check("重试步骤使用新 id", new_id != catch_id)
    st, old = call("POST", f"/api/sessions/{sid2}/confirm",
                   {"step_id": catch_id, "outcome": "success"}, expect_status=409)
    check("旧失败步骤不可再确认", st == 409 and old["error"]["code"] == "STEP_SUPERSEDED")
    final2 = drive_all(sid2)
    check("失败重试后仍可完成", final2["status"] == "completed", final2["status"])

    # 机位阻断
    _, cap = call("GET", "/api/examples/capacity_blocked")
    _, c3 = call("POST", "/api/sessions", cap, expect_status=201)
    s3 = c3["session"]
    check("机位场景 blocked + capacity 原因", s3["status"] == "blocked" and
          any(b["code"] == "capacity" for b in s3["blockers"]), json.dumps(s3["blockers"], ensure_ascii=False))
    st, _ = call("POST", f"/api/sessions/{s3['id']}/confirm",
                 {"step_id": "x", "outcome": "success"}, expect_status=409)
    check("阻断会话确认返回 409", st == 409)

    # 多数阻断 + 事件恢复
    _, qb = call("GET", "/api/examples/quorum_blocked")
    _, c4 = call("POST", "/api/sessions", qb, expect_status=201)
    sid4 = c4["session"]["id"]
    check("多数场景初始 blocked", c4["session"]["status"] == "blocked" and
          any(b["code"] == "quorum" for b in c4["session"]["blockers"]))
    for mid in ("old-b1", "old-c1"):
        st, ev = call("POST", f"/api/sessions/{sid4}/events",
                     {"type": "member_online", "machine_id": mid})
        check(f"恢复 {mid} 事件 200", st == 200)
    check("恢复后可规划 12 步", ev["session"]["status"] == "running" and
          len(ev["session"]["steps"]) == 12, ev["session"]["status"])
    final4 = drive_all(sid4)
    check("恢复后完成换机", final4["status"] == "completed", final4["status"])

    print()
    if FAILURES:
        print(f"HTTP SMOKE FAILED: {len(FAILURES)} 项")
        for f in FAILURES:
            print(" -", f)
        sys.exit(1)
    print("HTTP SMOKE ALL PASSED")


if __name__ == "__main__":
    main()
