/* etcd 换机助手前端（原生 JS，无外部依赖，可离线运行） */
"use strict";

const MAX_MACHINES = 8;
let currentSession = null;
let uidSeq = 0;
const nextUid = (p) => `${p}-${Date.now().toString(36)}-${++uidSeq}`;

/* ---------------- 工具 ---------------- */

function esc(value) {
  if (value === null || value === undefined) return "";
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts);
  if (isNaN(d.getTime())) return ts;
  return d.toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

let toastTimer = null;
function toast(message, kind = "info") {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.className = `toast ${kind === "error" ? "error" : kind === "success" ? "success" : ""}`;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3600);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* 非 JSON */ }
  if (!res.ok) {
    const err = new Error((data && data.error && data.error.message) || `请求失败（HTTP ${res.status}）`);
    err.code = data && data.error && data.error.code;
    err.session = data && data.session;
    err.status = res.status;
    throw err;
  }
  return data;
}

/* ---------------- 操作回执（流式：先结果，后完整明细） ----------------
 *
 * 确认 / 事件 / 重排三个操作的响应是一份完整 JSON：
 *   {"ok":…, "error"?,"receipt":{…}, …, "session":{…完整视图（可能很长）…}}
 * 服务端先发送头部（处理结果 / 拒绝原因 / 处理后的当前步骤 / 计数），
 * 再逐块发送归档明细。本模块用同一个请求分两段消费：
 *   1) 头部到达 → 立即显示处理结果与处理后的当前步骤（拒绝则先给原因）；
 *   2) 完整回执收齐 → 刷新整个工作台。
 * receipt.op_seq 是服务端会话内单调递增的操作序号：迟到的旧回执
 * （头部或明细）不得把页面切回旧路线。
 */

const SESSION_MARK = ',"session":';
let receiptSessionId = null;   // 当前回执防护所属的会话
let lastAppliedOpSeq = 0;      // 已应用到页面的最大服务端操作序号

function resetOpGuard(sessionId) {
  receiptSessionId = sessionId;
  lastAppliedOpSeq = 0;
}

function shouldApplyReceipt(head) {
  const r = head && head.receipt;
  if (!r || r.session_id !== receiptSessionId) return false;
  if (r.op_seq < lastAppliedOpSeq) return false; // 迟到的旧回执
  lastAppliedOpSeq = r.op_seq;
  return true;
}

async function apiOp(path, options = {}) {
  /* 流式提交操作：头部到达即渲染回执横幅，完整正文收齐后刷新工作台。 */
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.body || !res.body.getReader) {
    // 无流式读取能力的环境：退化为一次性读取完整 JSON
    const data = await res.json().catch(() => null);
    if (data) handleOpHead(data, res.status);
    handleOpFull(data, res.status);
    return { status: res.status, head: data, full: data };
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let text = "";
  let head = null;
  let headDone = false;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    text += decoder.decode(value, { stream: true });
    if (!headDone) {
      const idx = text.indexOf(SESSION_MARK);
      if (idx !== -1) {
        headDone = true;
        try { head = JSON.parse(text.slice(0, idx) + "}"); } catch (_) { head = null; }
        if (head) handleOpHead(head, res.status);
      }
    }
  }
  text += decoder.decode();
  let full = null;
  try { full = text ? JSON.parse(text) : null; } catch (_) { full = null; }
  if (!headDone && full) handleOpHead(full, res.status); // 无 session 的小响应（如 404）
  handleOpFull(full, res.status);
  return { status: res.status, head, full };
}

function handleOpHead(head, httpStatus) {
  if (!head) return;
  if (!head.receipt) {
    // 没有回执上下文的拒绝（如会话不存在）：直接给出原因
    if (head.error) toast(head.error.message || `操作被拒绝（HTTP ${httpStatus}）`, "error");
    return;
  }
  if (!shouldApplyReceipt(head)) return; // 迟到的旧回执头部，忽略
  renderOpReceipt(head, null);
  if (head.ok) {
    toast(head.receipt.summary || "操作已入账", "success");
  } else {
    toast((head.error && head.error.message) || "操作被拒绝", "error");
  }
}

function handleOpFull(full, httpStatus) {
  if (!full) {
    toast(`回执正文接收失败（HTTP ${httpStatus}），正在重新同步…`, "error");
    resyncSession();
    return;
  }
  if (full.receipt) {
    if (!shouldApplyReceipt(full)) return; // 迟到的旧回执明细，不得切回旧路线
    if (full.session) renderSession(full.session);
    renderOpReceipt(full, full.session || null);
  } else if (full.session) {
    renderSession(full.session);
  }
}

function renderOpReceipt(head, session) {
  const r = head.receipt;
  const box = document.getElementById("op-receipt");
  if (!box) return;
  box.hidden = false;
  const ok = head.ok && r.accepted;
  const err = head.error;
  const cur = r.current_step;
  const counts = r.counts || {};
  const stateText = (STATUS_META[r.status] || {}).text || r.status;
  const tail = session
    ? `<span class="op-receipt-done">✓ 完整回执已收齐（归档明细 ${counts.archived_steps ?? "?"} 条）</span>`
    : `<span class="op-receipt-streaming">完整回执接收中…（结果已入账，无需等待）</span>`;
  box.className = `op-receipt ${ok ? "ok" : "rejected"}`;
  box.innerHTML = `
    <div class="op-receipt-head">
      <span class="op-receipt-badge">${ok ? "✓ 已入账" : "✗ 已拒绝"}</span>
      <span class="op-receipt-seq">回执 #${r.op_seq} · 规划 r${r.rev} · ${esc(stateText)}</span>
      ${tail}
    </div>
    ${err ? `<div class="op-receipt-error">${esc(err.code)}：${esc(err.message)}</div>` : ""}
    <div class="op-receipt-summary">${esc(r.summary || "")}</div>
    ${cur
      ? `<div class="op-receipt-current">处理后的当前步骤：<span class="kind-tag k-${esc(cur.kind)}">${kindLabel(cur.kind)}</span> ${esc(cur.title)}</div>`
      : `<div class="op-receipt-current">处理后无待执行步骤。</div>`}
    <div class="op-receipt-counts">完成 ${counts.completed_steps} · 待办 ${counts.pending_steps} · 归档 ${counts.archived_steps}（以本次操作处理完毕时为准）</div>
  `;
}

async function resyncSession() {
  /* 回执中断等异常时，用一次 GET 重新同步；仍受 op_seq 防护约束。 */
  if (!currentSession) return;
  try {
    const data = await api(`/api/sessions/${currentSession.id}`);
    const s = data && data.session;
    if (!s) return;
    const seq = s.op_seq || 0;
    if (receiptSessionId !== s.id || seq >= lastAppliedOpSeq) {
      receiptSessionId = s.id;
      lastAppliedOpSeq = Math.max(lastAppliedOpSeq, seq);
      renderSession(s);
    }
  } catch (_) { /* 保留现状 */ }
}

/* ---------------- 配置表单 ---------------- */

const rackRows = () => Array.from(document.querySelectorAll("#rack-rows tr"));
const machineRows = () => Array.from(document.querySelectorAll("#machine-rows tr"));

function rackOptions(selectedId) {
  const opts = rackRows().map((tr) => {
    const id = tr.dataset.id;
    const name = tr.querySelector(".r-name").value.trim() || id;
    return `<option value="${esc(id)}"${id === selectedId ? " selected" : ""}>${esc(name)}</option>`;
  });
  return opts.join("");
}

function oldMachineOptions(selectedId, includeBlank) {
  const olds = machineRows()
    .map((tr) => ({ id: tr.dataset.id, name: tr.querySelector(".m-name").value.trim() || tr.dataset.id }))
    .filter((_, i) => machineRows()[i].querySelector(".m-kind").value === "old");
  let html = includeBlank
    ? `<option value="">选择换机目标…</option>`
    : `<option value="">— 不适用 —</option>`;
  html += olds.map((m) =>
    `<option value="${esc(m.id)}"${m.id === selectedId ? " selected" : ""}>${esc(m.name)}</option>`
  ).join("");
  return html;
}

function refreshRackSelects() {
  machineRows().forEach((tr) => {
    const sel = tr.querySelector(".m-rack");
    const cur = sel.value;
    sel.innerHTML = rackOptions(cur);
    if (!rackRows().some((r) => r.dataset.id === cur)) {
      sel.selectedIndex = 0;
    }
  });
}

function refreshTargetSelects() {
  machineRows().forEach((tr) => {
    const kind = tr.querySelector(".m-kind").value;
    const sel = tr.querySelector(".m-target");
    const cur = sel.value;
    if (kind === "new") {
      sel.disabled = false;
      sel.innerHTML = oldMachineOptions(cur, true);
      if (cur && !Array.from(sel.options).some((o) => o.value === cur)) sel.value = "";
    } else {
      sel.disabled = true;
      sel.innerHTML = `<option value="">旧成员（本身是目标）</option>`;
      sel.value = "";
    }
  });
  updateMachineCount();
}

function updateMachineCount() {
  const n = machineRows().length;
  document.getElementById("machine-count").textContent = `${n} / ${MAX_MACHINES}`;
  document.getElementById("btn-add-machine").disabled = n >= MAX_MACHINES;
}

function addRack(data = {}) {
  const id = data.id || nextUid("rack");
  const tr = document.createElement("tr");
  tr.dataset.id = id;
  tr.innerHTML = `
    <td><input type="text" class="r-name" maxlength="40" value="${esc(data.name || "")}" placeholder="例如：机架 A" /></td>
    <td><input type="number" class="r-cap" min="1" max="64" step="1" value="${esc(data.capacity ?? 2)}" /></td>
    <td><button type="button" class="row-del" data-act="del-rack" title="删除机架">删除</button></td>
  `;
  document.getElementById("rack-rows").appendChild(tr);
  tr.querySelector(".r-name").addEventListener("input", refreshRackSelects);
  refreshRackSelects();
  return tr;
}

function addMachine(data = {}) {
  const id = data.id || nextUid("m");
  const tr = document.createElement("tr");
  tr.dataset.id = id;
  const kind = data.kind || "old";
  tr.innerHTML = `
    <td><input type="text" class="m-name" maxlength="40" value="${esc(data.name || "")}" placeholder="例如：etcd-A1" /></td>
    <td>
      <select class="m-kind">
        <option value="old"${kind === "old" ? " selected" : ""}>旧成员</option>
        <option value="new"${kind === "new" ? " selected" : ""}>新机</option>
      </select>
    </td>
    <td><select class="m-rack"></select></td>
    <td class="check-cell"><input type="checkbox" class="m-online"${data.online === false ? "" : " checked"} /></td>
    <td><select class="m-target" disabled></select></td>
    <td><input type="text" class="m-addr addr-input" maxlength="64" value="${esc(data.address || "")}" placeholder="10.0.0.11" /></td>
    <td><button type="button" class="row-del" data-act="del-machine" title="删除机器">删除</button></td>
  `;
  document.getElementById("machine-rows").appendChild(tr);
  tr.querySelector(".m-kind").addEventListener("change", refreshTargetSelects);
  refreshRackSelects();
  refreshTargetSelects();
  // 恢复目标选择（refreshTargetSelects 会保留同值）
  if (kind === "new" && data.target_id) {
    const sel = tr.querySelector(".m-target");
    sel.value = data.target_id;
  }
  updateMachineCount();
  return tr;
}

function clearForm() {
  document.getElementById("rack-rows").innerHTML = "";
  document.getElementById("machine-rows").innerHTML = "";
  document.getElementById("form-error").hidden = true;
  addRack({ name: "机架 A", capacity: 2 });
  addRack({ name: "机架 B", capacity: 2 });
  addMachine({ name: "旧成员 1", kind: "old", rack_id: null, online: true });
  const firstRack = rackRows()[0].dataset.id;
  machineRows()[0].querySelector(".m-rack").value = firstRack;
  updateMachineCount();
}

function collectConfig() {
  const racks = rackRows().map((tr) => ({
    id: tr.dataset.id,
    name: tr.querySelector(".r-name").value.trim(),
    capacity: Number(tr.querySelector(".r-cap").value),
  }));
  const machines = machineRows().map((tr) => {
    const kind = tr.querySelector(".m-kind").value;
    return {
      id: tr.dataset.id,
      name: tr.querySelector(".m-name").value.trim(),
      kind,
      rack_id: tr.querySelector(".m-rack").value,
      online: tr.querySelector(".m-online").checked,
      target_id: kind === "new" ? (tr.querySelector(".m-target")?.value || null) : null,
      address: tr.querySelector(".m-addr").value.trim(),
    };
  });
  return { racks, machines };
}

function clientValidate(cfg) {
  const errors = [];
  if (cfg.racks.length === 0) errors.push("请至少定义一个机架。");
  cfg.racks.forEach((r, i) => {
    if (!r.name) errors.push(`第 ${i + 1} 个机架缺少名称。`);
    if (!Number.isInteger(r.capacity) || r.capacity < 1) errors.push(`机架「${r.name || i + 1}」的机位上限必须是 ≥1 的整数。`);
  });
  if (cfg.machines.length === 0) errors.push("请至少录入一台机器。");
  if (cfg.machines.length > MAX_MACHINES) errors.push(`机器合计最多 ${MAX_MACHINES} 台。`);
  cfg.machines.forEach((m) => {
    if (!m.name) errors.push("存在未填写名称的机器。");
    if (!m.rack_id) errors.push(`机器「${m.name}」未选择机架。`);
    if (m.kind === "new" && !m.target_id) errors.push(`新机「${m.name}」必须选择换机目标（旧成员）。`);
  });
  const targets = cfg.machines.filter((m) => m.kind === "new").map((m) => m.target_id);
  if (new Set(targets).size !== targets.length) errors.push("同一台旧成员不能被多台新机同时指定为换机目标。");
  return errors;
}

function showFormError(messages) {
  const box = document.getElementById("form-error");
  box.textContent = Array.isArray(messages) ? messages.join("\n") : String(messages);
  box.hidden = false;
}

async function loadExample(key) {
  try {
    const cfg = await api(`/api/examples/${encodeURIComponent(key)}`);
    document.getElementById("rack-rows").innerHTML = "";
    document.getElementById("machine-rows").innerHTML = "";
    document.getElementById("form-error").hidden = true;
    cfg.racks.forEach((r) => addRack(r));
    cfg.machines.forEach((m) => addMachine(m));
    // addMachine 内部 refreshRackSelects 会按当前机架填充；显式恢复 rack 选择
    machineRows().forEach((tr, i) => {
      const m = cfg.machines[i];
      tr.querySelector(".m-rack").value = m.rack_id;
      if (m.kind === "new" && m.target_id) tr.querySelector(".m-target").value = m.target_id;
    });
    toast(`已载入示例：${cfg.name}`, "success");
  } catch (e) {
    toast(`载入示例失败：${e.message}`, "error");
  }
}

async function loadExampleBar() {
  try {
    const data = await api("/api/examples");
    const bar = document.getElementById("example-bar");
    data.examples.forEach((ex) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "example-btn";
      btn.textContent = ex.name;
      btn.title = ex.description;
      btn.dataset.key = ex.key;
      btn.addEventListener("click", () => loadExample(ex.key));
      bar.appendChild(btn);
    });
    // 默认载入标准场景，方便直接体验
    if (data.examples.some((e) => e.key === "standard")) {
      await loadExample("standard");
    }
  } catch (e) {
    toast("示例列表加载失败：" + e.message, "error");
  }
}

/* ---------------- 工作台渲染 ---------------- */

const STATUS_META = {
  running: { text: "执行中", cls: "badge-running" },
  blocked: { text: "无可行方案", cls: "badge-blocked" },
  completed: { text: "已完成", cls: "badge-completed" },
};

function roleChipClass(m) {
  // 机位行成员摘要的角色在 m.role；机器清单视图的角色在 m.runtime.role
  const role = m.role !== undefined ? m.role : m.runtime && m.runtime.role;
  if (role === "removed") return "removed";
  if (role === "learner") return "learner";
  if (role === "voting" && m.kind === "new") return "new-voter";
  if (role === "voting" && m.kind === "old") return "old-voter";
  return "";
}

function renderMetrics(s) {
  const m = s.metrics;
  document.getElementById("session-id").textContent = s.id.slice(0, 12) + "…";
  const st = STATUS_META[s.status] || STATUS_META.running;
  const badge = document.getElementById("session-status");
  badge.textContent = st.text;
  badge.className = `badge ${st.cls}`;
  document.getElementById("session-rev").textContent = `规划版本 r${s.rev} · 创建于 ${fmtTime(s.created_at)}`;

  document.getElementById("metric-voters").textContent = m.voters_total;
  const onlineEl = document.getElementById("metric-online");
  onlineEl.textContent = m.voters_online;
  onlineEl.className = "metric-value " + (m.quorum_ok ? "ok" : "bad");
  document.getElementById("metric-online-sub").textContent =
    `全体 V=${m.voters_total} · ${m.quorum_ok ? "变更前多数满足" : "变更前多数不满足"}`;
  const needEl = document.getElementById("metric-need");
  needEl.textContent = m.majority_need;
  needEl.className = "metric-value " + (m.quorum_ok ? "ok" : "warn");

  const worst = m.worst_rack;
  const worstEl = document.getElementById("metric-worst");
  const worstSub = document.getElementById("metric-worst-sub");
  if (worst) {
    worstEl.textContent = worst.remaining_after_loss;
    worstEl.className = "metric-value " + (worst.safe ? "ok" : "bad");
    worstSub.textContent = `最危险机架：${worst.rack_name}（门槛 ${worst.need}）`;
  } else {
    worstEl.textContent = "–";
    worstEl.className = "metric-value";
    worstSub.textContent = "未定义机架";
  }

  const totalUsed = s.occupancy.reduce((a, r) => a + r.used, 0);
  const totalCap = s.occupancy.reduce((a, r) => a + r.capacity, 0);
  const peak = s.occupancy.reduce((a, r) => (r.capacity > 0 && r.used / r.capacity > a.ratio ? { ratio: r.used / r.capacity, row: r } : a), { ratio: -1, row: null }).row;
  document.getElementById("metric-slots").textContent = `${totalUsed}/${totalCap}`;
  const slotEl = document.getElementById("metric-slots");
  slotEl.className = "metric-value " + (s.occupancy.every((r) => r.ok) ? "" : "bad");
  document.getElementById("metric-slots-sub").textContent = peak
    ? `最高占用：${peak.rack_name} ${peak.used}/${peak.capacity}`
    : "—";
}

function renderBlockers(s) {
  const panel = document.getElementById("blockers-panel");
  if (s.status === "blocked" && s.blockers.length) {
    panel.hidden = false;
    document.getElementById("blockers-list").innerHTML = s.blockers.map((b) => `
      <div class="blocker-item">
        <div><span class="blocker-code">${esc(b.code)}</span><span class="blocker-title">${esc(b.title)}</span></div>
        <p class="blocker-msg">${esc(b.message)}</p>
        ${b.hint ? `<p class="blocker-hint">${esc(b.hint)}</p>` : ""}
      </div>`).join("");
  } else {
    panel.hidden = true;
    document.getElementById("blockers-list").innerHTML = "";
  }

  const done = document.getElementById("complete-banner");
  if (s.status === "completed") {
    done.hidden = false;
    const finalV = s.metrics.voters_total;
    document.getElementById("complete-text").textContent =
      `共确认 ${s.counts.completed_steps} 个步骤，${s.counts.new_machines} 台新机全部提升为投票成员、` +
      `${s.counts.old_machines} 台旧成员全部移除；最终投票成员 ${finalV} 名、在线 ${s.metrics.voters_online} 名，` +
      `任意单机架故障后剩余在线票仍过半。`;
  } else {
    done.hidden = true;
  }
}

function renderOccupancy(s) {
  document.getElementById("occupancy-body").innerHTML = s.occupancy.map((r) => {
    const pct = r.capacity ? Math.min(100, Math.round((r.used / r.capacity) * 100)) : 0;
    const fillCls = r.over ? "over" : r.used >= r.capacity ? "full" : "";
    const chips = r.members.map((m) => {
      const cls = roleChipClass(m);
      const offline = !m.online;
      const tag = m.role === "voting" ? "投票" : m.role === "learner" ? "Learner" : m.role === "removed" ? "已移除" : "未加入";
      return `<span class="machine-chip ${cls}" title="${esc(m.name)}｜${esc(tag)}｜${m.online ? "在线" : "离线"}">
        <span class="chip-dot ${offline ? "offline" : ""}"></span>
        <span class="chip-name">${esc(m.name)}</span>
        <span class="chip-role-tag">${esc(tag)}</span>
      </span>`;
    }).join("");
    return `
      <div class="rack-block ${r.over ? "over" : ""}">
        <div class="rack-head-row">
          <span class="rack-name">🏗️ ${esc(r.rack_name)}</span>
          <span class="rack-usage-text ${r.over ? "over" : ""}">机位 ${r.used}/${r.capacity}${r.over ? "（超限！）" : ` · 空闲 ${r.free}`}</span>
        </div>
        <div class="usage-bar"><div class="usage-fill ${fillCls}" style="width:${pct}%"></div></div>
        <div class="chip-row">${chips || '<span class="empty-slot-hint">无机位占用</span>'}</div>
      </div>`;
  }).join("");

  const body = document.getElementById("rack-fault-body");
  body.innerHTML = s.rack_fault.map((r) => `
    <tr>
      <td><strong>${esc(r.rack_name)}</strong></td>
      <td>${r.votes_total}（在线 ${r.votes_online}）</td>
      <td>${r.remaining_after_loss} / 需 ≥ ${r.need}</td>
      <td class="${r.safe ? "pass" : "fail"}">${r.safe ? "✓ 过半" : "✗ 不过半"}</td>
    </tr>`).join("");
}

function renderDrift(s) {
  const box = document.getElementById("drift-list");
  const rackName = Object.fromEntries(s.config.racks.map((r) => [r.id, r.name]));
  box.innerHTML = s.machines.map((m) => {
    const rt = m.runtime;
    const online = !!rt.online;
    const stateText = m.role_label;
    return `
      <div class="drift-item ${online ? "" : "is-offline"}">
        <div class="drift-meta">
          <div class="drift-name">
            <span class="online-pill ${online ? "on" : "off"}">${online ? "在线" : "离线"}</span>
            ${esc(m.name)}
          </div>
          <div class="drift-sub">${esc(rackName[m.rack_id] || m.rack_id)} · ${esc(stateText)}${m.counts_as_vote ? " · 计票" : ""}${m.occupies ? " · 占机位" : " · 未占机位"}</div>
        </div>
        <div class="drift-btns">
          ${online
            ? `<button type="button" class="btn btn-danger-outline btn-sm" data-act="event" data-type="member_offline" data-mid="${esc(m.id)}">上报掉线</button>`
            : `<button type="button" class="btn btn-success btn-sm" data-act="event" data-type="member_online" data-mid="${esc(m.id)}">恢复在线</button>`}
        </div>
      </div>`;
  }).join("");
}

function checkChipHtml(c) {
  let icon = "•";
  let cls = "";
  if (c.manual) { icon = "☐"; cls = "manual"; }
  else if (c.ok === true) { icon = "✓"; cls = "ok"; }
  else if (c.ok === false) { icon = "✗"; cls = c.advisory ? "advisory-bad" : "bad"; }
  return `<div class="check-chip ${cls}"><span class="check-icon">${icon}</span><span><span class="check-label">${esc(c.label)}：</span>${esc(c.detail)}</span></div>`;
}

function stepBodyHtml(step, opts = {}) {
  const isActive = opts.active;
  const isDone = opts.done;
  const statusTag = isDone
    ? `<span class="step-status-tag done">✓ 已确认${step.confirmed_at ? " · " + fmtTime(step.confirmed_at) : ""}</span>`
    : isActive
      ? `<span class="step-status-tag active">● 当前步骤</span>`
      : `<span class="step-status-tag pending">待执行</span>`;

  const checks = (step.checks || []).map(checkChipHtml).join("");
  const warnings = (step.warnings || []).map((w) => `<div class="step-warning">⚠️ ${esc(w)}</div>`).join("");

  const confirmBox = isActive ? `
    <div class="confirm-box">
      <textarea class="confirm-note" id="confirm-note" maxlength="1000" placeholder="可选：记录实际观察（如 member status 的 applied index、滞后、命令输出摘要）"></textarea>
      <div class="confirm-actions">
        <button type="button" class="btn btn-success" data-act="confirm" data-outcome="success" data-step-id="${esc(step.id)}">✓ 确认实际结果成功</button>
        <button type="button" class="btn btn-danger-outline" data-act="confirm" data-outcome="failed" data-step-id="${esc(step.id)}">✗ 上报失败 / 结果不符</button>
      </div>
    </div>` : "";

  const noteRecord = isDone && step.note ? `<div class="record-note">备注：${esc(step.note)}</div>` : "";

  return `
    <div class="step-title-row">
      <span class="kind-tag k-${esc(step.kind)}">${kindLabel(step.kind)}</span>
      <span class="step-title">${esc(step.title)}</span>
      ${statusTag}
    </div>
    <p class="step-detail">${esc(step.detail)}</p>
    <div class="step-command"><span class="cmd-text">${esc(step.command)}</span><button type="button" class="copy-btn" data-act="copy-cmd">复制</button></div>
    <div class="step-meta-grid">
      <div class="meta-block">
        <div class="meta-label">执行前条件</div>
        <ul>${(step.preconditions || []).map((p) => `<li>${esc(p)}</li>`).join("")}</ul>
      </div>
      <div class="meta-block effect">
        <div class="meta-label">预期效果（成员关系 / 机位 / 计票）</div>
        <div>${esc(step.effect || "—")}</div>
      </div>
    </div>
    ${checks ? `<div class="check-list">${checks}</div>` : ""}
    ${warnings}
    ${noteRecord}
    ${confirmBox}
    ${!isActive && !isDone ? `<div class="step-pending-hint">按路线顺序执行；前一步确认后本步才会成为当前步骤。</div>` : ""}
  `;
}

function kindLabel(k) {
  return {
    add_learner: "① 加入 Learner",
    wait_catchup: "② 等待追平",
    promote: "③ 提升投票",
    remove_old: "④ 移除旧机",
  }[k] || k;
}

function renderTimeline(s) {
  const items = [];
  s.completed_steps.forEach((st, i) => {
    items.push(`
      <div class="step-item done">
        <div class="step-marker">✓</div>
        <div class="step-body">${stepBodyHtml(st, { done: true })}</div>
      </div>`);
  });
  s.steps.forEach((st, i) => {
    items.push(`
      <div class="step-item ${i === 0 ? "active" : ""}">
        <div class="step-marker">${i + 1 + s.completed_steps.length}</div>
        <div class="step-body">${stepBodyHtml(st, { active: i === 0 })}</div>
      </div>`);
  });
  document.getElementById("plan-timeline").innerHTML = items.join("") ||
    '<p class="empty-slot-hint">当前没有待执行步骤。</p>';

  const total = s.counts.completed_steps + s.counts.pending_steps;
  document.getElementById("plan-progress").textContent =
    `已完成 ${s.counts.completed_steps} / ${total} 步` +
    (s.plan_order && s.plan_order.length ? ` · 单元顺序：${s.plan_order.map(esc).join(" → ")}` : "");

  const warnBox = document.getElementById("warnings-panel");
  const warns = [];
  s.steps.forEach((st) => (st.warnings || []).forEach((w) => warns.push(`【${st.title}】${w}`)));
  if (warns.length) {
    warnBox.hidden = false;
    warnBox.innerHTML = `<strong>重叠期安全提示（规划已考虑，执行时请勿在重叠期停留）：</strong><ul>${warns.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`;
  } else {
    warnBox.hidden = true;
    warnBox.innerHTML = "";
  }
}

function renderRecords(s) {
  document.getElementById("completed-count").textContent = s.completed_steps.length;
  document.getElementById("completed-list").innerHTML = s.completed_steps.map((st) => `
    <div class="done-record">
      <div class="record-head">
        <span class="status-pill done">已确认</span>
        <span class="record-title">${esc(st.title)}</span>
        <span class="record-time">${fmtTime(st.confirmed_at)}</span>
      </div>
      ${st.note ? `<div class="record-note">备注：${esc(st.note)}</div>` : ""}
    </div>`).join("") || '<p class="empty-slot-hint">尚无已确认步骤。</p>';

  document.getElementById("archive-count").textContent = s.archive_steps.length;
  document.getElementById("archive-list").innerHTML = s.archive_steps
    .slice()
    .reverse()
    .map((st) => `
      <div class="archive-record ${st.archived_status || st.status || "superseded"}">
        <div class="record-head">
          <span class="status-pill ${st.archived_status || st.status || "superseded"}">${st.archived_status === "failed" || st.status === "failed" ? "失败失效" : "已被重排取代"}</span>
          <span class="record-title">${esc(st.title)}</span>
          <span class="record-time">${fmtTime(st.archived_at || st.failed_at)}</span>
        </div>
        ${st.archived_reason ? `<div class="record-note">原因：${esc(st.archived_reason)}</div>` : ""}
        ${st.note ? `<div class="record-note">上报说明：${esc(st.note)}</div>` : ""}
      </div>`).join("") || '<p class="empty-slot-hint">暂无失效步骤。</p>';

  document.getElementById("log-count").textContent = s.log.length;
  document.getElementById("log-list").innerHTML = s.log.map((e) => `
    <div class="log-entry ${esc(e.type)}">
      <span class="log-time">${fmtTime(e.ts)}</span><span class="log-type">${esc(e.type)}</span>
      ${e.title ? ` · ${esc(e.title)}` : ""}
      ${e.reason ? ` · 原因：${esc(e.reason)}` : ""}
      ${e.machine_name ? ` · ${esc(e.machine_name)}（${e.online ? "在线" : "离线"}）` : ""}
      ${e.blockers ? ` · 阻断：${e.blockers.map(esc).join("；")}` : ""}
      ${e.note ? ` · ${esc(e.note)}` : ""}
    </div>`).join("");
}

function renderSession(s) {
  currentSession = s;
  window.currentSession = s; // 供调试与自动化冒烟读取当前会话
  document.getElementById("workbench").hidden = false;
  renderMetrics(s);
  renderBlockers(s);
  renderOccupancy(s);
  renderDrift(s);
  renderTimeline(s);
  renderRecords(s);
}

/* ---------------- 动作 ---------------- */

async function generatePlan() {
  const cfg = collectConfig();
  const errors = clientValidate(cfg);
  if (errors.length) {
    showFormError(errors);
    return;
  }
  document.getElementById("form-error").hidden = true;
  const btn = document.getElementById("btn-generate");
  btn.disabled = true;
  btn.textContent = "正在规划…";
  try {
    const data = await api("/api/sessions", { method: "POST", body: JSON.stringify(cfg) });
    resetOpGuard(data.session.id); // 新会话：回执序号防护从零开始
    const receiptBox = document.getElementById("op-receipt");
    if (receiptBox) receiptBox.hidden = true;
    renderSession(data.session);
    document.getElementById("workbench").scrollIntoView({ behavior: "smooth", block: "start" });
    if (data.session.status === "blocked") {
      toast("已生成方案但存在阻断，请查看红色原因面板", "error");
    } else {
      toast(`方案已生成：${data.session.counts.pending_steps} 个步骤`, "success");
    }
  } catch (e) {
    showFormError(e.message);
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "生成换机方案";
  }
}

async function confirmStep(stepId, outcome) {
  const noteEl = document.getElementById("confirm-note");
  const detail = noteEl ? noteEl.value : "";
  try {
    await apiOp(`/api/sessions/${currentSession.id}/confirm`, {
      method: "POST",
      body: JSON.stringify({ step_id: stepId, outcome, detail }),
    });
  } catch (e) {
    toast(`确认请求异常：${e.message}，正在重新同步…`, "error");
    resyncSession();
  }
}

async function reportEvent(machineId, type) {
  try {
    await apiOp(`/api/sessions/${currentSession.id}/events`, {
      method: "POST",
      body: JSON.stringify({ machine_id: machineId, type }),
    });
  } catch (e) {
    toast(`事件上报异常：${e.message}，正在重新同步…`, "error");
    resyncSession();
  }
}

async function replan() {
  try {
    await apiOp(`/api/sessions/${currentSession.id}/replan`, { method: "POST" });
  } catch (e) {
    toast(`重排请求异常：${e.message}，正在重新同步…`, "error");
    resyncSession();
  }
}

/* ---------------- 事件绑定 ---------------- */

document.addEventListener("DOMContentLoaded", () => {
  // 健康检查
  api("/api/health").then((h) => {
    const dot = document.getElementById("health-dot");
    dot.className = "health-dot ok";
    document.getElementById("health-text").textContent =
      `服务正常 · ${h.service} · 会话 ${h.sessions}`;
  }).catch(() => {
    document.getElementById("health-dot").className = "health-dot bad";
    document.getElementById("health-text").textContent = "服务不可达";
  });

  document.getElementById("btn-add-rack").addEventListener("click", () => {
    addRack({ name: "", capacity: 2 });
    const rows = rackRows();
    rows[rows.length - 1].querySelector(".r-name").focus();
  });
  document.getElementById("btn-add-machine").addEventListener("click", () => {
    if (machineRows().length >= MAX_MACHINES) {
      toast(`新旧机器合计最多 ${MAX_MACHINES} 台`, "error");
      return;
    }
    addMachine({ kind: "old", online: true });
    const rows = machineRows();
    rows[rows.length - 1].querySelector(".m-name").focus();
  });
  document.getElementById("btn-clear").addEventListener("click", clearForm);
  document.getElementById("btn-generate").addEventListener("click", generatePlan);
  document.getElementById("btn-replan").addEventListener("click", replan);
  document.getElementById("btn-back-form").addEventListener("click", () => {
    document.getElementById("config-card").scrollIntoView({ behavior: "smooth", block: "start" });
  });

  // 表单行删除（事件委托）
  document.getElementById("rack-rows").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-act='del-rack']");
    if (!btn) return;
    if (rackRows().length <= 1) { toast("至少保留一个机架", "error"); return; }
    btn.closest("tr").remove();
    refreshRackSelects();
  });
  document.getElementById("machine-rows").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-act='del-machine']");
    if (!btn) return;
    btn.closest("tr").remove();
    refreshRackSelects();
    refreshTargetSelects();
  });

  // 工作台事件委托：确认 / 复制 / 漂移
  document.getElementById("plan-timeline").addEventListener("click", (e) => {
    const copyBtn = e.target.closest("[data-act='copy-cmd']");
    if (copyBtn) {
      const cmd = copyBtn.parentElement.querySelector(".cmd-text").textContent;
      const done = () => toast("命令已复制到剪贴板", "success");
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(cmd).then(done).catch(() => fallbackCopy(cmd, done));
      } else {
        fallbackCopy(cmd, done);
      }
      return;
    }
    const btn = e.target.closest("[data-act='confirm']");
    if (btn) {
      confirmStep(btn.dataset.stepId, btn.dataset.outcome);
    }
  });

  document.getElementById("drift-list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-act='event']");
    if (!btn) return;
    reportEvent(btn.dataset.mid, btn.dataset.type);
  });

  // 初始表单 + 示例
  clearForm();
  loadExampleBar();
});

function fallbackCopy(text, done) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand("copy"); done(); } catch (_) { toast("复制失败，请手动选择命令", "error"); }
  document.body.removeChild(ta);
}
