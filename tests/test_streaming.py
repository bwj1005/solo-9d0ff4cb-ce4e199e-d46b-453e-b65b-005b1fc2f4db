"""流式回执专项测试：

- 头部（ok/error/receipt）先于冗长明细到达；
- 完整响应仍是一份合法 JSON，与 GET 会话视图一致（原客户端照常读取）；
- 回执快照与后续操作隔离（状态/计数/归档明细以本次操作处理完毕时为准）；
- 生成回执的额外内存不随归档条数增长；
- 慢回执未发完时，同一会话仍可处理新操作（真实 socket 交错验证）。
"""

import copy
import http.client
import json
import threading
import tracemalloc

import pytest
from werkzeug.serving import make_server
from werkzeug.test import EnvironBuilder

from app.planner import example_configs
from app.server import (
    STORE,
    STORE_LOCK,
    _snapshot_view,
    _stream_snapshot_json,
    create_app,
)

SESSION_MARK = b',"session":'


@pytest.fixture()
def app():
    app = create_app()
    app.config["TESTING"] = True
    return app


@pytest.fixture()
def client(app):
    with app.test_client() as c:
        yield c


def standard():
    return copy.deepcopy(example_configs()["standard"])


def post_json(client, path, payload):
    return client.post(path, data=json.dumps(payload), content_type="application/json")


def create_standard_session(client):
    r = post_json(client, "/api/sessions", standard())
    assert r.status_code == 201, r.get_data(as_text=True)
    return r.get_json()["session"]


def post_stream(app, path, payload):
    """直接调用 WSGI 应用，返回 (响应迭代器, 元信息)，逐块消费流式响应。"""
    env = EnvironBuilder(path=path, method="POST", json=payload).get_environ()
    captured = {}

    def start_response(status, headers, exc_info=None):
        captured["status"] = status
        captured["headers"] = dict(headers)

    app_iter = app.wsgi_app(env, start_response)
    return app_iter, captured


# ---------------------------------------------------------------------------
# 头部优先 + 完整 JSON 一致
# ---------------------------------------------------------------------------

def test_confirm_head_arrives_in_first_chunk_and_full_json_matches_get(app, client):
    s = create_standard_session(client)
    sid = s["id"]
    step1 = s["steps"][0]["id"]

    it, meta = post_stream(app, f"/api/sessions/{sid}/confirm",
                           {"step_id": step1, "outcome": "success", "detail": "已加入"})
    first = next(it)
    # 第一块就包含完整头部与 session 边界标记：网页无需等待归档明细
    assert SESSION_MARK in first
    head = json.loads(first.decode("utf-8").split(',"session":')[0] + "}")
    assert meta["status"].startswith("200")
    assert head["ok"] is True
    receipt = head["receipt"]
    assert receipt["accepted"] is True
    assert receipt["op"] == "confirm"
    assert receipt["op_seq"] == 1
    assert receipt["counts"]["completed_steps"] == 1
    # 处理后的当前步骤随头部一起到达
    assert receipt["current_step"]["kind"] == "wait_catchup"
    assert receipt["current_step"]["status"] == "active"
    assert "已确认" in receipt["summary"]

    # 收齐完整正文：仍是一份合法 JSON，session 与 GET 视图完全一致
    body = first + b"".join(it)
    full = json.loads(body.decode("utf-8"))
    assert set(full.keys()) == {"ok", "receipt", "session"}
    view = client.get(f"/api/sessions/{sid}").get_json()["session"]
    assert full["session"] == view
    assert full["session"]["counts"]["completed_steps"] == 1


def test_rejection_head_carries_reason_before_session(app, client):
    s = create_standard_session(client)
    sid = s["id"]

    it, meta = post_stream(app, f"/api/sessions/{sid}/confirm",
                           {"step_id": "step-不存在的id", "outcome": "success"})
    first = next(it)
    assert meta["status"].startswith("409")
    assert SESSION_MARK in first
    # 拒绝原因出现在 session 明细之前
    assert first.index(b'"error"') < first.index(SESSION_MARK)
    head = json.loads(first.decode("utf-8").split(',"session":')[0] + "}")
    assert head["ok"] is False
    assert head["error"]["code"] == "STEP_SUPERSEDED"
    assert "不属于当前路线图" in head["error"]["message"]
    assert head["receipt"]["accepted"] is False
    # 完整回执随后可正常收齐，会话未被破坏
    body = first + b"".join(it)
    full = json.loads(body.decode("utf-8"))
    assert len(full["session"]["steps"]) == 12
    assert full["session"]["status"] == "running"


def test_event_response_keeps_top_level_changed_for_legacy_clients(app, client):
    s = create_standard_session(client)
    sid = s["id"]
    it, meta = post_stream(app, f"/api/sessions/{sid}/events",
                           {"type": "member_offline", "machine_id": "old-b1"})
    body = b"".join(it)
    full = json.loads(body.decode("utf-8"))
    assert meta["status"].startswith("200")
    assert full["changed"] is True  # 原 API 客户端读取的顶层字段保留
    assert full["receipt"]["op"] == "event"
    assert full["receipt"]["changed"] is True
    assert full["session"]["metrics"]["voters_online"] == 2


def test_op_seq_monotonic_across_operations(client):
    s = create_standard_session(client)
    sid = s["id"]
    assert s["op_seq"] == 0

    r = post_json(client, f"/api/sessions/{sid}/confirm",
                  {"step_id": s["steps"][0]["id"], "outcome": "success"})
    assert r.get_json()["receipt"]["op_seq"] == 1

    r = post_json(client, f"/api/sessions/{sid}/events",
                  {"type": "member_offline", "machine_id": "old-c1"})
    assert r.get_json()["receipt"]["op_seq"] == 2

    r = client.post(f"/api/sessions/{sid}/replan")
    assert r.get_json()["receipt"]["op_seq"] == 3

    r = post_json(client, f"/api/sessions/{sid}/confirm",
                  {"step_id": "bogus", "outcome": "success"})
    assert r.status_code == 409
    assert r.get_json()["receipt"]["op_seq"] == 4

    view = client.get(f"/api/sessions/{sid}").get_json()["session"]
    assert view["op_seq"] == 4


# ---------------------------------------------------------------------------
# 快照一致性：回执以本次操作处理完毕时为准
# ---------------------------------------------------------------------------

def test_snapshot_isolated_from_later_archive_and_completed_growth(client):
    s = create_standard_session(client)
    sid = s["id"]
    # 先手动重排一次，造出 12 条真实归档
    r = client.post(f"/api/sessions/{sid}/replan")
    assert r.status_code == 200

    with STORE_LOCK:
        sess = STORE[sid]
        snap = _snapshot_view(sess)
        base_archived = snap["counts"]["archived_steps"]
        base_completed = snap["counts"]["completed_steps"]
        assert base_archived == 12
        # 快照之后，模拟后续操作向只增列表追加条目
        template = sess["archive"][0]
        sess["archive"].extend(dict(template, id=f"later-{i}") for i in range(30))
        sess["completed"].append(dict(template, id="later-done"))

    text = "".join(_stream_snapshot_json(snap))
    view = json.loads(text)
    # 回执中的计数与归档明细仍以快照（操作处理完毕）时为准
    assert view["counts"]["archived_steps"] == base_archived
    assert view["counts"]["completed_steps"] == base_completed
    assert len(view["archive_steps"]) == base_archived
    assert len(view["completed_steps"]) == base_completed
    assert all(not a["id"].startswith("later-") for a in view["archive_steps"])


def test_receipt_stream_memory_does_not_grow_with_archive_size(client):
    s = create_standard_session(client)
    sid = s["id"]
    client.post(f"/api/sessions/{sid}/replan")  # 造 12 条真实归档作为模板

    def measure(archive_n):
        with STORE_LOCK:
            sess = STORE[sid]
            template = sess["archive"][0]
            sess["archive"] = [dict(template, id=f"a-{i}") for i in range(archive_n)]
            tracemalloc.start()
            snap = _snapshot_view(sess)
            total = 0
            for chunk in _stream_snapshot_json(snap):
                total += len(chunk)
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        return peak, total

    peak_small, out_small = measure(300)
    peak_large, out_large = measure(2400)

    # 输出体量确实随归档条数增长
    assert out_large > out_small * 4
    # 但生成回执的峰值额外内存不随归档条数增长（留 256KiB 余量吸收噪声）
    assert peak_large < peak_small + 256 * 1024
    # 且峰值远小于输出体量（证明没有整体缓冲回执正文）
    assert peak_large < out_large // 8


# ---------------------------------------------------------------------------
# 慢回执 + 交错操作（真实 socket，线程化服务）
# ---------------------------------------------------------------------------

@pytest.fixture()
def live_server():
    app = create_app()
    app.config["TESTING"] = True
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        thread.join(timeout=5)


def http_post(port, path, payload):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    conn.request("POST", path, body=json.dumps(payload),
                 headers={"Content-Type": "application/json"})
    return conn, conn.getresponse()


def read_all(resp):
    parts = []
    while True:
        chunk = resp.read1(65536)
        if not chunk:
            break
        parts.append(chunk)
    return b"".join(parts)


class SlowReader:
    """慢速消费响应流：先读到头部标记为止，稍后再收齐正文。"""

    def __init__(self, resp):
        self.resp = resp
        self.buf = b""

    def read_until_head(self):
        while SESSION_MARK not in self.buf:
            chunk = self.resp.read1(65536)
            if not chunk:
                raise AssertionError("响应流在头部标记前结束")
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


def test_slow_receipt_allows_interleaved_ops_and_keeps_snapshot(live_server):
    port = live_server

    # 创建标准会话
    conn, resp = http_post(port, "/api/sessions", standard())
    assert resp.status == 201
    created = json.loads(read_all(resp).decode("utf-8"))
    conn.close()
    sid = created["session"]["id"]

    # 100 次手动重排，造 1200 条归档（回执正文约 2MB，传输足够慢）
    for _ in range(100):
        conn, resp = http_post(port, f"/api/sessions/{sid}/replan", {})
        assert resp.status == 200
        read_all(resp)
        conn.close()

    # 重排会重新生成步骤 id，取最新路线图的当前步骤
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    conn.request("GET", f"/api/sessions/{sid}")
    cur = json.loads(read_all(conn.getresponse()).decode("utf-8"))
    conn.close()
    assert cur["session"]["counts"]["archived_steps"] == 1200
    step1 = cur["session"]["steps"][0]["id"]

    # —— 慢回执 1：确认第 1 步，只消费到头部 ——
    conn1, resp1 = http_post(port, f"/api/sessions/{sid}/confirm",
                             {"step_id": step1, "outcome": "success"})
    assert resp1.status == 200
    reader1 = SlowReader(resp1)
    head1 = reader1.read_until_head()
    r1 = head1["receipt"]
    assert head1["ok"] is True
    assert r1["counts"]["completed_steps"] == 1
    assert r1["counts"]["archived_steps"] == 1200
    assert r1["current_step"]["kind"] == "wait_catchup"
    step2_id = r1["current_step"]["id"]

    # —— 回执 1 尚未发完：同一会话立即处理新操作（手动重排，归档 +11）——
    conn2, resp2 = http_post(port, f"/api/sessions/{sid}/replan", {})
    assert resp2.status == 200
    full2 = json.loads(read_all(resp2).decode("utf-8"))
    conn2.close()
    assert full2["receipt"]["op_seq"] > r1["op_seq"]
    assert full2["session"]["counts"]["archived_steps"] == 1211

    # —— 收齐回执 1：状态/计数/归档明细仍以回执 1 处理完毕时为准 ——
    body1 = reader1.read_to_end()
    full1 = json.loads(body1.decode("utf-8"))
    conn1.close()
    s1 = full1["session"]
    assert s1["counts"]["completed_steps"] == 1
    assert s1["counts"]["archived_steps"] == 1200
    assert len(s1["archive_steps"]) == 1200
    # 回执 1 的当前路线仍是其确认后的路线（不被回执 2 的重排污染）
    assert s1["steps"][0]["id"] == step2_id
    assert len(s1["steps"]) == 11

    # —— 最新状态以回执 2 为准 ——
    conn3 = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    conn3.request("GET", f"/api/sessions/{sid}")
    latest = json.loads(read_all(conn3.getresponse()).decode("utf-8"))
    conn3.close()
    assert latest["session"]["counts"]["archived_steps"] == 1211
    assert latest["session"]["op_seq"] == full2["receipt"]["op_seq"]


def test_slow_rejection_head_first_over_socket(live_server):
    port = live_server
    conn, resp = http_post(port, "/api/sessions", standard())
    created = json.loads(read_all(resp).decode("utf-8"))
    conn.close()
    sid = created["session"]["id"]

    conn1, resp1 = http_post(port, f"/api/sessions/{sid}/confirm",
                             {"step_id": "stale-step-id", "outcome": "success"})
    assert resp1.status == 409
    reader = SlowReader(resp1)
    head = reader.read_until_head()
    # 拒绝原因先于完整回执到达
    assert head["ok"] is False
    assert head["error"]["code"] == "STEP_SUPERSEDED"
    assert head["receipt"]["accepted"] is False
    body = reader.read_to_end()
    full = json.loads(body.decode("utf-8"))
    assert full["session"]["counts"]["pending_steps"] == 12
    conn1.close()
