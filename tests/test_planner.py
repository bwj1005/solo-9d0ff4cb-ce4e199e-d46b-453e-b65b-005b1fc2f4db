"""规划引擎纯函数测试：覆盖容量、多数、机架容错、重排与失败续跑。"""

import copy

import pytest

from app import planner as P


def standard_config():
    return copy.deepcopy(P.example_configs()["standard"])


def make_session_state(cfg):
    return P.initial_runtime(P.normalize_config(cfg))


# ---------------------------------------------------------------------------
# 配置校验
# ---------------------------------------------------------------------------

def test_max_machines_enforced():
    cfg = standard_config()
    # 扩到 9 台机器
    for i in range(3):
        cfg["machines"].append(
            {"id": f"extra-{i}", "name": f"额外机{i}", "kind": "old", "rack_id": "ra", "online": True}
        )
    with pytest.raises(P.ConfigError, match="最多 8"):
        P.normalize_config(cfg)


def test_missing_target_rejected():
    cfg = standard_config()
    cfg["machines"][3]["target_id"] = None
    with pytest.raises(P.ConfigError, match="必须选择换机目标"):
        P.normalize_config(cfg)


def test_duplicate_target_rejected():
    cfg = standard_config()
    cfg["machines"][4]["target_id"] = "old-a1"  # new-b2 也指向 old-a1
    with pytest.raises(P.ConfigError, match="一台旧成员"):
        P.normalize_config(cfg)


def test_unknown_rack_rejected():
    cfg = standard_config()
    cfg["machines"][0]["rack_id"] = "nope"
    with pytest.raises(P.ConfigError, match="机架不存在"):
        P.normalize_config(cfg)


def test_bad_capacity_rejected():
    cfg = standard_config()
    cfg["racks"][0]["capacity"] = 0
    with pytest.raises(P.ConfigError, match="机位上限"):
        P.normalize_config(cfg)


def test_normalize_fills_defaults():
    norm = P.normalize_config({"racks": [{"name": "R1"}], "machines": [
        {"name": "old1", "kind": "old", "rack_id": "rack-1"},
        {"name": "new1", "kind": "new", "rack_id": "rack-1", "target_id": "m-1"},
    ]})
    assert norm["racks"][0]["id"] == "rack-1"
    assert norm["racks"][0]["capacity"] == 4
    assert norm["machines"][0]["id"] == "m-1"
    assert norm["machines"][0]["online"] is True


# ---------------------------------------------------------------------------
# 标准 happy path
# ---------------------------------------------------------------------------

def test_standard_plan_has_12_ordered_steps():
    cfg = P.normalize_config(standard_config())
    state = P.initial_runtime(cfg)
    result = P.plan_remaining(cfg, state)
    assert result["feasible"] is True
    assert result["order"] == ["new-a2", "new-b2", "new-c2"]
    assert [s["kind"] for s in result["steps"]] == [
        "add_learner", "wait_catchup", "promote", "remove_old",
        "add_learner", "wait_catchup", "promote", "remove_old",
        "add_learner", "wait_catchup", "promote", "remove_old",
    ]


def test_standard_plan_every_gate_checks_ok():
    cfg = P.normalize_config(standard_config())
    state = P.initial_runtime(cfg)
    result = P.plan_remaining(cfg, state)
    for step in result["steps"]:
        for check in step["checks"]:
            if check.get("manual") or check.get("advisory"):
                continue
            assert check["ok"] is True, (step["kind"], check)


def test_standard_full_simulation_preserves_invariants():
    cfg = P.normalize_config(standard_config())
    state = P.initial_runtime(cfg)
    result = P.plan_remaining(cfg, state)

    for action in result["steps"]:
        P.apply_action(state, action)
        metrics = P.analyze(cfg, state)
        # 机位上限全程不突破
        assert all(r["ok"] for r in metrics["occupancy"]), action["kind"]
        # 每个动作后多数口径有效
        assert metrics["majority_need"] == metrics["voters_total"] // 2 + 1

    final = P.analyze(cfg, state)
    assert final["voters_total"] == 3
    assert final["voters_online"] == 3
    assert final["quorum_ok"] is True
    assert all(r["safe"] for r in final["rack_fault"])
    # 每机架最终恰好 1 台占用
    assert [(r["used"], r["capacity"]) for r in final["occupancy"]] == [(1, 2), (1, 2), (1, 2)]
    # 新机全部 voting，旧机全部 removed
    for nid in ("new-a2", "new-b2", "new-c2"):
        assert state[nid]["role"] == "voting"
    for oid in ("old-a1", "old-b1", "old-c1"):
        assert state[oid]["role"] == "removed"


def test_new_machine_not_occupying_before_join():
    cfg = P.normalize_config(standard_config())
    state = P.initial_runtime(cfg)
    metrics = P.analyze(cfg, state)
    ra = next(r for r in metrics["occupancy"] if r["rack_id"] == "ra")
    assert ra["used"] == 1  # 只有旧机 old-a1
    P.apply_action(state, {"kind": "add_learner", "new_id": "new-a2", "old_id": "old-a1"})
    metrics = P.analyze(cfg, state)
    ra = next(r for r in metrics["occupancy"] if r["rack_id"] == "ra")
    assert ra["used"] == 2  # 新机加入后才占机位


def test_learner_does_not_count_as_vote():
    cfg = P.normalize_config(standard_config())
    state = P.initial_runtime(cfg)
    P.apply_action(state, {"kind": "add_learner", "new_id": "new-a2", "old_id": "old-a1"})
    metrics = P.analyze(cfg, state)
    assert metrics["voters_total"] == 3  # learner 不计票
    P.apply_action(state, {"kind": "wait_catchup", "new_id": "new-a2", "old_id": "old-a1"})
    P.apply_action(state, {"kind": "promote", "new_id": "new-a2", "old_id": "old-a1"})
    metrics = P.analyze(cfg, state)
    assert metrics["voters_total"] == 4  # 提升后才计票（与旧机重叠）


def test_empty_units_plan_completed():
    cfg = P.normalize_config({"racks": [{"id": "r1", "name": "R1", "capacity": 2}], "machines": [
        {"id": "o1", "name": "旧1", "kind": "old", "rack_id": "r1", "online": True},
    ]})
    result = P.plan_remaining(cfg, P.initial_runtime(cfg))
    assert result["feasible"] is True and result["steps"] == []


# ---------------------------------------------------------------------------
# 阻断场景
# ---------------------------------------------------------------------------

def test_capacity_same_rack_cap1_blocked_with_reason():
    cfg = P.normalize_config(P.example_configs()["capacity_blocked"])
    result = P.plan_remaining(cfg, P.initial_runtime(cfg))
    assert result["feasible"] is False
    codes = [b["code"] for b in result["blockers"]]
    assert "capacity" in codes
    cap = next(b for b in result["blockers"] if b["code"] == "capacity")
    assert "机架 A" in cap["message"] and "2" in cap["message"] and "1" in cap["message"]
    assert cap["details"]["used_after_join"] == 2
    assert cap["details"]["capacity"] == 1


def test_quorum_blocked_initial_offline():
    cfg = P.normalize_config(P.example_configs()["quorum_blocked"])
    result = P.plan_remaining(cfg, P.initial_runtime(cfg))
    assert result["feasible"] is False
    q = next(b for b in result["blockers"] if b["code"] == "quorum")
    assert q["details"]["voters_total"] == 3
    assert q["details"]["voters_online"] == 1
    assert q["details"]["majority_need"] == 2


def test_rack_concentration_blocked():
    cfg = P.normalize_config(P.example_configs()["rack_concentration"])
    result = P.plan_remaining(cfg, P.initial_runtime(cfg))
    assert result["feasible"] is False
    rf = next(b for b in result["blockers"] if b["code"] == "rack_fault")
    assert rf["details"]["failing_rack_name"] == "机架 A"
    # V=4，门槛 3；机架 A 集中 2 票，故障后剩 2
    assert rf["details"]["remaining_after_loss"] == 2
    assert rf["details"]["majority_need"] == 3


def test_majority_math_strict_half():
    assert P.majority_need(1) == 1
    assert P.majority_need(2) == 2   # 2 > 1 需 2
    assert P.majority_need(3) == 2   # 2 > 1.5
    assert P.majority_need(4) == 3   # 3 > 2
    assert P.majority_need(5) == 3   # 3 > 2.5


def test_worst_rack_metric_with_distribution():
    cfg = P.normalize_config({"racks": [
        {"id": "a", "name": "A", "capacity": 4},
        {"id": "b", "name": "B", "capacity": 4},
        {"id": "c", "name": "C", "capacity": 4},
    ], "machines": [
        {"id": "v1", "name": "v1", "kind": "old", "rack_id": "a", "online": True},
        {"id": "v2", "name": "v2", "kind": "old", "rack_id": "a", "online": True},
        {"id": "v3", "name": "v3", "kind": "old", "rack_id": "a", "online": True},
        {"id": "v4", "name": "v4", "kind": "old", "rack_id": "b", "online": True},
        {"id": "v5", "name": "v5", "kind": "old", "rack_id": "c", "online": True},
    ]})
    m = P.analyze(cfg, P.initial_runtime(cfg))
    assert m["voters_total"] == 5 and m["majority_need"] == 3
    assert m["worst_rack"]["rack_id"] == "a"
    assert m["worst_rack"]["remaining_after_loss"] == 2
    assert m["rack_fault"][0]["safe"] is False


# ---------------------------------------------------------------------------
# 运行期重排
# ---------------------------------------------------------------------------

def test_offline_member_forces_safe_reorder():
    """old-b1 掉线时，唯一安全顺序是先替换 B（把离线旧票换成在线新票）。"""
    cfg = P.normalize_config(standard_config())
    state = P.initial_runtime(cfg)
    state["old-b1"]["online"] = False
    result = P.plan_remaining(cfg, state)
    assert result["feasible"] is True
    assert result["order"][0] == "new-b2"


def test_partial_unit_preserved_then_reordered_after_offline():
    """A 已加入 learner（占位保留），此时 B 旧机掉线 -> B 整单元优先，A 走剩余尾链。"""
    cfg = P.normalize_config(standard_config())
    state = P.initial_runtime(cfg)
    P.apply_action(state, {"kind": "add_learner", "new_id": "new-a2", "old_id": "old-a1"})
    state["old-b1"]["online"] = False

    result = P.plan_remaining(cfg, state)
    assert result["feasible"] is True
    assert result["order"][0] == "new-b2"

    a_tail = [(s["kind"], s["unit_id"]) for s in result["steps"] if s["unit_id"] == "new-a2"]
    assert [k for k, _ in a_tail] == ["wait_catchup", "promote", "remove_old"]
    assert all(uid == "new-a2" for _, uid in a_tail)

    # 实际占位与成员关系保留
    ra = next(r for r in P.analyze(cfg, state)["occupancy"] if r["rack_id"] == "ra")
    assert ra["used"] == 2
    assert state["new-a2"]["role"] == "learner" and state["new-a2"]["joined"] is True


def test_catchup_failure_regenerates_retry_step():
    cfg = P.normalize_config(standard_config())
    state = P.initial_runtime(cfg)
    P.apply_action(state, {"kind": "add_learner", "new_id": "new-a2", "old_id": "old-a1"})
    # 追平失败：状态不变（caught_up 仍 False）
    result = P.plan_remaining(cfg, state)
    assert result["feasible"] is True
    assert result["steps"][0]["kind"] == "wait_catchup"
    assert result["steps"][0]["unit_id"] == "new-a2"


def test_recovery_from_quorum_blocked_restores_plan():
    cfg = P.normalize_config(P.example_configs()["quorum_blocked"])
    state = P.initial_runtime(cfg)
    assert P.plan_remaining(cfg, state)["feasible"] is False
    state["old-b1"]["online"] = True
    state["old-c1"]["online"] = True
    result = P.plan_remaining(cfg, state)
    assert result["feasible"] is True
    assert len(result["steps"]) == 12


def test_replan_search_finds_order_after_single_recovery():
    """quorum_blocked 只恢复 B 一台：2/3 在线且 B 先换可恢复机架容错。"""
    cfg = P.normalize_config(P.example_configs()["quorum_blocked"])
    state = P.initial_runtime(cfg)
    state["old-b1"]["online"] = True  # C 仍离线
    result = P.plan_remaining(cfg, state)
    assert result["feasible"] is True
    assert result["order"][0] == "new-c2"  # 必须先替换仍离线的 C 所在单元


# ---------------------------------------------------------------------------
# 录入兼容性别名
# ---------------------------------------------------------------------------

def test_flat_config_without_racks_autocreates_racks():
    # 别名风格的扁平录入：顶层机位上限 + rack/rack_name/target/peer_url/中文/枚举类型
    raw = {
        "slot_limit": 2,
        "machines": [
            {"id": "o1", "name": "旧1", "kind": "old_member", "rack": "A", "online": 1},
            {"id": "o2", "name": "旧2", "kind": "旧", "rack": "B", "online": True},
            {"id": "o3", "name": "旧3", "kind": "old", "rack_name": "C", "online": True},
            {"id": "n1", "name": "新1", "kind": "new_machine", "rack": "A",
             "online": True, "target": "o1", "peer_url": "https://10.0.0.21:2380"},
            {"id": "n2", "name": "新2", "kind": "新机", "rack": "B",
             "online": True, "target": "o2"},
            {"id": "n3", "name": "新3", "kind": "new", "rack": "C",
             "online": True, "target_id": "o3"},
        ],
    }
    norm = P.normalize_config(raw)
    assert {r["id"] for r in norm["racks"]} == {"A", "B", "C"}
    assert all(r["capacity"] == 2 for r in norm["racks"])
    n = norm["machines"][3]
    assert n["kind"] == "new" and n["target_id"] == "o1" and n["rack_id"] == "A"
    assert n["address"] == "10.0.0.21"  # peer_url 去掉协议与端口
    assert norm["machines"][0]["online"] is True
    result = P.plan_remaining(norm, P.initial_runtime(norm))
    assert result["feasible"] is True and len(result["steps"]) == 12


def test_config_wrapped_in_config_key():
    inner = standard_config()
    norm = P.normalize_config({"config": inner})
    assert len(norm["machines"]) == 6


def test_string_racks_and_name_reference():
    raw = {
        "racks": ["机架 A", "机架 B"],
        "machines": [
            {"id": "o1", "name": "旧1", "kind": "old", "rack_id": "机架 A"},
            {"id": "n1", "name": "新1", "kind": "new", "rack_id": "机架 A", "target_id": "o1"},
        ],
    }
    norm = P.normalize_config(raw)
    assert norm["racks"][0]["id"] == "机架 A"
    # 兼容层解析正确，且未开始单元生成完整四步链
    units = P.build_units(norm)
    macro = P.build_macro(norm, P.initial_runtime(norm), units[0])
    assert [a["kind"] for a in macro] == ["add_learner", "wait_catchup", "promote", "remove_old"]
    # 单投票集群同机架替换后无法承受该机架整体故障 -> 规划器正确给出 rack_fault 阻断
    result = P.plan_remaining(norm, P.initial_runtime(norm))
    assert result["feasible"] is False
    assert any(b["code"] == "rack_fault" for b in result["blockers"])


def test_explicit_racks_unknown_ref_still_rejected():
    raw = {
        "racks": [{"id": "ra", "name": "A", "capacity": 2}],
        "machines": [
            {"id": "o1", "name": "旧1", "kind": "old", "rack_id": "rb"},
        ],
    }
    with pytest.raises(P.ConfigError, match="机架不存在"):
        P.normalize_config(raw)
