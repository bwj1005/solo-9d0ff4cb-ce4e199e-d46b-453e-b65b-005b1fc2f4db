"""etcd 换机助手 Flask 应用。

只提供离线 Web 工作台与 JSON API：应用本身不连接 etcd，步骤中的 etcdctl 命令
是给值班员执行的 Runbook；值班员在页面上逐步确认实际结果，服务端据此维护
“实际成员关系 + 机位占位”的会话状态，并在失败/掉线时重新规划。

会话保存在进程内存中（单 worker + 线程模式，见 docker-compose / Dockerfile），
重启容器即清空；这对一次性离线换机会话是可接受的。
"""

from __future__ import annotations

import secrets
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from flask import Flask, jsonify, render_template, request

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
# 视图序列化
# ---------------------------------------------------------------------------

def session_view(sess: Dict[str, Any]) -> Dict[str, Any]:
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

    return {
        "id": sess["id"],
        "created_at": sess["created_at"],
        "rev": sess["rev"],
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
        "completed_steps": sess["completed"],
        "archive_steps": sess["archive"],
        "log": list(reversed(sess["log"][-100:])),
        "blockers": sess["blockers"],
        "plan_order": sess.get("plan_order", []),
        "plan_score": sess.get("plan_score"),
        "counts": {
            "total_machines": len(config["machines"]),
            "new_machines": sum(1 for m in config["machines"] if m["kind"] == "new"),
            "old_machines": sum(1 for m in config["machines"] if m["kind"] == "old"),
            "completed_steps": len(sess["completed"]),
            "pending_steps": len(sess["steps"]),
            "archived_steps": len(sess["archive"]),
        },
    }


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

            if sess["status"] == "blocked":
                return _error(
                    "SESSION_BLOCKED",
                    "当前无可行方案，所有步骤已暂停；请先处理阻断原因（如恢复掉线成员）后重新规划。",
                    409,
                    sess,
                )

            if not step_id or not isinstance(step_id, str):
                return _error("MISSING_STEP_ID", "缺少 step_id", 400, sess)
            if outcome not in ("success", "failed"):
                return _error("INVALID_OUTCOME", "outcome 必须是 success 或 failed", 400, sess)

            if not sess["steps"]:
                return _error("NO_ACTIVE_STEP", "当前没有待确认步骤（换机可能已完成）", 409, sess)

            active = sess["steps"][0]
            step = next((s for s in sess["steps"] if s["id"] == step_id), None)
            if step is None:
                return _error(
                    "STEP_SUPERSEDED",
                    "该步骤 id 不属于当前路线图：它可能已失败失效或被重排取代，不能继续确认；"
                    "请以最新路线图中的当前步骤为准。",
                    409,
                    sess,
                )
            if step["id"] != active["id"]:
                return _error(
                    "STEP_NOT_ACTIVE",
                    f"只能按顺序确认当前步骤「{active['title']}」，"
                    f"不能提前确认「{step['title']}」。",
                    409,
                    sess,
                )

            if outcome == "success":
                # 防御性门禁：确认前再校验一次当前实际状态（正常情况下规划已保证）。
                pre_metrics = P.analyze(sess["config"], sess["state"])
                if step["kind"] in ("add_learner", "promote", "remove_old") and not pre_metrics["quorum_ok"]:
                    _archive_upcoming(sess, "superseded", "确认时检测到法定人数不足")
                    _rebuild(sess, "safety_gate_quorum")
                    return _error(
                        "SAFETY_GATE",
                        "确认前安全门禁未通过（在线投票不足半数），已按实际状态重新规划。",
                        409,
                        sess,
                    )
                if step["kind"] == "add_learner":
                    block = P._capacity_check(sess["config"], sess["state"], step)
                    if block is not None:
                        _archive_upcoming(sess, "superseded", "确认时检测到机位上限冲突")
                        _rebuild(sess, "safety_gate_capacity")
                        return _error("SAFETY_GATE", block["message"], 409, sess)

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
                return jsonify({"ok": True, "session": session_view(sess)})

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
            return jsonify({"ok": True, "session": session_view(sess)})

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
            return jsonify({"ok": True, "session": session_view(sess), "changed": changed})

    # ---------- 手动重新规划 ----------
    @app.post("/api/sessions/<sid>/replan")
    def replan(sid: str):
        with STORE_LOCK:
            sess = STORE.get(sid)
            if sess is None:
                return _error("SESSION_NOT_FOUND", f"会话不存在：{sid}", 404)
            _archive_upcoming(sess, "superseded", "值班员手动触发重新规划")
            _rebuild(sess, reason="manual_replan")
            return jsonify({"ok": True, "session": session_view(sess)})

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
