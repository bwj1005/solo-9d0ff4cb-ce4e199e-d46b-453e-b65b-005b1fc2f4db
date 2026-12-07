"""Flask API 端到端测试：会话创建、逐步确认、失败重排、掉线事件、阻断。"""

import copy
import json

import pytest

from app.planner import example_configs
from app.server import create_app


@pytest.fixture()
def client():
    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def post_json(client, path, payload):
    return client.post(path, data=json.dumps(payload), content_type="application/json")


def standard():
    return copy.deepcopy(example_configs()["standard"])


def drive_active_steps(client, sid, max_steps=60):
    """按 API 返回的当前活动步骤依次确认成功，直到完成；返回最后一个会话视图。"""
    for _ in range(max_steps):
        resp = client.get(f"/api/sessions/{sid}")
        assert resp.status_code == 200
        s = resp.get_json()["session"]
        if s["status"] == "completed" or not s["steps"]:
            return s
        active_id = s["steps"][0]["id"]
        r = client.post(
            f"/api/sessions/{sid}/confirm",
            data=json.dumps({"step_id": active_id, "outcome": "success", "detail": "自测确认"}),
            content_type="application/json",
        )
        assert r.status_code == 200, r.get_data(as_text=True)
        s = r.get_json()["session"]
    raise AssertionError("超过最大步骤数仍未完成")


# ---------------------------------------------------------------------------
# 基础接口
# ---------------------------------------------------------------------------

def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.get_json()["status"] == "running"


def test_index_page_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "etcd 成员换机助手".encode("utf-8") in r.data
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/styles.css").status_code == 200


def test_examples_list_and_detail(client):
    r = client.get("/api/examples")
    keys = {e["key"] for e in r.get_json()["examples"]}
    assert {"standard", "capacity_blocked", "quorum_blocked", "rack_concentration"} <= keys
    r2 = client.get("/api/examples/standard")
    assert r2.status_code == 200
    assert len(r2.get_json()["machines"]) == 6
    assert client.get("/api/examples/nope").status_code == 404


def test_preview_endpoint(client):
    r = post_json(client, "/api/plan/preview", standard())
    assert r.status_code == 200
    data = r.get_json()
    assert data["feasible"] is True and len(data["steps"]) == 12


def test_invalid_config_returns_400(client):
    cfg = standard()
    cfg["machines"] = cfg["machines"] * 2  # 12 台 > 8
    r = post_json(client, "/api/sessions", cfg)
    assert r.status_code == 400
    assert r.get_json()["error"]["code"] == "INVALID_CONFIG"


def test_session_not_found(client):
    assert client.get("/api/sessions/deadbeef").status_code == 404


# ---------------------------------------------------------------------------
# Happy path 全流程
# ---------------------------------------------------------------------------

def test_create_and_complete_standard_session(client):
    r = post_json(client, "/api/sessions", standard())
    assert r.status_code == 201, r.get_data(as_text=True)
    s = r.get_json()["session"]
    sid = s["id"]
    assert s["status"] == "running"
    assert len(s["steps"]) == 12
    assert s["steps"][0]["status"] == "active"
    assert s["steps"][1]["status"] == "pending"

    final = drive_active_steps(client, sid)
    assert final["status"] == "completed"
    assert final["counts"]["completed_steps"] == 12
    assert final["counts"]["pending_steps"] == 0
    assert final["metrics"]["voters_total"] == 3
    assert final["metrics"]["voters_online"] == 3
    assert final["metrics"]["quorum_ok"] is True
    assert all(row["safe"] for row in final["rack_fault"])
    # 最终每机架 1 台新机占位、1 个机位空闲
    assert [(r["used"], r["capacity"]) for r in final["occupancy"]] == [(1, 2), (1, 2), (1, 2)]
    # 机器视图角色正确
    roles = {m["id"]: m["runtime"]["role"] for m in final["machines"]}
    assert roles["new-a2"] == "voting"
    assert roles["old-a1"] == "removed"


def test_out_of_order_confirm_rejected_and_old_done_id_rejected(client):
    s = post_json(client, "/api/sessions", standard()).get_json()["session"]
    sid = s["id"]
    first_id = s["steps"][0]["id"]
    second_id = s["steps"][1]["id"]

    # 不能提前确认第二步
    r = client.post(
        f"/api/sessions/{sid}/confirm",
        data=json.dumps({"step_id": second_id, "outcome": "success"}),
        content_type="application/json",
    )
    assert r.status_code == 409
    assert r.get_json()["error"]["code"] == "STEP_NOT_ACTIVE"

    # 正常确认第一步
    r = client.post(
        f"/api/sessions/{sid}/confirm",
        data=json.dumps({"step_id": first_id, "outcome": "success", "detail": "加入成功"}),
        content_type="application/json",
    )
    assert r.status_code == 200
    s2 = r.get_json()["session"]
    # 第一步进入 completed，id 不再可确认
    r2 = client.post(
        f"/api/sessions/{sid}/confirm",
        data=json.dumps({"step_id": first_id, "outcome": "success"}),
        content_type="application/json",
    )
    assert r2.status_code == 409
    assert r2.get_json()["error"]["code"] == "STEP_SUPERSEDED"
    # 第二步现在是活动步骤，其 id 保持稳定（成功推进不重排）
    assert s2["steps"][0]["id"] == second_id


def test_invalid_outcome_rejected(client):
    s = post_json(client, "/api/sessions", standard()).get_json()["session"]
    r = client.post(
        f"/api/sessions/{s['id']}/confirm",
        data=json.dumps({"step_id": s["steps"][0]["id"], "outcome": "maybe"}),
        content_type="application/json",
    )
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# 追平失败 -> 保留状态/占位 -> 旧步骤失效 -> 重试完成
# ---------------------------------------------------------------------------

def test_catchup_failure_invalidates_step_and_replans(client):
    s = post_json(client, "/api/sessions", standard()).get_json()["session"]
    sid = s["id"]

    # 完成 add_learner（第 1 步）
    add_id = s["steps"][0]["id"]
    r = client.post(f"/api/sessions/{sid}/confirm",
                    data=json.dumps({"step_id": add_id, "outcome": "success"}),
                    content_type="application/json")
    assert r.status_code == 200
    s = r.get_json()["session"]
    catchup_step = s["steps"][0]
    assert catchup_step["kind"] == "wait_catchup"
    old_catchup_id = catchup_step["id"]

    # 上报追平失败
    r = client.post(f"/api/sessions/{sid}/confirm",
                    data=json.dumps({"step_id": old_catchup_id, "outcome": "failed",
                                     "detail": "applied index 停滞，无快照进度"}),
                    content_type="application/json")
    assert r.status_code == 200
    s = r.get_json()["session"]
    assert s["status"] == "running"
    # 归档中包含失败步骤与被取代的后续步骤
    archived_ids = {a["id"] for a in s["archive_steps"]}
    assert old_catchup_id in archived_ids
    failed_records = [a for a in s["archive_steps"] if a["id"] == old_catchup_id]
    assert failed_records[0]["archived_status"] == "failed"
    # 新路线首步是新的追平重试步骤（新 id），旧 id 不可再确认
    new_catchup = s["steps"][0]
    assert new_catchup["kind"] == "wait_catchup"
    assert new_catchup["id"] != old_catchup_id
    assert "第 2 次尝试" in new_catchup["title"]

    r = client.post(f"/api/sessions/{sid}/confirm",
                    data=json.dumps({"step_id": old_catchup_id, "outcome": "success"}),
                    content_type="application/json")
    assert r.status_code == 409
    assert r.get_json()["error"]["code"] == "STEP_SUPERSEDED"

    # 实际状态保留：new-a2 仍是 learner 且占机位
    na = next(m for m in s["machines"] if m["id"] == "new-a2")
    assert na["runtime"]["role"] == "learner"
    assert na["occupies"] is True
    ra = next(r for r in s["occupancy"] if r["rack_id"] == "ra")
    assert ra["used"] == 2

    # 用新步骤继续走完整个会话
    final = drive_active_steps(client, sid)
    assert final["status"] == "completed"
    # 失败尝试留在审计/归档里
    assert any(e["type"] == "step_failed" for e in final["log"])


def test_add_failure_then_retry_completes(client):
    s = post_json(client, "/api/sessions", standard()).get_json()["session"]
    sid = s["id"]
    first_id = s["steps"][0]["id"]
    r = client.post(f"/api/sessions/{sid}/confirm",
                    data=json.dumps({"step_id": first_id, "outcome": "failed", "detail": "peer 端口不通"}),
                    content_type="application/json")
    s2 = r.get_json()["session"]
    assert s2["steps"][0]["kind"] == "add_learner"
    assert s2["steps"][0]["id"] != first_id
    # 加入失败 => 新机未占位
    na = next(m for m in s2["machines"] if m["id"] == "new-a2")
    assert na["occupies"] is False and na["runtime"]["joined"] is False
    final = drive_active_steps(client, sid)
    assert final["status"] == "completed"


# ---------------------------------------------------------------------------
# 成员掉线事件 -> 重排；阻断会话 -> 恢复 -> 可完成
# ---------------------------------------------------------------------------

def test_member_offline_event_reorders_remaining(client):
    s = post_json(client, "/api/sessions", standard()).get_json()["session"]
    sid = s["id"]
    # 先确认 A 的加入，制造半完成单元
    client.post(f"/api/sessions/{sid}/confirm",
                data=json.dumps({"step_id": s["steps"][0]["id"], "outcome": "success"}),
                content_type="application/json")

    r = client.post(f"/api/sessions/{sid}/events",
                    data=json.dumps({"type": "member_offline", "machine_id": "old-b1",
                                     "detail": "B1 宿主宕机"}),
                    content_type="application/json")
    assert r.status_code == 200
    s2 = r.get_json()["session"]
    assert s2["status"] == "running"
    # 重排后首个动作应是 B 单元的加入（先处理掉线机架对应的替换）
    assert s2["steps"][0]["unit_id"] == "new-b2"
    assert s2["steps"][0]["kind"] == "add_learner"
    # 旧路线步骤全部归档失效
    assert len(s2["archive_steps"]) >= 1
    # 掉线状态体现在指标上
    assert s2["metrics"]["voters_online"] == 2
    # 继续走完
    final = drive_active_steps(client, sid)
    assert final["status"] == "completed"
    assert final["metrics"]["voters_online"] == 3  # 掉线旧 B 被在线新 B 替换


def test_blocked_quorum_session_recovers_via_event(client):
    cfg = copy.deepcopy(example_configs()["quorum_blocked"])
    s = post_json(client, "/api/sessions", cfg).get_json()["session"]
    sid = s["id"]
    assert s["status"] == "blocked"
    assert s["steps"] == []
    assert any(b["code"] == "quorum" for b in s["blockers"])

    # 阻断状态下确认被拒绝
    r = client.post(f"/api/sessions/{sid}/confirm",
                    data=json.dumps({"step_id": "whatever", "outcome": "success"}),
                    content_type="application/json")
    assert r.status_code == 409
    assert r.get_json()["error"]["code"] == "SESSION_BLOCKED"

    # 恢复两台离线成员
    for mid in ("old-b1", "old-c1"):
        r = client.post(f"/api/sessions/{sid}/events",
                        data=json.dumps({"type": "member_online", "machine_id": mid}),
                        content_type="application/json")
        assert r.status_code == 200
    s2 = r.get_json()["session"]
    assert s2["status"] == "running"
    assert len(s2["steps"]) == 12

    final = drive_active_steps(client, sid)
    assert final["status"] == "completed"


def test_capacity_blocked_session_reports_reason_and_stays_blocked(client):
    cfg = copy.deepcopy(example_configs()["capacity_blocked"])
    s = post_json(client, "/api/sessions", cfg).get_json()["session"]
    sid = s["id"]
    assert s["status"] == "blocked"
    assert any(b["code"] == "capacity" for b in s["blockers"])
    # 手动重排仍是结构性机位冲突，保持阻断
    r = client.post(f"/api/sessions/{sid}/replan")
    assert r.status_code == 200
    assert r.get_json()["session"]["status"] == "blocked"


def test_manual_replan_archives_and_rebuilds(client):
    s = post_json(client, "/api/sessions", standard()).get_json()["session"]
    old_active = s["steps"][0]["id"]
    r = client.post(f"/api/sessions/{s['id']}/replan")
    s2 = r.get_json()["session"]
    assert s2["rev"] == s["rev"] + 1
    assert s2["steps"][0]["id"] != old_active
    assert any(a["id"] == old_active for a in s2["archive_steps"])


def test_event_validation(client):
    s = post_json(client, "/api/sessions", standard()).get_json()["session"]
    r = client.post(f"/api/sessions/{s['id']}/events",
                    data=json.dumps({"type": "bogus", "machine_id": "old-a1"}),
                    content_type="application/json")
    assert r.status_code == 400
    r2 = client.post(f"/api/sessions/{s['id']}/events",
                     data=json.dumps({"type": "member_offline", "machine_id": "ghost"}),
                     content_type="application/json")
    assert r2.status_code == 400
