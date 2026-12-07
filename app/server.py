"""etcd 换机助手 Flask 应用。

只提供离线 Web 工作台与 JSON API：应用本身不连接 etcd，步骤中的 etcdctl 命令
是给值班员执行的 Runbook；值班员在页面上逐步确认实际结果，服务端据此维护
“实际成员关系 + 机位占位”的会话状态，并在失败/掉线时重新规划。

会话保存在进程内存中（单 worker + 线程模式，见 docker-compose / Dockerfile），
重启容器即清空；这对一次性离线换机会话是可接受的。
"""

from __future__ import annotations

import json
import secrets
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Optional

from flask import Flask, Response, jsonify, render_template, request

from . import planner as P

# ---------------------------------------------------------------------------
# 内存会话存储
# ---------------------------------------------------------------------------

STORE: Dict[str, Dict[str, Any]] = {}
STORE_LOCK = threading.RLock()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_session_id() -> str:
    return secrets.token_hex(8)


def _new_step_id(sess: Dict[str, Any], index: int) -> str:
    return f"step-{sess['id'][:8]}-r{sess['rev']}-{index + 1:02d}"


def _log(sess: Dict[str, Any], entry: Dict[str, Any]) -> None:
    entry.setdefault("ts", _now())
    sess["log"].append(entry)
    # 审计日志只保留最近 200 条，避免长时间重试无限增长
    if len(sess["log"]) > 200:
        del sess["log"][: len(sess["log"]) - 200]


# ---------------------------------------------------------------------------
# 规划 -> 会话步骤
# ---------------------------------------------------------------------------

def _make_step_record(sess: Dict[str, Any], action: Dict[str, Any], index: int) -> Dict[str, Any]:
    key = f"{action['unit_id']}:{action['kind']}"
    attempt = int(sess.get("attempts", {}).get(key, 0))
    title = action["title"]
    if attempt > 0:
        title = f"{title}（第 {attempt + 1} 次尝试）"
    return {
        "id": _new_step_id(sess, index),
        "kind": action["kind"],
        "title": title,
        "command": action["command"],
        "detail": action["detail"],
        "preconditions": action.get("preconditions", []),
        "effect": action.get("effect", ""),
        "manual_gate": bool(action.get("manual_gate")),
        "unit_id": action["unit_id"],
        "new_id": action["new_id"],
        "old_id": action["old_id"],
        "new_name": action["new_name"],
        "old_name": action["old_name"],
        "seq": action.get("seq", index + 1),
        "checks": action.get("checks", []),
        "warnings": action.get("warnings", []),
        "metrics_before": action.get("metrics_before"),
        "metrics_after": action.get("metrics_after"),
        "attempt": attempt,
    }


def _archive_upcoming(sess: Dict[str, Any], status: str, reason: str) -> None:
    """把当前路线图中所有未完成步骤移入归档（失效步骤不可再确认）。"""
    for step in sess.get("steps", []):
        archived = dict(step)
        archived["archived_status"] = status  # superseded | failed
        archived["archived_reason"] = reason
        archived["archived_at"] = _now()
        sess["archive"].append(archived)
    sess["steps"] = []


def _rebuild(sess: Dict[str, Any], reason: str) -> P.Dict[str, Any]:
    """基于 sess['state'] 的实际状态重新生成剩余路线图。"""
    sess["rev"] += 1
    result = P.plan_remaining(sess["config"], sess["state"])
    sess["plan_order"] = result.get("order", [])
    sess["plan_score"] = result.get("score")
    sess["plan_candidate_count"] = result.get("candidate_count")

    if result["feasible"]:
        sess["steps"] = [_make_step_record(sess, a, i) for i, a in enumerate(result["steps"])]
        sess["blockers"] = []
        sess["status"] = "completed" if not sess["steps"] else "running"
        _log(
            sess,
            {
                "type": "plan_rebuilt",
                "reason": reason,
                "rev": sess["rev"],
                "feasible": True,
                "step_count": len(sess["steps"]),
                "order": result.get("order", []),
            },
        )
    else:
        sess["steps"] = []
        sess["blockers"] = result.get("blockers", [])
        sess["status"] = "blocked"
        _log(
            sess,
            {
                "type": "plan_blocked",
                "reason": reason,
                "rev": sess["rev"],
                "blockers": [b["title"] for b in sess["blockers"]],
            },
        )
    return result


def create_session(config_raw: Dict[str, Any]) -> Dict[str, Any]:
    config = P.normalize_config(config_raw)
    sess: Dict[str, Any] = {
        "id": _new_session_id(),
        "created_at": _now(),
        "rev": 0,
        "op_seq": 0,  # 每次确认/事件/重排处理时 +1，回执携带，用于客户端丢弃迟到回执
        "config": config,
        "state": P.initial_runtime(config),
        "completed": [],
        "steps": [],
        "archive": [],
        "log": [],
        "blockers": [],
        "attempts": {},
        "status": "running",
        "plan_order": [],
        "plan_score": None,
    }
    STORE[sess["id"]] = sess
    _rebuild(sess, "create")
    _log(sess, {"type": "session_created", "machine_count": len(config["machines"])})
    return sess


# ---------------------------------------------------------------------------
# 视图序列化：快照 + 物化 + 流式回执
# ---------------------------------------------------------------------------
#
# 设计要点（对应「慢回执」优化）：
#
# * ``_snapshot_view`` 在 STORE_LOCK 内、本次操作处理完毕时调用，捕获一致的
#   会话视图快照。``completed`` / ``archive`` 是只增列表（条目追加后不再修改），
#   快照只记录「列表引用 + 长度」，流式输出时按下标读前 N 条——之后其他操作
#   追加的条目不会混进本次回执，即回执中的状态、计数与归档明细都以本次操作
#   处理完毕时为准。
# * 快照的额外内存为 O(1)：机器 ≤8、机架 ≤8、当前路线 ≤16 步、日志 ≤100 条，
#   这些有界部分在快照时算好；归档条数不设上限，但快照不复制它。
# * ``_receipt_response`` 返回流式响应：头部（ok/error/receipt）作为第一块
#   先行到达，完整 session 随后逐块发送；生成器在锁外消费，因此回执未发完时
#   同一会话仍可处理新操作。整个响应仍是一份合法 JSON，原 API 客户端照常
#   读取完整正文即可，字段与 ``session_view`` 一致（新增 receipt/op_seq）。

def _snapshot_view(sess: Dict[str, Any]) -> Dict[str, Any]:
    """在锁内捕获“本次操作处理完毕时”的会话视图快照（不复制归档列表）。"""
    config = sess["config"]
    state = sess["state"]
    metrics = P.analyze(config, state)

    machines_view = []
    for m in config["machines"]:
        rt = state[m["id"]]
        machines_view.append(
            {
                **m,
                "runtime": dict(rt),
                "occupies": P.occupies(m, rt),
                "counts_as_vote": rt["role"] == "voting",
                "role_label": {
                    "voting": "投票成员",
                    "learner": "Learner（不计票）",
                    "none": "未加入",
                    "removed": "已移除",
                }.get(rt["role"], rt["role"]),
            }
        )

    steps_view = [
        dict(step, status="active" if i == 0 else "pending")
        for i, step in enumerate(sess["steps"])
    ]

    completed_len = len(sess["completed"])
    archive_len = len(sess["archive"])

    return {
        "id": sess["id"],
        "created_at": sess["created_at"],
        "rev": sess["rev"],
        "op_seq": sess.get("op_seq", 0),
        "status": sess["status"],  # running | blocked | completed
        "config": config,
        "machines": machines_view,
        "metrics": {
            "voters_total": metrics["voters_total"],
            "voters_online": metrics["voters_online"],
            "majority_need": metrics["majority_need"],
            "quorum_ok": metrics["quorum_ok"],
            "slot_peak_ok": metrics["slot_peak_ok"],
            "worst_rack": metrics["worst_rack"],
        },
        "rack_fault": metrics["rack_fault"],
        "occupancy": metrics["occupancy"],
        "steps": steps_view,
        # 只增列表：记录引用与快照长度，流式输出时按下标读取，不做复制
        "completed_ref": sess["completed"],
        "completed_len": completed_len,
        "archive_ref": sess["archive"],
        "archive_len": archive_len,
        "log": list(reversed(sess["log"][-100:])),
        "blockers": list(sess["blockers"]),
        "plan_order": list(sess.get("plan_order", [])),
        "plan_score": sess.get("plan_score"),
        "counts": {
            "total_machines": len(config["machines"]),
            "new_machines": sum(1 for m in config["machines"] if m["kind"] == "new"),
            "old_machines": sum(1 for m in config["machines"] if m["kind"] == "old"),
            "completed_steps": completed_len,
            "pending_steps": len(steps_view),
            "archived_steps": archive_len,
        },
    }


def _materialize_view(snap: Dict[str, Any]) -> Dict[str, Any]:
    """把快照物化为普通 dict 视图（供一次性 JSON 序列化的接口使用）。"""
    return {
        "id": snap["id"],
        "created_at": snap["created_at"],
        "rev": snap["rev"],
        "op_seq": snap["op_seq"],
        "status": snap["status"],
        "config": snap["config"],
        "machines": snap["machines"],
        "metrics": snap["metrics"],
        "rack_fault": snap["rack_fault"],
        "occupancy": snap["occupancy"],
        "steps": snap["steps"],
        "completed_steps": list(snap["completed_ref"][: snap["completed_len"]]),
        "archive_steps": list(snap["archive_ref"][: snap["archive_len"]]),
        "log": snap["log"],
        "blockers": snap["blockers"],
        "plan_order": snap["plan_order"],
        "plan_score": snap["plan_score"],
        "counts": snap["counts"],
    }


def session_view(sess: Dict[str, Any]) -> Dict[str, Any]:
    return _materialize_view(_snapshot_view(sess))


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _stream_list_json(lst: list, length: int) -> Iterator[str]:
    """逐条序列化只增列表的前 ``length`` 条（快照长度），不复制列表。

    调用期间其他线程可能继续向 ``lst`` 追加条目；按下标读取前 ``length``
    条不受其影响，且每条序列化完成后即可释放，峰值内存不随列表长度增长。
    """
    for i in range(length):
        yield ("," if i else "") + _dump(lst[i])


def _stream_snapshot_json(snap: Dict[str, Any]) -> Iterator[str]:
    """把快照视图按 JSON 逐块产出；归档/已完成逐条序列化。"""
    yield '{"id":' + _dump(snap["id"])
    yield ',"created_at":' + _dump(snap["created_at"])
    yield ',"rev":' + _dump(snap["rev"])
    yield ',"op_seq":' + _dump(snap["op_seq"])
    yield ',"status":' + _dump(snap["status"])
    yield ',"config":' + _dump(snap["config"])
    yield ',"machines":' + _dump(snap["machines"])
    yield ',"metrics":' + _dump(snap["metrics"])
    yield ',"rack_fault":' + _dump(snap["rack_fault"])
    yield ',"occupancy":' + _dump(snap["occupancy"])
    yield ',"steps":' + _dump(snap["steps"])
    yield ',"completed_steps":['
    yield from _stream_list_json(snap["completed_ref"], snap["completed_len"])
    yield '],"archive_steps":['
    yield from _stream_list_json(snap["archive_ref"], snap["archive_len"])
    yield '],"log":' + _dump(snap["log"])
    yield ',"blockers":' + _dump(snap["blockers"])
    yield ',"plan_order":' + _dump(snap["plan_order"])
    yield ',"plan_score":' + _dump(snap["plan_score"])
    yield ',"counts":' + _dump(snap["counts"])
    yield "}"


def _receipt_response(
    snap: Dict[str, Any],
    *,
    ok: bool,
    op: str,
    accepted: bool,
    summary: str,
    http_status: int = 200,
    error: Optional[Dict[str, str]] = None,
    receipt_extra: Optional[Dict[str, Any]] = None,
    head_extra: Optional[Dict[str, Any]] = None,
) -> Response:
    """构造流式回执响应：头部先到达，完整 session 视图随后。

    响应体仍是一份完整 JSON::

        {"ok":…, "error":{…}?, "receipt":{…}, …, "session":{…完整视图…}}

    - 网页用同一个请求先读到头部（处理结果、拒绝原因、处理后的当前步骤、
      状态与计数），无需等待冗长的归档明细传完；
    - 原 API 客户端照常读取完整 JSON，字段与之前一致（新增 receipt/op_seq）；
    - 生成器在锁外消费：回执未发完时，同一会话仍可处理新操作；
    - 逐条序列化归档，生成回执的额外内存不随归档条数增长。
    """
    receipt: Dict[str, Any] = {
        "op_seq": snap["op_seq"],
        "op": op,
        "accepted": accepted,
        "session_id": snap["id"],
        "rev": snap["rev"],
        "status": snap["status"],
        "counts": snap["counts"],
        "current_step": snap["steps"][0] if snap["steps"] else None,
        "summary": summary,
        "generated_at": _now(),
    }
    if receipt_extra:
        receipt.update(receipt_extra)

    # 头部一次性组好作为第一块发出（体积小，与归档条数无关）
    head = ["{" + '"ok":' + ("true" if ok else "false")]
    if error is not None:
        head.append(',"error":' + _dump(error))
    head.append(',"receipt":' + _dump(receipt))
    if head_extra:
        for key, value in head_extra.items():
            head.append("," + _dump(key) + ":" + _dump(value))
    head.append(',"session":')
    head_chunk = "".join(head)

    def generate() -> Iterator[str]:
        yield head_chunk
        yield from _stream_snapshot_json(snap)
        yield "}"

    return Response(
        generate(),
        status=http_status,
        content_type="application/json; charset=utf-8",
        # 提示中间层不要缓冲，让头部尽快到达浏览器
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def _error(code: str, message: str, http_status: int = 400,
           sess: Optional[Dict[str, Any]] = None) -> tuple:
    payload: Dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    if sess is not None:
        payload["session"] = session_view(sess)
    return jsonify(payload), http_status


# ---------------------------------------------------------------------------
# Flask 应用
# ---------------------------------------------------------------------------

def create_app() -> Flask:
    app = Flask(__name__)
    app.config["JSON_SORT_KEYS"] = False
    app.json.ensure_ascii = False  # 中文直接输出

    # ---------- 页面 ----------
    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/health")
    def health():
        return jsonify(
            {
                "ok": True,
                "service": "etcd-replacement-assistant",
                "status": "running",
                "time": _now(),
                "sessions": len(STORE),
            }
        )

    # ---------- 示例配置 ----------
    @app.get("/api/examples")
    def list_examples():
        examples = P.example_configs()
        return jsonify(
            {
                "examples": [
                    {
                        "key": key,
                        "name": cfg["name"],
                        "description": cfg["description"],
                        "machine_count": len(cfg["machines"]),
                        "rack_count": len(cfg["racks"]),
                    }
                    for key, cfg in examples.items()
                ]
            }
        )

    @app.get("/api/examples/<key>")
    def get_example(key: str):
        cfg = P.example_configs().get(key)
        if cfg is None:
            return _error("EXAMPLE_NOT_FOUND", f"未知示例：{key}", 404)
        return jsonify(cfg)

    # ---------- 无状态预览（不落会话） ----------
    @app.post("/api/plan/preview")
    def plan_preview():
        raw = request.get_json(silent=True)
        if raw is None:
            return _error("INVALID_JSON", "请求体必须是 JSON 配置对象", 400)
        try:
            config = P.normalize_config(raw)
        except P.ConfigError as exc:
            return _error("INVALID_CONFIG", str(exc), 400)
        state = P.initial_runtime(config)
        result = P.plan_remaining(config, state)
        return jsonify(
            {
                "ok": True,
                "feasible": result["feasible"],
                "steps": result["steps"],
                "order": result["order"],
                "score": result["score"],
                "blockers": result["blockers"],
                "metrics": result["metrics"],
                "note": result.get("note"),
            }
        )

    # ---------- 创建会话 ----------
    @app.post("/api/sessions")
    def post_session():
        raw = request.get_json(silent=True)
        if raw is None:
            return _error("INVALID_JSON", "请求体必须是 JSON 配置对象", 400)
        try:
            sess = create_session(raw)
        except P.ConfigError as exc:
            return _error("INVALID_CONFIG", str(exc), 400)
        return jsonify({"ok": True, "session": session_view(sess)}), 201

    @app.get("/api/sessions/<sid>")
    def get_session(sid: str):
        with STORE_LOCK:
            sess = STORE.get(sid)
            if sess is None:
                return _error("SESSION_NOT_FOUND", f"会话不存在或已随服务重启清空：{sid}", 404)
            return jsonify({"ok": True, "session": session_view(sess)})

    # ---------- 逐步确认实际结果 ----------
    @app.post("/api/sessions/<sid>/confirm")
    def confirm_step(sid: str):
        body = request.get_json(silent=True) or {}
        step_id = body.get("step_id")
        outcome = body.get("outcome")
        note = str(body.get("detail") or body.get("note") or "")[:1000]

        with STORE_LOCK:
            sess = STORE.get(sid)
            if sess is None:
                return _error("SESSION_NOT_FOUND", f"会话不存在：{sid}", 404)
            sess["op_seq"] = sess.get("op_seq", 0) + 1

            def reject(code: str, message: str, http_status: int) -> Response:
                # 拒绝也走流式回执：头部先给出原因，完整回执随后收齐
                snap = _snapshot_view(sess)
                return _receipt_response(
                    snap,
                    ok=False,
                    op="confirm",
                    accepted=False,
                    summary=f"确认被拒绝（{code}）：{message}",
                    http_status=http_status,
                    error={"code": code, "message": message},
                    receipt_extra={"step_id": step_id, "outcome": outcome},
                )

            if sess["status"] == "blocked":
                return reject(
                    "SESSION_BLOCKED",
                    "当前无可行方案，所有步骤已暂停；请先处理阻断原因（如恢复掉线成员）后重新规划。",
                    409,
                )

            if not step_id or not isinstance(step_id, str):
                return reject("MISSING_STEP_ID", "缺少 step_id", 400)
            if outcome not in ("success", "failed"):
                return reject("INVALID_OUTCOME", "outcome 必须是 success 或 failed", 400)

            if not sess["steps"]:
                return reject("NO_ACTIVE_STEP", "当前没有待确认步骤（换机可能已完成）", 409)

            active = sess["steps"][0]
            step = next((s for s in sess["steps"] if s["id"] == step_id), None)
            if step is None:
                return reject(
                    "STEP_SUPERSEDED",
                    "该步骤 id 不属于当前路线图：它可能已失败失效或被重排取代，不能继续确认；"
                    "请以最新路线图中的当前步骤为准。",
                    409,
                )
            if step["id"] != active["id"]:
                return reject(
                    "STEP_NOT_ACTIVE",
                    f"只能按顺序确认当前步骤「{active['title']}」，"
                    f"不能提前确认「{step['title']}」。",
                    409,
                )

            if outcome == "success":
                # 防御性门禁：确认前再校验一次当前实际状态（正常情况下规划已保证）。
                pre_metrics = P.analyze(sess["config"], sess["state"])
                if step["kind"] in ("add_learner", "promote", "remove_old") and not pre_metrics["quorum_ok"]:
                    _archive_upcoming(sess, "superseded", "确认时检测到法定人数不足")
                    _rebuild(sess, "safety_gate_quorum")
                    return reject(
                        "SAFETY_GATE",
                        "确认前安全门禁未通过（在线投票不足半数），已按实际状态重新规划。",
                        409,
                    )
                if step["kind"] == "add_learner":
                    block = P._capacity_check(sess["config"], sess["state"], step)
                    if block is not None:
                        _archive_upcoming(sess, "superseded", "确认时检测到机位上限冲突")
                        _rebuild(sess, "safety_gate_capacity")
                        return reject("SAFETY_GATE", block["message"], 409)

                P.apply_action(sess["state"], step)
                done_record = dict(step)
                done_record.update(
                    status="done", confirmed_at=_now(), note=note
                )
                sess["completed"].append(done_record)
                sess["steps"].pop(0)
                _log(
                    sess,
                    {
                        "type": "step_confirmed",
                        "step_id": step["id"],
                        "kind": step["kind"],
                        "title": step["title"],
                        "note": note,
                    },
                )
                if not sess["steps"]:
                    sess["status"] = "completed"
                    _log(sess, {"type": "session_completed", "ts": _now()})
                snap = _snapshot_view(sess)
                if snap["steps"]:
                    summary = f"已确认「{step['title']}」；处理后的当前步骤：「{snap['steps'][0]['title']}」。"
                else:
                    summary = f"已确认「{step['title']}」；全部换机步骤已完成。"
                return _receipt_response(
                    snap,
                    ok=True,
                    op="confirm",
                    accepted=True,
                    summary=summary,
                    receipt_extra={"step_id": step_id, "outcome": outcome},
                )

            # outcome == failed：该步骤的预期效果未达成，状态不变；
            # 失败步骤与后续步骤全部归档失效，基于实际状态重排剩余路线。
            key = f"{step['unit_id']}:{step['kind']}"
            sess["attempts"][key] = int(sess.get("attempts", {}).get(key, 0)) + 1
            failed_record = dict(step)
            failed_record.update(
                status="failed",
                archived_status="failed",
                archived_reason=note or "值班员上报实际结果不符合预期",
                failed_at=_now(),
                archived_at=_now(),
                note=note or "值班员上报实际结果不符合预期",
            )
            sess["archive"].append(failed_record)
            for later in sess["steps"][1:]:
                archived = dict(later)
                archived["archived_status"] = "superseded"
                archived["archived_reason"] = f"前序步骤「{step['title']}」确认失败，剩余步骤重排"
                archived["archived_at"] = _now()
                sess["archive"].append(archived)
            sess["steps"] = []
            _log(
                sess,
                {
                    "type": "step_failed",
                    "step_id": step["id"],
                    "kind": step["kind"],
                    "title": step["title"],
                    "note": note,
                    "attempt": sess["attempts"][key],
                },
            )
            _rebuild(sess, reason=f"step_failed:{step['kind']}")
            snap = _snapshot_view(sess)
            if snap["steps"]:
                tail = f"处理后的当前步骤：「{snap['steps'][0]['title']}」。"
            elif snap["status"] == "blocked":
                tail = "重排后无可行方案，请查看阻断原因。"
            else:
                tail = "已无待执行步骤。"
            return _receipt_response(
                snap,
                ok=True,
                op="confirm",
                accepted=True,
                summary=f"已记录「{step['title']}」失败，保留实际状态并重排剩余步骤。{tail}",
                receipt_extra={"step_id": step_id, "outcome": outcome},
            )

    # ---------- 成员状态漂移（掉线 / 恢复） ----------
    @app.post("/api/sessions/<sid>/events")
    def post_event(sid: str):
        body = request.get_json(silent=True) or {}
        etype = body.get("type")
        machine_id = body.get("machine_id")
        note = str(body.get("detail") or body.get("note") or "")[:1000]

        if etype not in ("member_offline", "member_online"):
            return _error("INVALID_EVENT", "type 必须是 member_offline 或 member_online", 400)

        with STORE_LOCK:
            sess = STORE.get(sid)
            if sess is None:
                return _error("SESSION_NOT_FOUND", f"会话不存在：{sid}", 404)
            sess["op_seq"] = sess.get("op_seq", 0) + 1

            machine = next((m for m in sess["config"]["machines"] if m["id"] == machine_id), None)
            if machine is None:
                return _error("MACHINE_NOT_FOUND", f"机器不存在：{machine_id}", 400)

            target_online = etype == "member_online"
            rt = sess["state"][machine_id]
            changed = bool(rt["online"]) != target_online
            rt["online"] = target_online

            _log(
                sess,
                {
                    "type": etype,
                    "machine_id": machine_id,
                    "machine_name": machine["name"],
                    "online": target_online,
                    "changed": changed,
                    "note": note,
                },
            )

            # 任何漂移都使未执行路线失效，按实际成员关系与占位重排
            _archive_upcoming(
                sess,
                "superseded",
                f"成员「{machine['name']}」上报{'掉线' if not target_online else '恢复在线'}，路线重排",
            )
            _rebuild(sess, reason=etype)
            snap = _snapshot_view(sess)
            drift = "掉线" if not target_online else "恢复在线"
            if snap["steps"]:
                tail = f"处理后的当前步骤：「{snap['steps'][0]['title']}」。"
            elif snap["status"] == "blocked":
                tail = "重排后无可行方案，请查看阻断原因。"
            else:
                tail = "已无待执行步骤。"
            return _receipt_response(
                snap,
                ok=True,
                op="event",
                accepted=True,
                summary=f"已记录成员「{machine['name']}」{drift}并按实际状态重排。{tail}",
                receipt_extra={
                    "machine_id": machine_id,
                    "event_type": etype,
                    "changed": changed,
                },
                head_extra={"changed": changed},  # 兼容原 API 客户端读取的顶层字段
            )

    # ---------- 手动重新规划 ----------
    @app.post("/api/sessions/<sid>/replan")
    def replan(sid: str):
        with STORE_LOCK:
            sess = STORE.get(sid)
            if sess is None:
                return _error("SESSION_NOT_FOUND", f"会话不存在：{sid}", 404)
            sess["op_seq"] = sess.get("op_seq", 0) + 1
            _archive_upcoming(sess, "superseded", "值班员手动触发重新规划")
            _rebuild(sess, reason="manual_replan")
            snap = _snapshot_view(sess)
            if snap["steps"]:
                tail = f"处理后的当前步骤：「{snap['steps'][0]['title']}」。"
            elif snap["status"] == "blocked":
                tail = "重排后无可行方案，请查看阻断原因。"
            else:
                tail = "已无待执行步骤。"
            return _receipt_response(
                snap,
                ok=True,
                op="replan",
                accepted=True,
                summary=f"已按当前实际状态重新规划。{tail}",
            )

    # ---------- 健康检查 / 错误处理 ----------
    @app.errorhandler(P.ConfigError)
    def handle_config_error(exc: P.ConfigError):  # pragma: no cover - 路由内已捕获
        return _error("INVALID_CONFIG", str(exc), 400)

    @app.errorhandler(404)
    def handle_404(exc):
        if request.path.startswith("/api/"):
            return _error("NOT_FOUND", "接口或资源不存在", 404)
        return render_template("index.html")

    return app


# gunicorn 入口：app.server:app
app = create_app()
