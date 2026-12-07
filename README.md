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
| 显示机位占用、多数门槛、最坏机架故障剩余票 | 工作台 5 张指标卡 + 机架机位面板 + 机架故障表 | 实时渲染；最危险机架高亮，不达标红色 |
| 追平失败/成员掉线时保留实际关系与占位并重排 | `/confirm outcome=failed`、`/events`、`_rebuild` | 状态以服务端 `session.state` 为准；失败/漂移后旧路线全部归档（`archive_steps`），按当前进度重新搜索；半完成单元的剩余尾链（如 catchup/promote/remove）保留并可被重排到其他单元之后 |
| 失效步骤不可继续确认 | 步骤 id 每版重生成 + 服务端校验 | 确认非当前活动 id 返回 `409 STEP_NOT_ACTIVE / STEP_SUPERSEDED / SESSION_BLOCKED`；前端仅活动步有按钮 |
| 无解时指出阻断原因 | `planner._aggregate_blockers` + 红色阻断面板 | 阻断码 `quorum`（多数不足）、`capacity`（机位冲突，含峰值数字）、`rack_fault`（机架集中，含故障后余量），每条带中文原因与建议 |
| Docker Compose 启动 | `Dockerfile`、`docker-compose.yml` | `python:3.12-slim` + gunicorn 单 worker/多线程（会话在内存），带 healthcheck，宿主 8000 端口 |
| 完工前复查与自测 | `tests/`、`scripts/` | 42 个 pytest 用例、22 项 HTTP 冒烟、30 项 jsdom UI 冒烟，全部通过（见第 7 节） |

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
│   └── test_api.py           # Flask 测试客户端 16 个用例
└── scripts/
    ├── http_smoke.py         # 对运行中服务的 22 项端到端 HTTP 冒烟（仅标准库）
    └── selftest.sh           # 一键：pytest + 起服 + HTTP 冒烟
```

**分层**：`planner.py` 不依赖 Flask，输入规范化配置 + 实际运行状态，输出有序步骤与
阻断原因，可独立测试；`server.py` 负责会话存储、步骤 id 生命周期、确认/事件状态机与
JSON 序列化；前端只做采集与渲染，所有安全判定在服务端重新执行（前端展示的门禁
结果来自规划响应，确认时服务端还有防御性复检）。

### 核心状态模型

每台机器的运行期状态 `runtime`：

- 旧机初始：`joined=true, role=voting, caught_up=true`，始终占位直到 `remove_old`；
- 新机初始：`joined=false, role=none`，不占位；
- `add_learner` 成功 → `joined=true, role=learner`（**开始占机位，不计票**）；
- `wait_catchup` 成功 → `caught_up=true`（人工核对实际追平）；
- `promote` 成功 → `role=voting`（**开始计票**，与旧机形成重叠期，V 临时 +1）；
- `remove_old` 成功 → 旧机 `role=removed`（释放机位，V 回落）。

会话内另存 `completed_steps`（已确认事实）、`steps`（当前路线图，第 0 个为活动步）、
`archive_steps`（失败/被取代的失效步骤）、`log`（审计）、`attempts`（每阶段重试次数）。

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
bash scripts/selftest.sh              # pytest 42 用例 + 临时起服 + 22 项 HTTP 冒烟
# 或分步：
python3 -m pytest tests/ -q
python3 run.py &
python3 scripts/http_smoke.py http://127.0.0.1:8000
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
| POST | `/api/sessions/{id}/confirm` | 逐步确认：`{step_id, outcome:"success\|failed", detail?}`；成功推进，失败重排；非法顺序/失效 id/阻断态返回 409 并附带最新 `session` |
| POST | `/api/sessions/{id}/events` | 状态漂移：`{type:"member_offline\|member_online", machine_id, detail?}`，更新在线状态并自动重排 |
| POST | `/api/sessions/{id}/replan` | 手动按当前实际状态重排 |
| GET | `/` | 单页工作台；`/static/app.js`、`/static/styles.css` |

会话视图关键字段：`status`（`running|blocked|completed`）、`metrics`
（`voters_total/voters_online/majority_need/quorum_ok/worst_rack`）、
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
   的重试或重排步骤。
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

环境：Linux x86_64，Python 3.11.2（用户级隔离安装 Flask 3.1.3 / pytest 9.2.0 /
gunicorn 27.0.1 / PyYAML），Node.js v22.23.4 + jsdom 24 做 UI 冒烟；本机**无
docker 二进制与 daemon**。

1. **单元 + 接口测试**：`python3 -m pytest tests/ -q` →
   **`42 passed`**（覆盖 8 台上限/配对校验、四阶段链、多数严格过半数学、
   机位阻断、多数阻断、机架集中阻断、掉线触发顺序重排、半完成单元保留尾链、
   追平失败续跑、API 全流程、乱序/失效 id 409、失败重排、事件恢复、静态资源等）。
2. **真实 HTTP 端到端冒烟**：`python3 scripts/http_smoke.py` 对 `python run.py`
   与对 gunicorn `app.server:app` 两种启动方式各跑一遍 →
   **22 项检查全部 PASS**（含标准 12 步逐确认到 completed、追平失败→旧 id 409→
   重试完成、机位阻断 409、多数阻断→两台恢复→完成）。
3. **UI 脚本化冒烟（jsdom 加载真实服务首页与 app.js 并点击）**：
   `/tmp/uitest/ui_smoke.mjs` → **30 项断言全部 PASS，页面无未捕获 JS 错误**，
   覆盖表单自动示例、生成 12 时间线、指标卡数值、逐按钮确认到底、追平失败后
   归档 11 条与重试标题、阻断面板与无确认按钮。
4. **容器交付物校验**：`docker-compose.yml` YAML 解析通过且服务/端口/构建上下文
   正确；`Dockerfile` 关键指令齐全；容器 CMD 的 gunicorn 入口本机实测可起服且
   HTTP 冒烟通过。

**复查中发现并修复的问题**（均由上述自测拦截）：

- 前端 `roleChipClass` 按 `m.runtime.role` 读取机位摘要成员的角色，首屏渲染抛
  `Cannot read properties of undefined (reading 'role')`——jsdom UI 冒烟定位，
  已改为兼容 `m.role / m.runtime.role` 两种形态并复测通过；
- 初版 `build_macro` 按初始静态进度逐阶段条件生成，未开始单元只产出 `add_learner`
  一步——重构为「按当前进度定位起始阶段、生成完整剩余尾链」，失败续跑/重排语义
  由此正确；
- 服务端确认成功时误向 `apply_action` 多传 config 参数（TypeError）、失败归档
  记录缺 `archived_status` 字段、测试中一处 f-string 引号问题——均由 pytest/冒烟修复；
- 规划器机架裕度字段名 `majority_need`/`need` 不一致导致 KeyError——已修复并加断言。

---

## 8. 余项与限制

1. **未实际 `docker compose build/up`**：当前执行环境没有安装 Docker/守护进程
   （也无 root）。镜像与 Compose 配置已做静态校验，且相同 gunicorn 入口已在本机
   验证；在有 Docker 的环境执行 `docker compose up --build` 即可，预期无需改动。
2. **会话为进程内存态**：刻意采用 gunicorn 单 worker + 线程；容器重启或多副本
   部署会丢失会话。如需持久化/多副本，可把 `STORE` 换成 Redis/SQLite 并把规划
   无状态化（`planner.py` 本身已是纯函数，改动面很小）。
3. **不真实执行 etcd 命令**：这是离线助手的定位（环境也不接触客户集群）；命令
   文本依据标准 `etcdctl member add --learner / promote / remove / member status`
   生成，Peer 地址取录入的可选地址或机器 id 占位，值班员需按实际端点替换
   `--endpoints` 与地址。
4. **门禁模型的保守选择**：机架容错在**每台替换完成后**（旧机已移除）即要求满足；
   `promote` 后、`remove` 前的新旧重叠期只给琥珀色提示而不阻断（经典 3 机架
   1:1 替换在重叠期 V=4、目标机架 2 票时瞬时不满足单机架容错，紧接着移除即恢复，
   强行阻断会使标准换法无解）。如需更严格的「重叠期也必须机架容错」策略，可在
   `plan_remaining` 的 promote 模拟后增加硬检查。
5. **未做鉴权/审计落盘**：工具面向内网值班终端；如要跨网络暴露，建议在反向代理
   加认证与 HTTPS，并为 `/api/sessions` 增加访问控制。
6. 前端未做浏览器真机视觉回归（使用 jsdom 验证逻辑与渲染）；建议在目标浏览器
   （Chrome/Edge）上按第 5 节流程人工走一遍并截图留档。
