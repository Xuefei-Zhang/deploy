# LoopX × CI 重构 学习地图

> 生成：2026-08-25 · 模式：参考仓库（~/3rd/loopx）+ mini 项目（本仓库 CI 重构）
> 方法论：learn-by-building —— 解剖活体标本 → 回答面试问题 → 亲手用 LoopX 驱动重构
> 配套文件：`loopx-architecture-map.md`（参考代码地图）

## 总目标（LoopX goal 文本）

> 用 LoopX 控制平面驱动本仓库 CI 流水线重构：先 L1 只读诊断（report-only），
> 再 L2 实施（workflow 拆分、concurrency、路径过滤统一），每个阶段以
> todo + evidence + state writeback 闭环。

**goal 文本（启动时原样使用）**：

```
Refactor CI pipeline for the deploy repo, driven by LoopX:
Phase 1 (L1, read-only): diagnose the 5 existing workflows (proxy-ci, e2e-test,
  daily-triage, chain-test, demo-hello) — duplication, GPU contention, missing
  concurrency control, inconsistent path filters — and produce a refactor plan.
Phase 2 (L2, implementation): apply the refactor one workflow at a time, each
  change validated by a passing CI run before the next todo starts.
Stop condition: all 5 workflows pass their own CI run and the plan is fully
  executed or explicitly deferred with rationale.
```

## 任务拆解（每个任务 = 参考代码 → 面试问题 → 动手实验）

### Task 0：启动 goal（学 host-surface gate + goal 注册）

**参考代码**：
- `loopx/bootstrap_command_pack.py` — host-surface gate 为什么存在（不同宿主的续跑契约不同）
- 本仓库 `.loopx/registry.json` 里 `deploy-goal` 的 `coordination` 和 `execution_profile` 字段

**面试问题**：
1. 为什么 `start-goal` 要强制先选 host surface 才能做任何 mutation？如果不选会怎样？
2. `coordination.requires_parent_approval: [write, publish, production-action]` 意味着什么？
   对 CI 重构这个 goal 应该怎么设 write_scope？
3. 为什么 CI 重构要开新 goal 而不是复用 `deploy-goal`？（提示：objective 单一性、
   outcome floor、attention queue 会混）

**动手**：
```bash
# 用 shell surface 手动驱动（本环境是 Grok CLI，不在 LoopX 的宿主列表里）
loopx start-goal --guided --project . --host-surface shell \
  --goal-text '<上面的 goal 文本>'
# 按返回的 ordered_steps 执行，观察它生成的 registry 条目和 ACTIVE_GOAL_STATE.md
```
**验证**：`loopx status` 显示新 goal，attention queue 有 next action。

### Task 1：L1 只读诊断（学 quota gate + evidence log）

**参考代码**：
- `loopx/quota.py` — `quota_status()` (L374)：should-run 如何决策
- `loopx/execution_profile.py`（202 行全读）— outcome_floor 如何防"只刷表面进度"
- `loopx/authority.py` — 为什么诊断报告里的某些内容算 private（不能进公开 commit）

**面试问题**：
4. `quota should-run` 返回 no-run 时，agent 应该做什么？（提示：不是报错，是合法退出）
5. outcome_floor 的 `surface_streak_threshold: 3` 是什么意思？CI 诊断这种"读一堆文件
   写一份报告"的工作，怎样才算"有产出的 tick"而不是"表面进度"？
6. 诊断报告里哪些内容受 public/private 边界约束？（提示：本机 IP、runner 路径、
   WARP 代理配置）

**动手**：
- 建 todo：`loopx todo add --goal-id <new-goal> ...`（先 `loopx todo --help` 看参数）
- 诊断 5 个 workflow，产出 `docs/notes/ci-refactor-diagnosis.md`，内容至少包含：
  - 每个 workflow 的触发条件、runner、GPU 占用时长
  - 重复点（路径过滤列表重复、proxy 启动逻辑重复）
  - GPU 争用点（daily-triage 02:00 UTC 和 e2e-test 串行跑模型）
  - 缺失的 concurrency 控制
- claim → 干活 → complete with evidence：
```bash
loopx todo claim <todo_id>
# ... 写诊断报告 ...
loopx todo complete <todo_id> --evidence "docs/notes/ci-refactor-diagnosis.md"
```
**验证**：`loopx status` 的 attention queue 更新为下一阶段；诊断报告存在且可 review。

### Task 2：L2 实施 — 逐 workflow 重构（学 task lease + supersede）

**参考代码**：
- `loopx/todos.py` — `supersede_goal_todo()` (L1868)：计划变化时旧 todo 如何被"取代"
  而不是删除（保留审计链）
- `loopx/control_plane/work_items/task_lease.py` — lease 语义：为什么重构不能两个
  workflow 同时改

**面试问题**：
7. todo 的 supersede 和 delete 有什么区别？为什么 LoopX 要保留被取代的 todo？
   （提示：事件溯源 + 审计）
8. 如果重构 e2e-test.yml 时 CI 挂了，todo 应该处于什么状态？lease 怎么处理？
9. "每个 workflow 改完必须过一次 CI 才能开下一个 todo" —— 这条规则在 LoopX 里
   对应什么机制？（提示：evidence 是 complete 的前置，不是事后补）

**动手**（按诊断报告排优先级，每个 workflow 一个 todo）：
- todo: 统一 5 个 workflow 的路径过滤（提取到一处或加注释规范）
- todo: 给 GPU workflow 加 concurrency group（防 daily-triage 和 e2e 抢 GPU）
- todo: 拆 proxy-ci 的云端单测 / 自托管 smoke 两个 job 的依赖关系
- 每个 todo：claim → 改 → **push 触发 CI** → CI 绿 → complete with evidence（CI run URL）
- 计划中途变化时：用 `loopx todo supersede` 而不是硬改

**验证**：`git log` 里每个 commit 对应一个 completed todo；`loopx status` 无 stale lease。

### Task 3：收尾与交接（学 history + state writeback）

**参考代码**：
- `loopx/history.py` — `unique_run_paths()` (L74)：每次 tick 的 run 工件结构
- `loopx/state_refresh.py` — attention queue 如何从 state 文件重建

**面试问题**：
10. `loopx history trajectory-hygiene` 度量"controller 密度"是什么意思？
    什么样的 tick 序列是"坏的轨迹"？
11. goal 完成后，ACTIVE_GOAL_STATE.md 应该变成什么状态？和删除 goal 有什么区别？

**动手**：
- 全部 todo complete 后，更新 ACTIVE_GOAL_STATE.md 的 Next Action 为"goal 完成"
- `loopx history --goal-id <new-goal>` 回看整个轨迹
- 写一份 ≤30 行的 daily note 到本目录

**验证**：`loopx status` 显示 goal 无 open todo、attention queue 干净。

## 每日学习流程（每个 tick 前过一遍）

```
1. 读参考代码（按 architecture-map 的当周锚点，具体文件已列出）
2. 回答当天任务的面试问题（用自己的话，答完给 agent 校对）
3. 跑 loopx quota should-run / status，确认该不该动手、下一个动作是什么
4. claim todo → 干活 → 验证（CI 绿）→ complete with evidence → state writeback
5. 写 daily note（≤30 行）：今天读了什么、答对了什么、答错了什么、下一步
```

## 红线（来自本仓库 AGENTS.md，LoopX goal 必须遵守）

- **端口 9070 独占**：e2e-test 重构不能破坏 GPU 串行假设
- **Frozen 区域**：`nvfp4-prod/`、`vllm-next/`、`vllm-nightly/`、`qwen35-9b-deepseek-prod/`
  的 workflow 引用不动
- **proxy 回归史**：改 proxy-ci 必须保留 `test_streaming_sse.py` 的 CI-required 地位
- **runner 标签**：`deploy` 标签只给 daily-triage 用，改 workflow 的 runs-on 前查标签矩阵
- **测试生命周期**：任何涉及 9070 的测试走 300s 硬超时 + 三阶段恢复流程
