#!/usr/bin/env python3
"""流式回执端到端冒烟（仅用标准库，对运行中的服务）。

用法：python3 scripts/stream_smoke.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

验证点：
1. 确认/事件/重排的响应头部（ok/error/receipt）先于冗长归档明细到达；
2. 拒绝时原因随头部先到，完整回执随后收齐；
3. 回执未发完时，同一会话仍能处理新操作；
4. 每份回执的状态、计数、归档明细以本次操作处理完毕时为准；
5. 完整正文仍是一份合法 JSON（原 API 客户端照常读取）。
"""

import http.client
import json
import sys
import urllib.parse

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES = []
SESSION_MARK = b',"session":'


def check(name, condition, detail=""):
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" -- {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name + (f": {detail}" if detail else ""))


def _conn():
    parts = urllib.parse.urlparse(BASE)
    return http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=30)


def request(method, path, payload=None):
    conn = _conn()
    body = json.dumps(payload) if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    conn.request(method, path, body=body, headers=headers)
    return conn, conn.getresponse()


def read_all(resp):
    parts = []
    while True:
        chunk = resp.read1(65536)
        if not chunk:
            break
        parts.append(chunk)
    return b"".join(parts)


def call(method, path, payload=None):
    conn, resp = request(method, path, payload)
    body = read_all(resp)
    conn.close()
    return resp.status, json.loads(body.decode("utf-8")) if body else None


class SlowReader:
    def __init__(self, resp):
        self.resp = resp
        self.buf = b""

    def read_until_head(self):
        while SESSION_MARK not in self.buf:
            chunk = self.resp.read1(65536)
            if not chunk:
                raise RuntimeError("响应流在头部标记前结束")
            self.buf += chunk
        head_raw = self.buf.split(SESSION_MARK, 1)[0]
        return json.loads(head_raw.decode("utf-8") + "}")

    def read_to_end(self):
        while True:
            chunk = self.resp.read1(65536)
            if not chunk:
                break
            self.buf += chunk
        return self.buf


def main():
    status, h = call("GET", "/api/health")
    check("health 200", status == 200 and h["status"] == "running", str(h))

    _, std = call("GET", "/api/examples/standard")
    status, created = call("POST", "/api/sessions", std)
    sid = created["session"]["id"]
    check("创建标准会话", status == 201 and len(created["session"]["steps"]) == 12)

    # ---- 造 1200 条归档，让回执正文足够长 ----
    for _ in range(100):
        status, _ = call("POST", f"/api/sessions/{sid}/replan", {})
        if status != 200:
            break
    status, cur = call("GET", f"/api/sessions/{sid}")
    archived = cur["session"]["counts"]["archived_steps"]
    check("100 次重排后归档 1200 条", archived == 1200, f"archived={archived}")
    step1 = cur["session"]["steps"][0]["id"]

    # ---- 慢回执：头部先到，只含处理结果与当前步骤 ----
    conn1, resp1 = request("POST", f"/api/sessions/{sid}/confirm",
                           {"step_id": step1, "outcome": "success", "detail": "smoke 慢回执"})
    reader1 = SlowReader(resp1)
    head1 = reader1.read_until_head()
    r1 = head1.get("receipt", {})
    check("慢回执头部先到达且 ok", resp1.status == 200 and head1.get("ok") is True)
    check("头部含处理后的当前步骤", r1.get("current_step", {}).get("kind") == "wait_catchup",
          json.dumps(r1.get("current_step"), ensure_ascii=False)[:200])
    check("头部计数为本次操作完毕时（完成 1 / 归档 1200）",
          r1.get("counts", {}).get("completed_steps") == 1 and
          r1.get("counts", {}).get("archived_steps") == 1200, str(r1.get("counts")))
    step2_id = r1["current_step"]["id"]

    # ---- 回执 1 未发完：同一会话处理新操作（重排，归档 +11）----
    status2, full2 = call("POST", f"/api/sessions/{sid}/replan", {})
    check("回执未发完时同会话可处理新操作", status2 == 200 and
          full2["receipt"]["op_seq"] > r1["op_seq"],
          f"status={status2} op_seq={full2.get('receipt', {}).get('op_seq')}")
    check("回执 2 归档计数 1211", full2["session"]["counts"]["archived_steps"] == 1211,
          str(full2["session"]["counts"]))

    # ---- 收齐回执 1：快照不受回执 2 影响 ----
    body1 = reader1.read_to_end()
    conn1.close()
    full1 = json.loads(body1.decode("utf-8"))
    s1 = full1["session"]
    check("回执 1 完整正文是合法 JSON 且含 receipt/session",
          set(full1.keys()) == {"ok", "receipt", "session"})
    check("回执 1 计数停留在其处理完毕时（完成 1 / 归档 1200）",
          s1["counts"]["completed_steps"] == 1 and s1["counts"]["archived_steps"] == 1200,
          str(s1["counts"]))
    check("回执 1 归档明细 1200 条", len(s1["archive_steps"]) == 1200,
          str(len(s1["archive_steps"])))
    check("回执 1 当前路线仍是其确认后的路线", s1["steps"] and s1["steps"][0]["id"] == step2_id)

    # ---- 拒绝：原因随头部先到 ----
    conn3, resp3 = request("POST", f"/api/sessions/{sid}/confirm",
                           {"step_id": step1, "outcome": "success"})
    reader3 = SlowReader(resp3)
    head3 = reader3.read_until_head()
    check("拒绝返回 409", resp3.status == 409, str(resp3.status))
    check("拒绝原因随头部先到（STEP_SUPERSEDED）",
          head3.get("error", {}).get("code") == "STEP_SUPERSEDED" and
          head3.get("receipt", {}).get("accepted") is False, json.dumps(head3)[:200])
    body3 = reader3.read_to_end()
    conn3.close()
    full3 = json.loads(body3.decode("utf-8"))
    check("拒绝的完整回执可收齐且会话正常",
          full3["session"]["status"] == "running" and full3["session"]["counts"]["pending_steps"] == 11)

    # ---- 事件上报也走流式回执，且保留顶层 changed 字段 ----
    status4, ev = call("POST", f"/api/sessions/{sid}/events",
                       {"type": "member_offline", "machine_id": "old-b1"})
    check("事件上报 200 且保留顶层 changed", status4 == 200 and ev.get("changed") is True)
    check("事件回执含 op_seq 与当前步骤",
          ev["receipt"]["op"] == "event" and "current_step" in ev["receipt"])

    print()
    if FAILURES:
        print(f"STREAM SMOKE FAILED: {len(FAILURES)} 项")
        for f in FAILURES:
            print(" -", f)
        sys.exit(1)
    print("STREAM SMOKE ALL PASSED")


if __name__ == "__main__":
    main()
