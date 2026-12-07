# etcd 成员换机助手（Flask · 离线 · Docker Compose）

面向 Kubernetes 控制面维护场景的**离线换机 Runbook 工作台**：值班员录入新旧机器
（合计最多 8 台）的机架、在线状态、换机目标与各机架机位上限，系统自动搜索一条
全程满足「机位上限 + 法定人数 + 单机架故障容错」的逐台替换步骤；网页上逐步确认
实际结果；追平失败或成员掉线时保留真实成员关系与机位占位、自动重排；无解时给出
结构化阻断原因。

> 本工具不连接 etcd、不执行任何变更：生成的 `etcdctl` 命令是给值班员执行的
> Runbook，执行后由人在页面确认实际结果。应用本身无外部服务依赖，可完全离线运行。

---

## 1. 需求与实现对照

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| 录入新旧机器合计 ≤ 8 台的机架/在线/换机目标/机位上限 | `app/planner.py::normalize_config`、`templates/index.html` 表单 | 机架带 `capacity`（机位上限）；机器含类型 old/new、所属机架、`online`、新机 `target_id`、可选 Peer 地址；前端实时计数 `n/8` |
| 给出能完成换机的步骤 | `planner.plan_remaining` + `app/server.py` 会话 | 每个替换单元固定四阶段：`add_learner → wait_catchup → promote → remove_old`；枚举全部单元排列（≤4 个单元，24 种），按安全裕度选最优 |
| 全程不超过机位上限 | `planner._capacity_check` / `analyze` | 旧机录入即占位；新机**加入确认后**才占位；旧机移除确认后释放；每次 join 前校验 `占用+1 ≤ capacity`，页面机架条实时显示 `used/cap` |
| 新机加入后占机位，追平并提升为投票成员后才计票 | 运行期角色 `none→learner→voting` | `learner` 不计入 V；只有 `promote` 成功后进入投票集合；`wait_catchup` 是独立的人工核对门禁 |
| 变更前在线投票须超过全体投票成员一半 | `planner.majority_need = V//2+1`、`_quorum_check` | 每个成员变更门禁（join/promote/remove 前）都校验 `2×online > V`，页面卡片与每步校验明细展示 |
| 变更后即使再失去任一机架也须过半 | `planner._rack_fault_check`、`analyze` 机架行 | 每完成一台替换后对每个机架计算 `剩余在线票 = 在线总数 − 该机架在线票`，要求 `剩余 ≥ ⌊V/2⌋+1`；页面表格逐机架展示 |
| 网页逐步确认实际结果 | `app/static/app.js` + `/confirm` | 路线图只有第 1 步可确认（`active`），支持「确认成功」与「上报失败 + 备注」；成功才推进并应用状态 |
| 确认/事件/重排不必等冗长回执 | `server.py::_receipt_response` + `app.js::apiOp` | 三个变更接口返回**流式回执**：头部（处理结果/拒绝原因/处理后的当前步骤/计数）第一块先到，完整会话明细随后逐块发送；网页用同一个请求先显示结果，明细收齐后再整体刷新 |
| 迟到的回执明细不得切回旧路线 | 会话级 `op_seq` + 前端 `shouldApplyReceipt` | 每次操作处理时 `op_seq` 递增并随回执返回；页面只应用序号更新的回执，旧回执的头部/明细一律丢弃 |
| 回执未发完时同会话可处理新操作 | 快照在锁内、流式发送在锁外 | `_snapshot_view` 在 `STORE_LOCK` 内捕获「操作处理完毕时」的视图（归档只记引用+长度），生成器在锁外逐块序列化，不持锁、不阻塞后续操作 |
| 回执内存不随归档条数增长 | `_stream_list_json` 逐条序列化 | 归档/已完成按快照长度逐条 `json.dumps` 后即释放，无整体缓冲；tracemalloc 实测 300→2400 条归档峰值不变 |
| 原 API 客户端照常读取完整 JSON | 响应仍是一份合法 JSON | 正文结构 `{"ok","error"?,"receipt",…,"session"}`，`session` 字段与原先一致（新增 `receipt`/`op_seq`）；`events` 顶层 `changed` 保留 |
| 显示机位占用、多数门槛、最坏机架故障剩余票 | 工作台 5 张指标卡 + 机架机位面板 + 机架故障表 | 实时渲染；最危险机架高亮，不达标红色 |
| 追平失败/成员掉线时保留实际关系与占位并重排 | `/confirm outcome=failed`、`/events`、`_rebuild` | 状态以服务端 `session.state` 为准；失败/漂移后旧路线全部归档（`archive_steps`），按当前进度重新搜索；半完成单元的剩余尾链（如 catchup/promote/remove）保留并可被重排到其他单元之后 |
| 失效步骤不可继续确认 | 步骤 id 每版重生成 + 服务端校验 | 确认非当前活动 id 返回 `409 STEP_NOT_ACTIVE / STEP_SUPERSEDED / SESSION_BLOCKED`；前端仅活动步有按钮 |
| 无解时指出阻断原因 | `planner._aggregate_blockers` + 红色阻断面板 | 阻断码 `quorum`（多数不足）、`capacity`（机位冲突，含峰值数字）、`rack_fault`（机架集中，含故障后余量），每条带中文原因与建议 |
| Docker Compose 启动 | `Dockerfile`、`docker-compose.yml` | `python:3.12-slim` + gunicorn 单 worker/多线程（会话在内存），带 healthcheck，宿主 8000 端口 |
| 完工前复查与自测 | `tests/`、`scripts/` | 50 个 pytest 用例、22 项 HTTP 冒烟、17 项流式回执冒烟、18 项 jsdom UI 冒烟，全部通过（见第 7 节） |

---

## 2. 架构与目录

```
/workspace
├── Dockerfile                # 容器镜像（python:3.12-slim + Flask + gunicorn）
├── docker-compose.yml        # docker compose up --build，端口 8000
├── requirements.txt          # Flask、gunicorn（容器/运行所需）
├── requirements-dev.txt       # pytest（自测）
├── pytest.ini                # pythonpath=.，testpaths=tests
├── run.py                    # 本地开发入口 python run.py（:8000）
├── app/
│   ├── __init__.py
│   ├── planner.py             # 纯标准库规划内核：校验/指标/门禁/排列搜索/重排/示例
│   ├── server.py             # Flask 应用、内存会话状态机、JSON API、页面路由
│   ├── templates/index.html  # 单页工作台（中文）
│   └── static/{styles.css,app.js}  # 原生 JS，无 CDN/构建，离线可用
├── tests/
│   ├── test_planner.py       # 规划内核 26 个用例
│   ├── test_api.py           # Flask 测试客户端 16 个用例
│   └── test_streaming.py     # 流式回执 8 个用例（头部优先/快照一致/内存上界/慢回执交错）
└── scripts/
    ├── http_smoke.py         # 对运行中服务的 22 项端到端 HTTP 冒烟（仅标准库）
    ├── stream_smoke.py       # 17 项流式回执冒烟：慢回执 + 交错操作（仅标准库）
    └── selftest.sh           # 一键：pytest + 起服 + HTTP 冒烟 + 流式回执冒烟
```

**分层**：`planner.py` 不依赖 Flask，输入规范化配置 + 实际运行状态，输出有序步骤与
阻断原因，可独立测试；`server.py` 负责会话存储、步骤 id 生命周期、确认/事件状态机与
JSON 序列化；前端只做采集与渲染，所有安全判定在服务端重新执行（前端展示的门禁
结果来自规划响应，确认时服务端还有防御性复检）。

### 流式回执（确认/事件/重排的响应优化）

值班员确认一步后，不必再等一长串失效步骤（归档明细）传完才知道操作有没有入账：

1. **处理与快照（锁内）**：操作生效后立即在 `STORE_LOCK` 内调用
   `_snapshot_view` 捕获「本次操作处理完毕时」的会话视图。`completed`/`archive`
   是只增列表，快照只记录（列表引用, 长度）；机器/机架/当前路线/日志等
   有界部分直接算好。快照的额外内存为 O(1)，不随归档条数增长。
2. **流式发送（锁外）**：`_receipt_response` 返回的响应仍是一份完整 JSON
   `{"ok",…,"receipt":{…},"session":{…}}`，但分块发送——第一块是头部
   （处理结果或拒绝原因、处理后的当前步骤、状态与计数、`op_seq`），随后
   `session` 的归档明细逐条序列化逐块发出。生成器不持锁，因此**回执未发完时
   同一会话仍可处理新操作**；每份回执的内容都以本次操作处理完毕时为准，
   之后追加的归档不会混进来。
3. **网页同一请求两段消费**（`app.js::apiOp`）：读到 `,"session":` 边界即解析
   头部——回执横幅立刻显示「✓ 已入账 / ✗ 已拒绝（原因）+ 处理后的当前步骤」，
   明细收齐后再整体刷新工作台。每份回执携带会话内单调递增的 `op_seq`，
   页面只应用更新的回执：**迟到的旧回执明细不会把页面切回旧路线**。
4. **兼容**：原 API 客户端照常读取完整 JSON（字段一致，新增 `receipt`/`op_seq`，
   `events` 顶层 `changed` 保留）；无流式读取能力的前端环境自动退化为一次性读取。

### 核心状态模型

每台机器的运行期状态 `runtime`：

- 旧机初始：`joined=true, role=voting, caught_up=true`，始终占位直到 `remove_old`；
- 新机初始：`joined=false, role=none`，不占位；
- `add_learner` 成功 → `joined=true, role=learner`（**开始占机位，不计票**）；
- `wait_catchup` 成功 → `caught_up=true`（人工核对实际追平）；
- `promote` 成功 → `role=voting`（**开始计票**，与旧机形成重叠期，V 临时 +1）；
- `remove_old` 成功 → 旧机 `role=removed`（释放机位，V 回落）。

会话内另存 `completed_steps`（已确认事实）、`steps`（当前路线图，第 0 个为活动步）、
`archive_steps`（失败/被取代的失效步骤，只增）、`log`（审计）、`attempts`（每阶段重试
次数）、`op_seq`（会话内单调递增的操作序号，每次确认/事件/重排 +1，随回执返回）。

### 搜索算法

1. 替换单元 = 每台新机与其 `target_id` 旧机，按配置顺序编号；单元数 ≤ 4。
2. 对单元的**全排列**（最多 24）逐一模拟：每个单元按当前进度生成剩余阶段尾链，
   逐步执行门禁（变更前多数 → join 机位 → 应用 → remove 后机架容错）。
3. 可行排列按最小安全裕度打分（多数余量、机位空闲、机架故障余量的最小值），
   同分取配置顺序（确定性、可预测）。
4. 全部不可行时汇总所有排列的首个失败，提炼最可操作的阻断原因
   （当前多数状态优先，其次机位超员最严重项、机架余量最小项）。
5. 失败确认或掉线事件后不做增量修补，而是把未完成路线归档、以**真实状态**重新跑
   同一搜索——因此天然实现「保留实际成员关系和占位、重排余下步骤」。

---

## 3. 快速开始

### 方式 A：Docker Compose（推荐，题目要求）

```bash
cd /workspace
docker compose up --build -d
# 查看日志
docker compose logs -f
# 打开工作台
open http://localhost:8000
# 停止
docker compose down
```

镜像内健康检查每 10s 访问 `/api/health`；Compose 中也声明了同等 healthcheck。
容器使用 gunicorn `1 worker + 8 threads`：会话保存在进程内存，多 worker 会割裂
会话，因此刻意单 worker（单值班员工作台足够；重启容器会话清空，配置可随时重新录入）。

### 方式 B：本地直接运行（已在本机验证）

```bash
python3 -m pip install -r requirements.txt        # 或 pip install --user
python3 run.py                                     # 默认 0.0.0.0:8000，PORT 可覆盖
```

### 自测

```bash
bash scripts/selftest.sh              # pytest 50 用例 + 临时起服 + 22 项 HTTP 冒烟 + 17 项流式回执冒烟
# 或分步：
python3 -m pytest tests/ -q
python3 run.py &
python3 scripts/http_smoke.py http://127.0.0.1:8000
python3 scripts/stream_smoke.py http://127.0.0.1:8000   # 慢回执 + 交错操作
```

> 本开发环境没有 Docker 守护进程，因此**未在本机实际构建镜像**；Compose YAML 与
> Dockerfile 指令已校验，且容器使用的 gunicorn 入口 `app.server:app` 已用
> gunicorn 27 本机起服并通过全部 HTTP 冒烟（见第 7 节）。

---

## 4. HTTP API

所有请求/响应均为 JSON，中文不转义（`app.json.ensure_ascii=False`）。

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 `{ok,service,status,sessions}` |
| GET | `/api/examples` | 内置场景清单 |
| GET | `/api/examples/{key}` | 取场景配置（`standard`/`capacity_blocked`/`quorum_blocked`/`rack_concentration`） |
| POST | `/api/plan/preview` | 无会话预览：body 为配置，返回 `feasible/steps/blockers/metrics` |
| POST | `/api/sessions` | 创建交互会话（201）；配置非法 400 `INVALID_CONFIG`；**结构无解也返回 201**，会话 `status=blocked` + `blockers` |
| GET | `/api/sessions/{id}` | 取完整会话视图（机器/机架/指标/步骤/归档/日志/阻断） |
| POST | `/api/sessions/{id}/confirm` | 逐步确认：`{step_id, outcome:"success\|failed", detail?}`；成功推进，失败重排；非法顺序/失效 id/阻断态返回 409。**流式回执**：头部（结果/原因/当前步骤）先到，完整 `session` 随后 |
| POST | `/api/sessions/{id}/events` | 状态漂移：`{type:"member_offline\|member_online", machine_id, detail?}`，更新在线状态并自动重排；流式回执，顶层 `changed` 保留 |
| POST | `/api/sessions/{id}/replan` | 手动按当前实际状态重排；流式回执 |
| GET | `/` | 单页工作台；`/static/app.js`、`/static/styles.css` |

**流式回执**：上述三个变更接口的响应仍是一份完整 JSON
`{"ok","error"?,"receipt":{…},"session":{…}}`，但分块发送——头部第一块即含
`ok`/`error`（拒绝原因）与 `receipt`（`op_seq`、`accepted`、`status`、`counts`、
`current_step`、`summary`），`session` 完整视图随后逐块到达。网页据此先显示处理
结果；原客户端读取完整正文即可，字段与之前一致。`receipt.op_seq` 为会话内单调
递增的操作序号，可用于丢弃迟到的旧回执。

会话视图关键字段：`status`（`running|blocked|completed`）、`op_seq`、
`metrics`（`voters_total/voters_online/majority_need/quorum_ok/worst_rack`）、
`occupancy[]`（每机架 `used/capacity/free/ok/members`）、`rack_fault[]`
（每机架 `votes_total/votes_online/remaining_after_loss/need/safe`）、
`steps[]`（当前路线，首项 `status=active`）、`completed_steps[]`、
`archive_steps[]`、`log[]`、`blockers[]`、`machines[]`（含 `runtime/occupies/counts_as_vote/role_label`）。

配置主契约：

```json
{
  "racks": [{"id": "ra", "name": "机架 A", "capacity": 2}],
  "machines": [
    {"id": "old-a1", "name": "etcd-A1（旧）", "kind": "old", "rack_id": "ra", "online": true, "address": "10.10.1.11"},
    {"id": "new-a2", "name": "etcd-A2（新）", "kind": "new", "rack_id": "ra", "online": true, "target_id": "old-a1", "address": "10.10.1.21"}
  ]
}
```

归一化还兼容：`{"config": {...}}` 包装、字符串机架、机器用 `rack/rack_name` 按 id
或名称引用、顶层 `capacity/slot_limit` 默认上限、`target` 别名、
`old_member/new_machine/中文类型`、`peer_url` 自动去协议端口；未显式提供 racks 时
按机器引用自动补建机架。

---

## 5. 页面操作流程

1. 打开页面即自动载入「标准三机架替换」示例（3 旧 3 新、每机架上限 2、全部在线），
   也可点示例按钮切换到三个无解/恢复场景，或在表格中自行增删（机器数 `n/8` 硬限制）。
2. 点「生成换机方案」：
   - 可行 → 工作台出现 5 张指标卡、机位占用条、机架故障表、成员状态面板和 12 步时间线；
   - 无解 → 红色阻断面板列出每条原因与建议，不生成可确认步骤。
3. 对**当前高亮步骤**：在备注框记录实际观察（applied index、健康检查、输出摘要），
   点「✓ 确认实际结果成功」推进；若追平失败/命令失败，点「✗ 上报失败 / 结果不符」，
   该步骤与后续步骤立即进入归档（灰色/红色，不可再点），新路线出现带「第 N 次尝试」
   的重试或重排步骤。**每次操作后路线图上方的回执横幅会立即显示处理结果与处理后的
   当前步骤**（拒绝则先显示原因），无需等待完整回执传完；横幅标注「完整回执接收中…
   → 已收齐」，迟到的旧回执明细不会把页面切回旧路线。
4. 任意时刻可在「成员实际在线状态」面板对成员「上报掉线 / 恢复在线」，系统保留
   现状并重排（例如某旧投票掉线后，会优先安排替换其所在机架的单元，先把离线旧票
   换成在线新票）。
5. 每步卡片展示真实 etcdctl 命令（可复制）、执行前条件、预期效果，以及服务端规划时
   计算的门禁明细（多数门槛 ✓、机位 `x/cap` ✓、机架故障余量、重叠期琥珀色提示）。
6. 全部完成后出现绿色完成横幅；已完成步骤、失效归档、审计日志三个折叠区可复查。

---

## 6. 内置示例场景

| key | 配置 | 规划结果 | 教学/自测点 |
| --- | --- | --- | --- |
| `standard` | 3 机架×上限 2；3 旧 3 新，同机架 1:1，全在线 | 可行，12 步，顺序 A→B→C；终态每机架 1 票，失任一机架剩 2 ≥ 门槛 2 | 完整 happy path、重叠期提示 |
| `capacity_blocked` | 机架 A 上限 1，A1 旧与 A2 新同机架 | 阻断 `capacity`：加入后 2 > 1，任何顺序都无法避开重叠 | 机位峰值阻断原因 |
| `quorum_blocked` | B1/C1 录入离线，在线投票 1/3 | 阻断 `quorum`；页面上报两台恢复后可规划并完成 | 事件恢复→重排 |
| `rack_concentration` | 4 旧投票中 2 票在机架 A，两台新机仍放 A | 阻断 `rack_fault`：A 整体故障后剩 2 < 门槛 3 | 机架拓扑集中 |

---

## 7. 实测结果（本次完工前实际执行）

环境：Linux x86_64，Python 3.11.2（隔离目录安装 Flask 3.1.3 / pytest 9.2.0 /
gunicorn 27.0.1 / PyYAML），Node.js v22.23.4 + jsdom 24 做 UI 冒烟；本机**无
docker 二进制与 daemon**。

1. **单元 + 接口测试**：`python3 -m pytest tests/ -q` →
   **`50 passed`**（规划内核 26 + API 16 + 流式回执 8：头部第一块到达且含
   结果/当前步骤、完整 JSON 与 GET 视图逐字段一致、快照与后续归档追加隔离、
   tracemalloc 实测 300→2400 条归档时回执峰值内存不增长、拒绝头部先给原因、
   `op_seq` 单调、真实 socket 慢回执下同会话交错操作成功且各回执保持各自快照）。
2. **真实 HTTP 端到端冒烟**：`python3 scripts/http_smoke.py` 对 `python run.py`
   与 gunicorn `app.server:app` 两种启动方式各跑一遍 → **22 项检查全部 PASS**
   （原 API 客户端读取完整 JSON 的行为不变）。
3. **流式回执冒烟**：`python3 scripts/stream_smoke.py` 对两种启动方式各跑一遍 →
   **17 项检查全部 PASS**（100 次重排造 1200 条归档；慢回执只读头部即拿到
   「完成 1 / 归档 1200 + 处理后当前步骤」；回执 1 未发完时同会话重排成功
   （归档 1211）；收齐回执 1 仍为其处理完毕时的 1200 条归档与原路线；
   拒绝 409 的原因随头部先到；事件回执保留顶层 `changed`）。
4. **UI 脚本化冒烟（jsdom 加载真实服务首页与 app.js 并点击）** →
   **18 项断言全部 PASS，页面无未捕获 JS 错误**：正常 12 步逐步确认（每步横幅
   先「已入账」后「已收齐」）到完成横幅；闸门卡住的慢回执头部先显、明细未发完时
   掉线事件照常处理；放行迟到的旧回执明细后页面仍停留在最新路线（`op_seq` 防护）；
   失效步骤确认被拒绝时横幅先给 `STEP_SUPERSEDED` 原因。
5. **首字节实测（curl，本机回环）**：2400 条归档的会话上确认一步，回执正文
   约 4.3 MB——**头部（1.6 KB，含处理结果与当前步骤）2 ms 到达**，完整正文
   203 ms 才传完；真实网络下差距会进一步放大。
6. **容器交付物校验**：`docker-compose.yml` YAML 解析通过且服务/端口/构建上下文/
   healthcheck 正确；`Dockerfile` 关键指令齐全；容器 CMD 的 gunicorn 入口本机
   实测可起服且三套冒烟全部通过。

**本次改动复查中发现并修复的问题**（均由自测拦截）：

- 交错测试初次构造时沿用会话创建时的步骤 id，100 次重排后 id 已失效导致
  误报 409——改为重排后重新读取当前活动步骤 id；
- jsdom 中 `DOMContentLoaded` 在注入 app.js 前已触发、且 `window.eval` 独立
  作用域读不到脚本内 `let` 绑定——UI 冒烟手动补发事件，并在 `renderSession`
  中把当前会话挂到 `window.currentSession` 便于调试与自动化读取；
- 确认失败分支遗留一处多余空行——已清理。

---

## 8. 余项与限制

1. **未实际 `docker compose build/up`**：当前执行环境没有安装 Docker/守护进程
   （也无 root）。镜像与 Compose 配置已做静态校验，且相同 gunicorn 入口已在本机
   验证（含流式回执）；在有 Docker 的环境执行 `docker compose up --build` 即可，
   预期无需改动。
2. **会话为进程内存态**：刻意采用 gunicorn 单 worker + 线程；容器重启或多副本
   部署会丢失会话。流式回执的快照机制依赖「归档/已完成列表只增、条目不再修改」
   这一内存模型约定；若将来把 `STORE` 换成 Redis/SQLite，需要把快照改为
   「按 rev/op_seq 取版本」或落库时复制。
3. **回执分块依赖 WSGI 服务器逐块写出**：gunicorn（gthread）与 werkzeug 均已
   实测逐块发送；若未来在前面加反向代理，需关闭响应缓冲（响应已带
   `X-Accel-Buffering: no` 与 `Cache-Control: no-store` 提示）。
4. **不真实执行 etcd 命令**：这是离线助手的定位（环境也不接触客户集群）；命令
   文本依据标准 `etcdctl member add --learner / promote / remove / member status`
   生成，Peer 地址取录入的可选地址或机器 id 占位，值班员需按实际端点替换
   `--endpoints` 与地址。
5. **门禁模型的保守选择**：机架容错在**每台替换完成后**（旧机已移除）即要求满足；
   `promote` 后、`remove` 前的新旧重叠期只给琥珀色提示而不阻断（经典 3 机架
   1:1 替换在重叠期 V=4、目标机架 2 票时瞬时不满足单机架容错，紧接着移除即恢复，
   强行阻断会使标准换法无解）。如需更严格的「重叠期也必须机架容错」策略，可在
   `plan_remaining` 的 promote 模拟后增加硬检查。
6. **未做鉴权/审计落盘**：工具面向内网值班终端；如要跨网络暴露，建议在反向代理
   加认证与 HTTPS，并为 `/api/sessions` 增加访问控制。
7. 前端未做浏览器真机视觉回归（使用 jsdom 验证逻辑与渲染，含慢回执与交错操作
   场景）；建议在目标浏览器（Chrome/Edge）上按第 5 节流程人工走一遍并截图留档。
