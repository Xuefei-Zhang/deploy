# LoopX Architecture Map（参考标本解剖图）

> 生成：2026-08-25 · 用途：learn-by-building 参考代码地图
> 参考仓库：`~/3rd/loopx`（本机源码，327K 行，只读解剖，勿改）
> 本文件只覆盖「用 LoopX 驱动 CI 重构」所需的核心模块，benchmark/canary/lark 等周边模块忽略。

## 一句话心智模型

**LoopX = 一个文件级的"控制平面"（control plane）**：goal 状态、todo、配额、证据
全部落在项目内的 Markdown/JSON 文件里（`.loopx/registry.json` +
`.codex/goals/<goal-id>/ACTIVE_GOAL_STATE.md` + runs/ 目录），CLI 命令是对这些文件的
**受控读写事务**。Agent 每轮 tick 前查 quota，干活时 claim todo，干完写 evidence +
state writeback。没有数据库，没有常驻服务 —— 状态就是文件，文件就是真相。

## 核心组件清单

| 模块 | 路径（~/3rd/loopx/） | 行数 | 角色 | 难度 |
|------|------|------|------|------|
| **事件溯源状态** | `loopx/event_sourced_state.py` | 981 | 状态变更 = append-only 事件流，`event_fingerprint`/`event_stream_checksum` 防篡改 | ★★★ |
| **Goal 状态文件** | `.codex/goals/<id>/ACTIVE_GOAL_STATE.md`（本仓库已有实例） | — | 单一事实源：objective、authority sources、operating contract、agent todo、next action | ★ |
| **注册表** | `loopx/global_registry.py` + `.loopx/registry.json` | — | goal 注册：adapter、spawn_policy、coordination（write_scope/审批边界）、execution_profile | ★★ |
| **Todo 生命周期** | `loopx/todos.py` | 2136 | add → claim → complete → supersede → archive；todo 以 HTML 注释锚定在 Markdown 里 | ★★★ |
| **Task Lease** | `loopx/control_plane/work_items/task_lease.py` | — | 硬租约：一个 todo 同一时刻只能被一个 agent 持有，防并发踩踏 | ★★ |
| **Quota 门** | `loopx/quota.py` | 1176 | `quota should-run` 决策：该 tick 值不值得跑（focus-wait、outcome floor、spend ledger） | ★★★ |
| **状态刷新** | `loopx/state_refresh.py` | 1498 | 从 runs/ 证据重建 status 视图；`parse_frontmatter`/`extract_section_lines` 解析 Markdown 状态 | ★★ |
| **运行历史** | `loopx/history.py` | 1507 | 每次 tick 写 run 工件（`unique_run_paths` 预留唯一路径），`trajectory-hygiene` 度量 controller 密度 | ★★ |
| **权限边界** | `loopx/authority.py` (805) + `loopx/boundary_authority.py` (199) | 1004 | public/private 边界：什么证据能进公开 commit，什么必须留在本地 | ★★ |
| **执行剖面** | `loopx/execution_profile.py` | 202 | cadence（bounded_progress_segment）、outcome_floor（防"刷表面进度"）、degradation_policy | ★★ |
| **Host 接入** | `loopx/cli_commands/`、`loopx/bootstrap_command_pack.py` (2234) | — | 不同宿主（codex-app/claude-code/shell…）的激活契约；host-surface gate 在这里 | ★★ |
| **Status 渲染** | `loopx/presentation/renderers/status_markdown.py` (1570) | — | `loopx status` 的 attention queue 输出 | ★ |

## 关键文件锚点（按学习顺序）

### 第 1 周：状态模型（"LoopX 靠什么记住事情"）

1. `deploy/.codex/goals/deploy-goal/ACTIVE_GOAL_STATE.md` ← **从本仓库的实例开始**，
   你已经有了！看 frontmatter、Operating Contract、Agent Todo 的 HTML 注释锚点
2. `deploy/.loopx/registry.json` ← goal 注册结构：coordination.write_scope 为什么是空的
3. `loopx/event_sourced_state.py`
   - `event_fingerprint()` (L415) — 事件如何被指纹化
   - `event_stream_checksum()` (L420) — 事件流如何防篡改
   - `backfill_todo_events_from_markdown()` (L229) — 旧 Markdown 状态如何回填成事件
4. `loopx/state_refresh.py`
   - `parse_frontmatter()` (L104)、`extract_section_lines()` (L120) — 状态文件就是带 frontmatter 的 Markdown

### 第 2 周：Todo + Lease + Quota（"LoopX 怎么分配和节制工作"）

5. `loopx/todos.py`
   - `add_goal_todo()` (L852)、`update_goal_todo()` (L1136)、`complete_goal_todo()` (L1503)
   - `supersede_goal_todo()` (L1868) — todo 为什么可以"被取代"而不是删除
   - `add_todo_to_lines()` (L600) — todo 如何以注释锚点嵌进 Markdown（这是 LoopX 最巧的设计之一）
6. `loopx/control_plane/work_items/task_lease.py` — lease acquire/renew/release 语义
7. `loopx/quota.py`
   - `quota_status()` (L374) — should-run 决策主逻辑
   - `_focus_wait_quota()` (L197) — "在等外部信号时别烧配额"
   - `quota_with_handoff_outcome_floor()` (L206) — outcome floor 如何防刷表面进度
8. `loopx/execution_profile.py` (202 行，全读) — 本仓库 deploy-goal 的 execution_profile 字段逐个对照

### 第 3 周：运行循环 + 边界（"一个 tick 的完整生命周期"）

9. `loopx/history.py`
   - `unique_run_paths()` (L74)、`write_reserved_run_artifacts()` (L84) — 每次 tick 留下什么工件
10. `loopx/authority.py` — public/private 边界判定（本仓库 53 个 credential warning 就来自这里）
11. `loopx/bootstrap_command_pack.py` — 新宿主如何接入；host-surface gate 的来龙去脉
12. `docs/quota-allocation.md`、`docs/operations/long-task-cadence-policy.md`、
    `docs/operations/attention-queue.md`（~/3rd/loopx/docs/）— 设计文档对照代码

## 数据流（一个 tick 的完整路径）

```
agent tick 开始
  │
  ├─ 1. loopx quota should-run --goal-id X --agent-id Y
  │      quota.py: 读 registry + runs/ 历史 → 该不该跑？(no → 本轮结束)
  │
  ├─ 2. loopx status / heartbeat-prompt --thin
  │      state_refresh.py: 从 ACTIVE_GOAL_STATE.md + runs/ 重建视图
  │      → attention queue: 下一个 P1 动作是什么
  │
  ├─ 3. loopx todo claim <todo_id>          ← task_lease: 拿到硬租约
  │
  ├─ 4. 干活（读代码、改文件、跑验证）
  │
  ├─ 5. loopx todo complete <todo_id> --evidence ...
  │      todos.py: 更新 Markdown 锚点 + append 事件到事件流
  │
  └─ 6. state writeback
         更新 ACTIVE_GOAL_STATE.md 的 Next Action + Progress Ledger
         history.py: 写 run 工件（本次 tick 的证据）
         event_sourced_state: 事件流 checksum 更新
```

## 与本仓库的已有连接

- **已有 goal**: `deploy-goal`（read-only 适配器，objective="vLLM 部署运维自动化"）
  - 当前 P1: 处理 `loopx check` 的 53 个 credential warning
  - **CI 重构应该开新 goal**（如 `ci-refactor`），不要复用 deploy-goal —— 一个 goal 一个 objective
- **已有 loop 体系**: `.loop/`（STATE.md、loop-harness.py）是另一套本地 loop 工程，
  与 LoopX 并存。学习时注意区分：`.loop/` = 本仓库自建的 harness；`.loopx/` +
  `.codex/goals/` = LoopX 控制平面
