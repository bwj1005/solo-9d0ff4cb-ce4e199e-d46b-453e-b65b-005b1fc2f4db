"""etcd 换机规划核心（纯 Python，只依赖标准库）。

领域规则与需求对应关系：

1. 录入的新旧机器合计最多 ``MAX_MACHINES``(8) 台；每台机器属于一个机架；
   每台新机必须指定一台旧成员作为换机目标，且一台旧成员最多被一台新机替换（1:1）。
2. 机位占用：旧成员录入后即占位；新机在 ``add_learner`` 步骤确认加入后才占位；
   旧成员在 ``remove_old`` 确认移除（下架）后释放机位。任意时刻每个机架
   占用数不得超过该机架的 ``capacity``（机位上限）。
3. 计票口径：只有运行期角色为 ``voting`` 的成员计入投票；``learner`` 不计票；
   新机必须依次经过 ``wait_catchup``（追平）与 ``promote``（提升）才成为投票成员。
4. 变更前法定人数：对当前全体投票成员数 V，在线投票数 online 必须严格过半，
   即 ``2 * online > V``（等价于 ``online >= V // 2 + 1``）。
5. 变更后机架容错：每完成一台替换（旧机移除）后，对任意机架 r 假设其整体故障，
   剩余在线投票仍须严格过半：
   ``2 * (online_total - online_in_rack[r]) > V``。
6. 规划器枚举所有替换单元的排列，模拟每一步的门禁，选择安全裕度最大的可行顺序；
   全部不可行时返回结构化阻断原因（机架机位 / 法定人数 / 机架故障集中）。
7. 运行期会话状态机（见 ``app.server``）在确认失败或成员掉线后，基于
   ``state`` 中的实际成员关系与占位重新规划，旧步骤 id 随即失效。
"""

from __future__ import annotations

import copy
import itertools
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

MAX_MACHINES = 8
MAX_RACKS = 8

# 步骤类型 -> 规范顺序与中文元数据
PHASE_ORDER = ["add_learner", "wait_catchup", "promote", "remove_old"]
PHASE_TITLES = {
    "add_learner": "加入新机为 learner",
    "wait_catchup": "确认新机数据追平",
    "promote": "提升新机为投票成员",
    "remove_old": "移除旧成员并下架释放机位",
}


class ConfigError(ValueError):
    """录入配置不合法。"""


@dataclass
class Block:
    """结构化阻断原因。"""

    code: str
    title: str
    message: str
    hint: str = ""
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "title": self.title,
            "message": self.message,
            "hint": self.hint,
            "details": self.details,
        }


# ---------------------------------------------------------------------------
# 配置规范化与校验
# ---------------------------------------------------------------------------

def _coerce_kind(value: Any) -> str:
    text = str(value or "old").strip().lower()
    if text in ("new", "new_machine", "new-member", "replacement", "新", "新机"):
        return "new"
    if text in ("old", "old_member", "existing", "existing_member", "old-member", "旧", "旧成员"):
        return "old"
    # 无法识别时按旧成员处理，后续配对校验会暴露问题
    return "old"


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_config(raw: Any) -> Dict[str, List[Dict[str, Any]]]:
    """把前端/API 传入的配置规范化为 ``{"racks": [...], "machines": [...]}``。

    主契约（本项目前端使用）：``racks=[{id,name,capacity}]``、
    ``machines=[{id,name,kind,rack_id,online,target_id,address}]``。

    同时兼容少量常见别名/包装：

    - 请求体包一层 ``{"config": {...}}``；
    - 机架可写成字符串列表，或机器用 ``rack``/``rack_name`` 引用机架（按 id 或名称匹配）；
    - 顶层 ``capacity``/``slot_limit``/``rack_capacity`` 作为未显式给出上限的机架默认值；
    - 新机目标可用 ``target``；类型支持 ``old_member``/``new_machine``/中文等写法。

    会补齐缺省 id、布尔值、整数容量，并执行全部硬性校验；失败抛 :class:`ConfigError`。
    """
    if isinstance(raw, dict) and isinstance(raw.get("config"), dict) and "racks" not in raw and "machines" not in raw:
        raw = raw["config"]
    if not isinstance(raw, dict):
        raise ConfigError("请求体必须是 JSON 对象，包含 racks 与 machines")

    racks_raw = raw.get("racks")
    machines_raw = raw.get("machines")
    default_capacity = _safe_int(
        raw.get("capacity", raw.get("slot_limit", raw.get("rack_capacity", 4))), 4
    )
    if racks_raw is None:
        racks_raw = []
    if machines_raw is None:
        machines_raw = []
    if not isinstance(racks_raw, list):
        raise ConfigError("racks 必须是机架列表")
    if not isinstance(machines_raw, list):
        raise ConfigError("machines 必须是机器列表")
    if len(racks_raw) > MAX_RACKS:
        raise ConfigError(f"机架数量最多 {MAX_RACKS} 个，当前 {len(racks_raw)} 个")
    if len(machines_raw) > MAX_MACHINES:
        raise ConfigError(
            f"新旧机器合计最多 {MAX_MACHINES} 台，当前录入 {len(machines_raw)} 台，"
            f"请减少机器后再生成方案"
        )

    racks: List[Dict[str, Any]] = []
    rack_ids = set()
    for i, r in enumerate(racks_raw):
        if isinstance(r, str):
            r = {"id": r, "name": r}
        if not isinstance(r, dict):
            raise ConfigError(f"第 {i + 1} 个机架格式不正确")
        rid = str(r.get("id") or f"rack-{i + 1}").strip()
        if not rid:
            raise ConfigError(f"第 {i + 1} 个机架缺少 id")
        if rid in rack_ids:
            raise ConfigError(f"机架 id 重复：{rid}")
        rack_ids.add(rid)
        name = str(r.get("name") or rid).strip() or rid
        cap_raw = r.get("capacity", r.get("slot_limit", default_capacity))
        try:
            capacity = int(cap_raw)
        except (TypeError, ValueError):
            raise ConfigError(f"机架「{name}」的机位上限必须是整数，收到 {cap_raw!r}")
        if not 1 <= capacity <= 64:
            raise ConfigError(f"机架「{name}」的机位上限必须在 1~64 之间，当前为 {capacity}")
        racks.append({"id": rid, "name": name, "capacity": capacity})

    rack_name_to_id = {r["name"]: r["id"] for r in racks}

    machines: List[Dict[str, Any]] = []
    machine_ids = set()
    for i, m in enumerate(machines_raw):
        if not isinstance(m, dict):
            raise ConfigError(f"第 {i + 1} 台机器格式不正确")
        mid = str(m.get("id") or f"m-{i + 1}").strip()
        if not mid:
            raise ConfigError(f"第 {i + 1} 台机器缺少 id")
        if mid in machine_ids:
            raise ConfigError(f"机器 id 重复：{mid}")
        machine_ids.add(mid)
        name = str(m.get("name") or mid).strip() or mid
        if "is_new" in m and isinstance(m["is_new"], bool):
            kind = "new" if m["is_new"] else "old"
        else:
            kind = _coerce_kind(m.get("kind", "old"))
        rack_ref = str(
            m.get("rack_id") or m.get("rack") or m.get("rack_name") or ""
        ).strip()
        rack_id = rack_ref
        if rack_id not in rack_ids and rack_ref in rack_name_to_id:
            rack_id = rack_name_to_id[rack_ref]
        online = _as_bool(m.get("online", m.get("is_online", True)), default=True)
        target = m.get("target_id", m.get("target", m.get("replace_target")))
        target_id = str(target).strip() if target not in (None, "") else None
        address = str(m.get("address") or m.get("peer_url") or "").strip()
        if address.startswith("https://"):
            address = address[len("https://"):].split("/")[0].split(":")[0]
        machines.append(
            {
                "id": mid,
                "name": name,
                "kind": kind,
                "rack_id": rack_id,
                "online": online,
                "target_id": target_id,
                "address": address,
            }
        )

    # 机器引用了未显式定义的机架：
    # - 调用方根本没有提供 racks（扁平录入）时，按默认机位上限自动补建；
    # - 调用方显式给出了 racks 时，这属于引用错误，直接报错（前端下拉框本就避免了该情况）。
    racks_explicit = isinstance(raw.get("racks"), list)
    for m in machines:
        if not m["rack_id"]:
            raise ConfigError(
                f"机器「{m['name']}」未选择机架（需要 rack_id / rack 字段或先定义 racks）"
            )
        if m["rack_id"] not in rack_ids:
            if racks_explicit:
                raise ConfigError(
                    f"机器「{m['name']}」选择的机架不存在（rack_id={m['rack_id']!r}），请先定义机架"
                )
            rid = m["rack_id"]
            rack_ids.add(rid)
            racks.append({"id": rid, "name": rid, "capacity": default_capacity})
            rack_name_to_id[rid] = rid

    old_ids = {m["id"] for m in machines if m["kind"] == "old"}
    targeted_by: Dict[str, str] = {}
    for m in machines:
        if m["kind"] != "new":
            continue
        if not m["target_id"]:
            raise ConfigError(
                f"新机「{m['name']}」必须选择换机目标（一台要被替换的旧成员）"
            )
        if m["target_id"] not in old_ids:
            raise ConfigError(
                f"新机「{m['name']}」的换机目标 {m['target_id']!r} 不是已录入的旧成员"
            )
        if m["target_id"] in targeted_by:
            raise ConfigError(
                f"旧成员「{_machine_name(machines, m['target_id'])}」同时被新机"
                f"「{targeted_by[m['target_id']]}」和「{m['name']}」指定为目标；"
                f"一台旧成员只能逐台对应一台新机"
            )
        targeted_by[m["target_id"]] = m["name"]

    return {"racks": racks, "machines": machines}


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "在线", "是")
    return bool(value)


def _machine_name(machines: List[Dict[str, Any]], mid: str) -> str:
    for m in machines:
        if m["id"] == mid:
            return m["name"]
    return mid


# ---------------------------------------------------------------------------
# 运行期状态
# ---------------------------------------------------------------------------

def initial_runtime(config: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    """根据录入的初始在线状态建立实际成员关系。

    旧机：已在机架占位、角色 voting（etcd 投票成员）。
    新机：尚未加入，不占位、角色 none。
    """
    state: Dict[str, Dict[str, Any]] = {}
    for m in config["machines"]:
        if m["kind"] == "old":
            state[m["id"]] = {
                "online": bool(m["online"]),
                "joined": True,
                "role": "voting",  # voting | learner | none | removed
                "caught_up": True,
                "removed": False,
            }
        else:
            state[m["id"]] = {
                "online": bool(m["online"]),
                "joined": False,
                "role": "none",
                "caught_up": False,
                "removed": False,
            }
    return state


def occupies(machine: Dict[str, Any], rt: Dict[str, Any]) -> bool:
    """该机器当前是否占用一个机架机位。

    旧机在被移除下架前始终占位；新机只有加入集群（add learner 确认）后才占位。
    """
    if rt.get("role") == "removed" or rt.get("removed"):
        return False
    if machine["kind"] == "old":
        return True
    return bool(rt.get("joined"))


def apply_action(state: Dict[str, Dict[str, Any]], action: Dict[str, Any]) -> None:
    """把一个步骤的“确认成功”结果应用到实际状态（就地修改）。"""
    kind = action["kind"]
    nid = action["new_id"]
    oid = action["old_id"]
    if kind == "add_learner":
        rt = state[nid]
        rt["joined"] = True
        rt["role"] = "learner"
    elif kind == "wait_catchup":
        state[nid]["caught_up"] = True
    elif kind == "promote":
        state[nid]["role"] = "voting"
    elif kind == "remove_old":
        rt = state[oid]
        rt["role"] = "removed"
        rt["removed"] = True
    else:  # pragma: no cover - 防御
        raise ValueError(f"未知步骤类型: {kind}")


# ---------------------------------------------------------------------------
# 指标与门禁
# ---------------------------------------------------------------------------

def majority_need(voters_total: int) -> int:
    """严格过半所需的最少在线票数：``floor(V/2)+1``。"""
    return voters_total // 2 + 1


def analyze(
    config: Dict[str, List[Dict[str, Any]]], state: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    """计算投票、多数门槛、机架故障余量与机位占用的完整快照。"""
    machines = config["machines"]
    racks = config["racks"]
    by_id = {m["id"]: m for m in machines}

    voter_ids = [m["id"] for m in machines if state[m["id"]]["role"] == "voting"]
    voters_total = len(voter_ids)
    online_voter_ids = [vid for vid in voter_ids if state[vid]["online"]]
    voters_online = len(online_voter_ids)
    need = majority_need(voters_total)
    quorum_ok = voters_total > 0 and voters_online >= need

    rack_fault_rows: List[Dict[str, Any]] = []
    for r in racks:
        rv = [vid for vid in voter_ids if by_id[vid]["rack_id"] == r["id"]]
        rv_online = [vid for vid in rv if state[vid]["online"]]
        remaining = voters_online - len(rv_online)
        safe = voters_total > 0 and remaining >= need
        rack_fault_rows.append(
            {
                "rack_id": r["id"],
                "rack_name": r["name"],
                "votes_total": len(rv),
                "votes_online": len(rv_online),
                "online_voters": [
                    {"id": vid, "name": by_id[vid]["name"]} for vid in rv_online
                ],
                "remaining_after_loss": remaining,
                "need": need,
                "safe": safe,
            }
        )

    worst = None
    if rack_fault_rows:
        worst = min(rack_fault_rows, key=lambda row: row["remaining_after_loss"])

    occupancy_rows: List[Dict[str, Any]] = []
    for r in racks:
        occ_machines = []
        for m in machines:
            rt = state[m["id"]]
            if m["rack_id"] == r["id"] and occupies(m, rt):
                occ_machines.append(
                    {
                        "id": m["id"],
                        "name": m["name"],
                        "kind": m["kind"],
                        "role": rt["role"],
                        "online": bool(rt["online"]),
                        "is_voter": rt["role"] == "voting",
                        "is_learner": rt["role"] == "learner",
                    }
                )
        used = len(occ_machines)
        occupancy_rows.append(
            {
                "rack_id": r["id"],
                "rack_name": r["name"],
                "capacity": r["capacity"],
                "used": used,
                "free": max(0, r["capacity"] - used),
                "over": used > r["capacity"],
                "ok": used <= r["capacity"],
                "members": occ_machines,
            }
        )

    return {
        "voters_total": voters_total,
        "voters_online": voters_online,
        "majority_need": need,
        "quorum_ok": quorum_ok,
        "rack_fault": rack_fault_rows,
        "worst_rack": worst,
        "occupancy": occupancy_rows,
        "slot_peak_ok": all(row["ok"] for row in occupancy_rows),
    }


def _compact_metrics(metrics: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "voters_total": metrics["voters_total"],
        "voters_online": metrics["voters_online"],
        "majority_need": metrics["majority_need"],
        "quorum_ok": metrics["quorum_ok"],
        "worst_remaining": (metrics["worst_rack"] or {}).get("remaining_after_loss"),
        "worst_rack_name": (metrics["worst_rack"] or {}).get("rack_name"),
    }


# ---------------------------------------------------------------------------
# 步骤模板
# ---------------------------------------------------------------------------

def _unit_context(config: Dict[str, List[Dict[str, Any]]], unit: Dict[str, str]):
    machines = config["machines"]
    racks = {r["id"]: r for r in config["racks"]}
    n = next(m for m in machines if m["id"] == unit["new_id"])
    o = next(m for m in machines if m["id"] == unit["old_id"])
    rn = racks[n["rack_id"]]
    ro = racks[o["rack_id"]]
    return n, o, rn, ro


def _action_base(kind: str, n: Dict[str, Any], o: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "kind": kind,
        "unit_id": n["id"],
        "new_id": n["id"],
        "old_id": o["id"],
        "new_name": n["name"],
        "old_name": o["name"],
        "new_rack_id": n["rack_id"],
        "old_rack_id": o["rack_id"],
    }


def _phase_add(config, unit) -> Dict[str, Any]:
    n, o, rn, ro = _unit_context(config, unit)
    a = _action_base("add_learner", n, o)
    peer = f"https://{n.get('address') or n['id']}:2380"
    a.update(
        title=f"将新机「{n['name']}」加入 etcd（learner，不参与计票）",
        command=(
            f"etcdctl --endpoints=https://127.0.0.1:2379 member add {n['id']} "
            f"--learner --peer-urls={peer}"
        ),
        detail=(
            f"在控制面节点执行成员添加；新机 {n['name']} 位于机架「{rn['name']}」，"
            f"加入成功后即占用该机架 1 个机位。learner 只同步数据，不计入投票多数。"
        ),
        preconditions=[
            f"新机「{n['name']}」已就位并可通过 Peer 端口连通"
            + ("（录入状态：在线）" if n["online"] else "（录入状态：离线，需先上电连通）"),
            f"机架「{rn['name']}」机位上限 {rn['capacity']}，加入后占用不得超过上限",
            "当前集群在线投票成员满足变更前法定人数（页面门禁实时校验）",
        ],
        effect=f"成员关系新增 learner「{n['id']}」；机架「{rn['name']}」机位 +1；投票数不变",
    )
    return a


def _phase_catchup(config, unit) -> Dict[str, Any]:
    n, o, rn, ro = _unit_context(config, unit)
    a = _action_base("wait_catchup", n, o)
    a.update(
        title=f"确认新机「{n['name']}」数据追平",
        command=(
            f"etcdctl --endpoints=https://127.0.0.1:2379 member status\n"
            f"etcdctl --endpoints=https://{n.get('address') or n['id']}:2379 endpoint health"
        ),
        detail=(
            "观察 learner 已完成快照/日志追平：member status 中该成员的 RAFT APPLIED "
            "INDEX 与 leader 持续接近、无滞后，endpoint health 正常。追平失败或进度停滞时，"
            "在页面上报失败，系统保留 learner 关系与机位并生成重试/重排步骤。"
        ),
        preconditions=[
            f"learner「{n['id']}」已加入且 Peer 连通正常",
            "确认追平以实际 member status / 监控指标为准（页面逐步确认实际结果）",
        ],
        effect="仅记录追平事实；成员角色与机位不变；追平后才允许提升",
        manual_gate=True,
    )
    return a


def _phase_promote(config, unit) -> Dict[str, Any]:
    n, o, rn, ro = _unit_context(config, unit)
    a = _action_base("promote", n, o)
    a.update(
        title=f"将新机「{n['name']}」提升为投票成员",
        command=(
            f"etcdctl --endpoints=https://127.0.0.1:2379 member promote {n['id']}"
        ),
        detail=(
            f"追平确认后执行提升；提升成功的瞬间「{n['name']}」才开始计票，"
            f"全体投票成员数 V 增加 1（与旧成员「{o['name']}」短暂共存的重叠期）。"
        ),
        preconditions=[
            f"新机「{n['name']}」已确认数据追平",
            "提升前在线投票仍严格超过当前全体投票成员的一半",
        ],
        effect=(
            f"「{n['name']}」角色变为 voting，计票 +1；此时旧成员「{o['name']}」仍在，"
            f"形成新旧投票成员重叠期，随后立即执行移除"
        ),
    )
    return a


def _phase_remove(config, unit) -> Dict[str, Any]:
    n, o, rn, ro = _unit_context(config, unit)
    a = _action_base("remove_old", n, o)
    a.update(
        title=f"移除旧成员「{o['name']}」并下架、释放机位",
        command=(
            f"etcdctl --endpoints=https://127.0.0.1:2379 member remove {o['id']}\n"
            f"# 确认 member list 中已无 {o['id']} 后，下架旧机并释放机架「{ro['name']}」机位"
        ),
        detail=(
            f"在重叠期法定人数满足时移除旧投票成员「{o['name']}」（机架「{ro['name']}」）；"
            f"移除后投票总数回到替换前水平，旧机下架释放机位。本台替换完成后，"
            f"页面校验任意单机架故障下剩余在线票仍过半。"
        ),
        preconditions=[
            f"新机「{n['name']}」已提升为 voting 且在线",
            "移除前（新旧投票成员重叠状态）在线票数严格过半",
            f"移除完成后机架「{ro['name']}」机位释放，占用回落",
        ],
        effect=(
            f"旧成员「{o['id']}」离开投票组并下架，机架「{ro['name']}」机位 -1；"
            f"投票总数 V 恢复为替换前数量；本台换机完成"
        ),
    )
    return a


_PHASE_BUILDERS = [_phase_add, _phase_catchup, _phase_promote, _phase_remove]


def build_macro(
    config: Dict[str, List[Dict[str, Any]]],
    state: Dict[str, Dict[str, Any]],
    unit: Dict[str, str],
) -> List[Dict[str, Any]]:
    """根据单元当前实际进度，生成剩余阶段的动作模板（规范顺序）。

    进度判定（以实际状态为准，支持失败重排后的续跑）：

    - 旧机已移除：单元完成，返回空；
    - 新机已是 voting：只剩 remove_old；
    - 新机已追平（caught_up）：从 promote 开始；
    - 新机已加入（learner）：从 wait_catchup 开始；
    - 否则：从 add_learner 开始，返回完整四步链。
    """
    rt_n = state[unit["new_id"]]
    rt_o = state[unit["old_id"]]
    if rt_o.get("role") == "removed" or rt_o.get("removed"):
        return []
    if rt_n.get("role") == "voting":
        start = 3
    elif rt_n.get("caught_up"):
        start = 2
    elif rt_n.get("joined"):
        start = 1
    else:
        start = 0
    return [builder(config, unit) for builder in _PHASE_BUILDERS[start:]]


def build_units(config: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, str]]:
    """按新机在配置中的出现顺序生成替换单元（new -> target old）。"""
    units: List[Dict[str, str]] = []
    for m in config["machines"]:
        if m["kind"] == "new" and m.get("target_id"):
            units.append({"new_id": m["id"], "old_id": m["target_id"]})
    return units


# ---------------------------------------------------------------------------
# 门禁判定（模拟）
# ---------------------------------------------------------------------------

def _quorum_check(config, state, action) -> Optional[Dict[str, Any]]:
    metrics = analyze(config, state)
    if metrics["quorum_ok"]:
        return None
    return Block(
        code="quorum",
        title="变更前法定人数不足",
        message=(
            f"执行「{PHASE_TITLES[action['kind']]}」前，在线投票成员 "
            f"{metrics['voters_online']}/{metrics['voters_total']}，"
            f"严格过半至少需要 {metrics['majority_need']} 票；"
            f"当前不满足 2×在线 > 全体投票数，成员变更无法安全进行。"
        ),
        hint="先恢复掉线投票成员（页面「成员在线状态」中上报恢复），或调整录入的在线状态后重新生成方案。",
        details={
            "voters_total": metrics["voters_total"],
            "voters_online": metrics["voters_online"],
            "majority_need": metrics["majority_need"],
            "step_kind": action["kind"],
            "unit_id": action["unit_id"],
        },
    ).to_dict()


def _capacity_check(config, state, action) -> Optional[Dict[str, Any]]:
    n = next(m for m in config["machines"] if m["id"] == action["new_id"])
    rack = next(r for r in config["racks"] if r["id"] == n["rack_id"])
    metrics = analyze(config, state)
    row = next(r for r in metrics["occupancy"] if r["rack_id"] == rack["id"])
    used_after = row["used"] + 1  # 新机尚未占位，加入后 +1
    if used_after <= rack["capacity"]:
        return None
    present = "、".join(f"{m['name']}({m['kind'] == 'old' and '旧机' or '新机'})" for m in row["members"])
    return Block(
        code="capacity",
        title="机位上限冲突",
        message=(
            f"新机「{action['new_name']}」加入机架「{rack['name']}」后，该机架将占用 "
            f"{used_after} 个机位，超过机位上限 {rack['capacity']}；"
            f"当前已占用 {row['used']} 个：{present or '（空）'}。"
            f"换机流程要求新机先加入、追平提升后才能移除旧机，重叠期无法通过先删旧机腾位。"
        ),
        hint=(
            "改为把新机录入到尚有空闲机位的机架；或调大该机架机位上限；"
            "若新旧机同机架且上限为 1，任何顺序都无法避免重叠占位。"
        ),
        details={
            "rack_id": rack["id"],
            "rack_name": rack["name"],
            "capacity": rack["capacity"],
            "used_before": row["used"],
            "used_after_join": used_after,
            "new_machine": action["new_name"],
            "occupied_members": [m["name"] for m in row["members"]],
            "unit_id": action["unit_id"],
            "step_kind": action["kind"],
        },
    ).to_dict()


def _rack_fault_check(config, state, action) -> Optional[Dict[str, Any]]:
    """remove_old 之后的单机架故障容错校验。"""
    metrics = analyze(config, state)
    bad = [row for row in metrics["rack_fault"] if not row["safe"]]
    if not bad:
        return None
    worst = min(bad, key=lambda r: r["remaining_after_loss"])
    return Block(
        code="rack_fault",
        title="换机后单机架故障不满足多数",
        message=(
            f"完成「{action['old_name']} → {action['new_name']}」这一台替换后，"
            f"全体投票成员 V={metrics['voters_total']}（过半门槛 "
            f"{metrics['majority_need']}）；若机架「{worst['rack_name']}」整体故障，"
            f"仅剩 {worst['remaining_after_loss']} 张在线票，"
            f"不满足严格过半（需 ≥ {metrics['majority_need']}）。"
        ),
        hint=(
            "调整新机所属机架，使投票分布在更多机架上均衡铺开；"
            "或先替换导致机架集中的单元、改变排列；仍无解时需重新规划机架拓扑。"
        ),
        details={
            "voters_total": metrics["voters_total"],
            "majority_need": metrics["majority_need"],
            "failing_rack_id": worst["rack_id"],
            "failing_rack_name": worst["rack_name"],
            "remaining_after_loss": worst["remaining_after_loss"],
            "rack_rows": metrics["rack_fault"],
            "unit_id": action["unit_id"],
        },
    ).to_dict()


# ---------------------------------------------------------------------------
# 搜索与规划
# ---------------------------------------------------------------------------

def plan_remaining(
    config: Dict[str, List[Dict[str, Any]]],
    state: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """基于当前实际状态规划剩余换机步骤。

    返回::

        {
          "feasible": bool,
          "steps": [action, ...],          # 已按最优顺序展平，带 seq/checks/指标
          "order": [new_id, ...],          # 选中的单元顺序
          "score": float,
          "blockers": [Block.to_dict(),...],
          "metrics": analyze(...),
        }
    """
    units = build_units(config)
    metrics_now = analyze(config, state)

    if not units:
        return {
            "feasible": True,
            "steps": [],
            "order": [],
            "score": 100,
            "blockers": [],
            "metrics": metrics_now,
            "note": "录入中没有需要替换的新机，无需换机步骤。",
        }

    macros: Dict[str, List[Dict[str, Any]]] = {}
    for u in units:
        macros[u["new_id"]] = build_macro(config, state, u)

    # 若某个单元的剩余宏为空（理论上其 old 已 removed，单元已完成），跳过它。
    active_new_ids = [nid for nid in (u["new_id"] for u in units) if macros[nid]]
    if not active_new_ids:
        return {
            "feasible": True,
            "steps": [],
            "order": [],
            "score": 100,
            "blockers": [],
            "metrics": metrics_now,
            "note": "所有换机单元均已完成。",
        }

    candidates: List[Dict[str, Any]] = []
    failures: List[Dict[str, Any]] = []

    for perm in itertools.permutations(active_new_ids):
        sim = copy.deepcopy(state)
        actions: List[Dict[str, Any]] = []
        margins: List[int] = []
        failure: Optional[Dict[str, Any]] = None

        for nid in perm:
            for tpl in macros[nid]:
                kind = tpl["kind"]
                block: Optional[Dict[str, Any]] = None

                # —— 变更前门禁（join/promote/remove 都涉及成员变更或集群操作）——
                if kind in ("add_learner", "promote", "remove_old"):
                    block = _quorum_check(config, sim, tpl)
                if block is None and kind == "add_learner":
                    block = _capacity_check(config, sim, tpl)

                m_before = analyze(config, sim)
                if block is not None:
                    failures.append({**block, "permutation": list(perm)})
                    failure = block
                    break

                apply_action(sim, tpl)
                m_after = analyze(config, sim)

                # —— 每台替换完成后的机架容错硬约束 ——
                if kind == "remove_old":
                    block = _rack_fault_check(config, sim, tpl)
                    if block is not None:
                        failures.append({**block, "permutation": list(perm)})
                        failure = block
                        break

                action = dict(tpl)
                action["seq"] = len(actions) + 1
                action["checks"] = _checks_with_metrics(tpl, m_before, m_after)
                action["metrics_before"] = _compact_metrics(m_before)
                action["metrics_after"] = _compact_metrics(m_after)
                action["warnings"] = _warnings_for_action(tpl, m_before, m_after)
                actions.append(action)

                # 安全裕度（越大越稳健）
                if kind in ("add_learner", "promote", "remove_old"):
                    margins.append(m_before["voters_online"] - m_before["majority_need"])
                if kind == "add_learner":
                    n = next(m for m in config["machines"] if m["id"] == tpl["new_id"])
                    rack = next(r for r in config["racks"] if r["id"] == n["rack_id"])
                    row = next(r for r in m_after["occupancy"] if r["rack_id"] == rack["id"])
                    margins.append(rack["capacity"] - row["used"])
                if kind == "remove_old":
                    worst = m_after["worst_rack"]
                    if worst is not None:
                        margins.append(
                            worst["remaining_after_loss"] - worst["need"]
                        )

            if failure is not None:
                break

        if failure is None and actions:
            candidates.append(
                {
                    "order": list(perm),
                    "steps": actions,
                    "score": min(margins) if margins else 100,
                    "margin_detail": margins,
                }
            )

    if candidates:
        # 严格大于才更新，保证同分情况下采用字典序最早（即配置中出现顺序）的排列，
        # 行为对调用方稳定、可预测。
        best = candidates[0]
        for cand in candidates[1:]:
            if cand["score"] > best["score"]:
                best = cand
        return {
            "feasible": True,
            "steps": best["steps"],
            "order": best["order"],
            "score": best["score"],
            "blockers": [],
            "metrics": metrics_now,
            "candidate_count": len(candidates),
        }

    blockers = _aggregate_blockers(config, state, metrics_now, failures)
    return {
        "feasible": False,
        "steps": [],
        "order": [],
        "score": None,
        "blockers": blockers,
        "metrics": metrics_now,
        "failure_count": len(failures),
    }


def _checks_with_metrics(action, m_before, m_after) -> List[Dict[str, Any]]:
    """基于已计算的前后指标生成校验明细（避免重复分析）。"""
    checks: List[Dict[str, Any]] = []
    if action["kind"] in ("add_learner", "promote", "remove_old"):
        checks.append(
            {
                "key": "quorum",
                "label": "变更前多数门槛",
                "ok": m_before["quorum_ok"],
                "detail": (
                    f"在线投票 {m_before['voters_online']}/{m_before['voters_total']}，"
                    f"需 ≥ {m_before['majority_need']}（{m_before['voters_total'] // 2}+1）"
                ),
            }
        )
    if action["kind"] == "add_learner":
        row = next(
            r for r in m_after["occupancy"]
            if r["rack_id"] == action["new_rack_id"]
        )
        checks.append(
            {
                "key": "capacity",
                "label": "机位上限",
                "ok": row["ok"],
                "detail": f"机架「{row['rack_name']}」加入后占用 {row['used']}/{row['capacity']}",
            }
        )
    if action["kind"] == "wait_catchup":
        checks.append(
            {
                "key": "catchup",
                "label": "追平（人工核对实际结果）",
                "ok": None,
                "detail": "member status 的 applied index 追平、endpoint health 正常后再确认",
                "manual": True,
            }
        )
    if action["kind"] == "promote":
        worst = m_after["worst_rack"]
        if worst is not None:
            checks.append(
                {
                    "key": "overlap_rack",
                    "label": "重叠期机架故障余量（提示，非阻断）",
                    "ok": worst["safe"],
                    "detail": (
                        f"提升后 V={m_after['voters_total']}；最危险机架「{worst['rack_name']}」"
                        f"故障后剩余 {worst['remaining_after_loss']} 票"
                        f"（门槛 {m_after['majority_need']}）；移除旧机后恢复"
                    ),
                    "advisory": True,
                }
            )
    if action["kind"] == "remove_old":
        worst = m_after["worst_rack"]
        checks.append(
            {
                "key": "rack_fault",
                "label": "完成后任意机架故障仍过半",
                "ok": all(r["safe"] for r in m_after["rack_fault"]) and m_after["quorum_ok"],
                "detail": (
                    f"V={m_after['voters_total']}，门槛 {m_after['majority_need']}；"
                    f"最危险机架「{worst['rack_name'] if worst else '-'}」整体故障后"
                    f"剩余 {worst['remaining_after_loss'] if worst else '-'} 票"
                ),
            }
        )
    return checks


def _warnings_for_action(action, m_before, m_after) -> List[str]:
    warnings: List[str] = []
    if action["kind"] == "promote":
        worst = m_after["worst_rack"]
        if worst is not None and not worst["safe"]:
            warnings.append(
                f"提升后、移除旧成员前的重叠期，机架「{worst['rack_name']}」若整体故障，"
                f"剩余 {worst['remaining_after_loss']} 票未过半；请紧接着完成移除旧机步骤，"
                f"不要在重叠期停留或进行其他变更。"
            )
    return warnings


def _aggregate_blockers(
    config, state, metrics_now: Dict[str, Any], failures: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """从所有排列的失败记录中提炼最可操作的阻断原因（去重、排序）。"""
    blockers: List[Block] = []
    seen_codes = set()

    # 1) 当前实际状态本身就没有法定人数 —— 最优先、最可操作。
    if not metrics_now["quorum_ok"]:
        online_names = [
            m["name"]
            for m in config["machines"]
            if state[m["id"]]["role"] == "voting" and state[m["id"]]["online"]
        ]
        offline_names = [
            m["name"]
            for m in config["machines"]
            if state[m["id"]]["role"] == "voting" and not state[m["id"]]["online"]
        ]
        blockers.append(
            Block(
                code="quorum",
                title="当前集群在线投票不足半数",
                message=(
                    f"当前投票成员 V={metrics_now['voters_total']}，在线 "
                    f"{metrics_now['voters_online']} 张（{ '、'.join(online_names) or '无' }），"
                    f"严格过半至少需要 {metrics_now['majority_need']} 张；"
                    f"离线投票成员：{ '、'.join(offline_names) or '无' }。"
                    f"任何成员变更前都必须先恢复法定人数。"
                ),
                hint="在工作台「成员在线状态」中将掉线成员上报为恢复在线后，系统会自动重新规划；"
                "若机器确实不可恢复，需先人工处置集群。",
                details={
                    "voters_total": metrics_now["voters_total"],
                    "voters_online": metrics_now["voters_online"],
                    "majority_need": metrics_now["majority_need"],
                    "offline_voters": offline_names,
                },
            )
        )
        seen_codes.add("quorum_current")

    # 2) 机位冲突：取超员最严重的一条。
    cap_failures = [f for f in failures if f.get("code") == "capacity"]
    if cap_failures:
        worst_cap = max(cap_failures, key=lambda f: f["details"].get("used_after_join", 0)
                        - f["details"].get("capacity", 0))
        d = worst_cap["details"]
        blockers.append(
            Block(
                code="capacity",
                title="存在无法避开的机位上限冲突",
                message=worst_cap["message"],
                hint=worst_cap.get("hint", ""),
                details=d,
            )
        )
        seen_codes.add("capacity")

    # 3) 机架故障集中：取余量最小的一条。
    rack_failures = [f for f in failures if f.get("code") == "rack_fault"]
    if rack_failures:
        worst_rack = min(
            rack_failures,
            key=lambda f: f["details"].get("remaining_after_loss", 10**9),
        )
        blockers.append(
            Block(
                code="rack_fault",
                title="替换完成后无法承受任一机架故障",
                message=worst_rack["message"],
                hint=worst_rack.get("hint", ""),
                details=worst_rack["details"],
            )
        )
        seen_codes.add("rack_fault")

    # 4) 序列中途的法定人数失败（当前状态合规但执行到某门禁时失效）。
    mid_quorum = [f for f in failures if f.get("code") == "quorum"]
    if mid_quorum and not any(b.code == "quorum" for b in blockers):
        reps = mid_quorum[0]
        blockers.append(
            Block(
                code="quorum",
                title="部分替换顺序在中途丧失法定人数",
                message=reps["message"],
                hint=reps.get("hint", "调整替换顺序或先恢复掉线成员后重试。"),
                details=reps.get("details", {}),
            )
        )

    # 5) 兜底：理论上不应发生。
    if not blockers:
        blockers.append(
            Block(
                code="no_feasible_order",
                title="未找到可行的换机顺序",
                message="枚举全部替换顺序后均未通过安全门禁，但未提炼出具体原因，请检查配置与实际状态。",
                hint="可尝试减少同时替换的单元数，或通过事件上报更新成员在线状态后重新规划。",
                details={"failure_count": len(failures)},
            )
        )

    return [b.to_dict() for b in blockers]


# ---------------------------------------------------------------------------
# 示例配置
# ---------------------------------------------------------------------------

def example_configs() -> Dict[str, Dict[str, Any]]:
    """内置四个教学/自测场景，键为示例 key。"""
    standard = {
        "name": "标准三机架逐台替换（可完成）",
        "description": "3 旧 3 新，每机架 1 旧 1 新、机位上限 2，全部在线；按 A→B→C 逐台替换。",
        "racks": [
            {"id": "ra", "name": "机架 A", "capacity": 2},
            {"id": "rb", "name": "机架 B", "capacity": 2},
            {"id": "rc", "name": "机架 C", "capacity": 2},
        ],
        "machines": [
            {"id": "old-a1", "name": "etcd-A1（旧）", "kind": "old", "rack_id": "ra",
             "online": True, "address": "10.10.1.11"},
            {"id": "old-b1", "name": "etcd-B1（旧）", "kind": "old", "rack_id": "rb",
             "online": True, "address": "10.10.2.11"},
            {"id": "old-c1", "name": "etcd-C1（旧）", "kind": "old", "rack_id": "rc",
             "online": True, "address": "10.10.3.11"},
            {"id": "new-a2", "name": "etcd-A2（新）", "kind": "new", "rack_id": "ra",
             "online": True, "target_id": "old-a1", "address": "10.10.1.21"},
            {"id": "new-b2", "name": "etcd-B2（新）", "kind": "new", "rack_id": "rb",
             "online": True, "target_id": "old-b1", "address": "10.10.2.21"},
            {"id": "new-c2", "name": "etcd-C2（新）", "kind": "new", "rack_id": "rc",
             "online": True, "target_id": "old-c1", "address": "10.10.3.21"},
        ],
    }

    capacity_blocked = {
        "name": "同机架机位上限 1（机位无解）",
        "description": "机架 A 上限 1，新机 A2 与旧机 A1 同机架，加入重叠期必然 2>1。",
        "racks": [
            {"id": "ra", "name": "机架 A", "capacity": 1},
            {"id": "rb", "name": "机架 B", "capacity": 2},
            {"id": "rc", "name": "机架 C", "capacity": 2},
        ],
        "machines": [
            {"id": "old-a1", "name": "etcd-A1（旧）", "kind": "old", "rack_id": "ra",
             "online": True, "address": "10.10.1.11"},
            {"id": "old-b1", "name": "etcd-B1（旧）", "kind": "old", "rack_id": "rb",
             "online": True, "address": "10.10.2.11"},
            {"id": "old-c1", "name": "etcd-C1（旧）", "kind": "old", "rack_id": "rc",
             "online": True, "address": "10.10.3.11"},
            {"id": "new-a2", "name": "etcd-A2（新）", "kind": "new", "rack_id": "ra",
             "online": True, "target_id": "old-a1", "address": "10.10.1.21"},
        ],
    }

    quorum_blocked = {
        "name": "两台旧成员离线（多数不足，可恢复）",
        "description": "B1/C1 录入为离线，初始在线投票 1/3；先在页面上报恢复在线即可重新规划。",
        "racks": [
            {"id": "ra", "name": "机架 A", "capacity": 2},
            {"id": "rb", "name": "机架 B", "capacity": 2},
            {"id": "rc", "name": "机架 C", "capacity": 2},
        ],
        "machines": [
            {"id": "old-a1", "name": "etcd-A1（旧）", "kind": "old", "rack_id": "ra",
             "online": True, "address": "10.10.1.11"},
            {"id": "old-b1", "name": "etcd-B1（旧）", "kind": "old", "rack_id": "rb",
             "online": False, "address": "10.10.2.11"},
            {"id": "old-c1", "name": "etcd-C1（旧）", "kind": "old", "rack_id": "rc",
             "online": False, "address": "10.10.3.11"},
            {"id": "new-a2", "name": "etcd-A2（新）", "kind": "new", "rack_id": "ra",
             "online": True, "target_id": "old-a1", "address": "10.10.1.21"},
            {"id": "new-b2", "name": "etcd-B2（新）", "kind": "new", "rack_id": "rb",
             "online": True, "target_id": "old-b1", "address": "10.10.2.21"},
            {"id": "new-c2", "name": "etcd-C2（新）", "kind": "new", "rack_id": "rc",
             "online": True, "target_id": "old-c1", "address": "10.10.3.21"},
        ],
    }

    rack_concentration = {
        "name": "两票集中在机架 A（机架故障不达标）",
        "description": "4 个旧投票中 2 个在机架 A，两台新机仍放在 A 替换；A 整体故障后仅剩 2/4。",
        "racks": [
            {"id": "ra", "name": "机架 A", "capacity": 3},
            {"id": "rb", "name": "机架 B", "capacity": 3},
            {"id": "rc", "name": "机架 C", "capacity": 3},
        ],
        "machines": [
            {"id": "old-a1", "name": "etcd-A1（旧）", "kind": "old", "rack_id": "ra",
             "online": True, "address": "10.10.1.11"},
            {"id": "old-a2", "name": "etcd-A2-old（旧）", "kind": "old", "rack_id": "ra",
             "online": True, "address": "10.10.1.12"},
            {"id": "old-b1", "name": "etcd-B1（旧）", "kind": "old", "rack_id": "rb",
             "online": True, "address": "10.10.2.11"},
            {"id": "old-c1", "name": "etcd-C1（旧）", "kind": "old", "rack_id": "rc",
             "online": True, "address": "10.10.3.11"},
            {"id": "new-a1", "name": "etcd-A3（新）", "kind": "new", "rack_id": "ra",
             "online": True, "target_id": "old-a1", "address": "10.10.1.21"},
            {"id": "new-a2", "name": "etcd-A4（新）", "kind": "new", "rack_id": "ra",
             "online": True, "target_id": "old-a2", "address": "10.10.1.22"},
        ],
    }

    return {
        "standard": standard,
        "capacity_blocked": capacity_blocked,
        "quorum_blocked": quorum_blocked,
        "rack_concentration": rack_concentration,
    }
