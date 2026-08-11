# LoopX × Deploy — Agent 机制整合方案

> 生成日期: 2026-08-11
> 目的: 将 deploy 项目的自研 Agent 调度机制迁移/整合到 LoopX 的标准控制平面

---

## 一、现状对比

### deploy 项目的 Agent 机制（自研）

| 维度 | 当前实现 |
|------|---------|
| **调度层** | GitHub Actions (cloud) + systemd timer (local) |
| **执行层** | `scripts/loop-harness.py` — 手动管理并发、超时、Agent 选择 |
| **状态管理** | `.loop/STATE.md` (Markdown 文本) + `task_list.md` |
| **任务队列** | GitHub Issues → `loop-agent-run.sh` 分类 → `task_list.md` |
| **Agent 注册** | 硬编码在 `loop-harness.py` 的 `AGENTS` 字典 |
| **预算控制** | `loop-budget.md` (手动文本) + `loop-constraints.md` |
| **升级路径** | L1 (report-only) → L2 (fix with worktree) → escalate |
| **模型就绪门** | `scripts/model-ready-check.sh` 检查 9070/15721 端口 |

**优点**: 简单直接，与 GitHub 生态深度集成，自宿主 runner 成熟。
**痛点**: 状态管理非结构化（Markdown 文本），没有标准的 todo/gate/quota 生命周期，Agent 注册硬编码，没有 provider-neutral 的 heartbeat 协议。

### LoopX 的 Agent 机制（标准控制平面）

| 维度 | LoopX 实现 |
|------|-----------|
| **调度层** | Heartbeat prompt + quota 决策 + 外部 scheduler (systemd / GitHub Actions) |
| **执行层** | `host_loop_activation.py` — agent_type → runtime_profile 映射 |
| **状态管理** | JSON registry: goals + todos + gates + evidence + quota |
| **任务队列** | `loopx todo` — 结构化生命周期 (claim → complete → archive) |
| **Agent 注册** | `agent_registry.py` — 标准化 ID + profile 管理 |
| **预算控制** | `loopx quota should-run` — 结构化配额决策 |
| **支持的 Agent** | codex-app, claude-code, grok, opencode, pi, gemini-cli, cursor-agent 等 |
| **证据链** | 每个 Agent 的 thin ledger + handoff 记录 |

**优点**: 结构化状态、provider-neutral、标准生命周期、证据链完整、多 Agent 协同。
**痛点**: 需要安装和初始化，学习曲线较高。

---

## 二、整合方案：三层架构

```
┌──────────────────────────────────────────────────────────────────┐
│  Layer 1: 调度触发 (保持 deploy 现有)                              │
│  GitHub Actions (cloud cron) + systemd timer (local 6h)          │
│  → 产出: task_list.md + GitHub Issues                            │
├──────────────────────────────────────────────────────────────────┤
│  Layer 2: LoopX 控制平面 (新增)                                    │
│  loopx registry ← 结构化 goal/todo/gate/quota                    │
│  loopx quota should-run ← 预算决策                               │
│  loopx heartbeat ← 生成 Agent 执行 prompt                        │
├──────────────────────────────────────────────────────────────────┤
│  Layer 3: Agent 执行 (改造 loop-harness)                          │
│  model-ready-check.sh → loop-harness → 读取 LoopX heartbeat      │
│  → 派生 Grok/Claude/OMP → 执行 → loopx writeback                 │
└──────────────────────────────────────────────────────────────────┘
```

### 核心思路

**不替换 deploy 的调度层，而是用 LoopX 替换 deploy 的"状态管理 + 任务分发"层。**

deploy 的 GitHub Actions runner 和 systemd timer 继续触发循环，但产出的任务不再写入 Markdown 文本，而是进入 LoopX 的结构化 todo 系统。loop-harness 不再硬编码 Agent 选择，而是读取 LoopX 的 heartbeat prompt 来派生 Agent。

---

## 三、具体实施步骤

### Step 1: 在 deploy 项目中初始化 LoopX

```bash
cd ~/deploy
# 使用已有的 loopx 安装（editable install）
~/3rd/loopx/.venv/bin/pip install -e ~/3rd/loopx

# 初始化 LoopX registry
loopx start-goal --guided --project . --goal-text "vLLM 部署运维自动化"
```

初始化时将创建 `.loopx/registry.json`，包含：
- goal: "vLLM 部署运维自动化"
- registered_agents: ["grok", "claude-code", "omp"]
- agent_profiles: 每个 Agent 的二进制路径和执行模式

### Step 2: 注册 deploy 的 Agent

在 LoopX registry 中注册 deploy 项目使用的三个 Agent：

```json
{
  "coordination": {
    "registered_agents": ["grok-deploy", "claude-deploy", "omp-deploy"],
    "agent_profiles": {
      "grok-deploy": {
        "agent_id": "grok-deploy",
        "binary": "/home/xuefeiz2/3rd/grok-build/target/debug/xai-grok-pager",
        "runtime_profile": "generic_cli_agent_loop",
        "args": ["-p", "--always-approve"]
      },
      "claude-deploy": {
        "agent_id": "claude-deploy",
        "binary": "claude",
        "runtime_profile": "claude_code_visible",
        "args": ["-p"]
      },
      "omp-deploy": {
        "agent_id": "omp-deploy",
        "binary": "/home/xuefeiz2/3rd/llm_agent/oh-my-pi/packages/coding-agent/dist/omp",
        "runtime_profile": "generic_cli_agent_loop",
        "args": ["-p", "--auto-approve", "--no-session"]
      }
    }
  }
}
```

### Step 3: 改造 loop-harness.py

将 `loop-harness.py` 从"读取 Markdown 任务列表"改为"读取 LoopX heartbeat"：

```python
# 改造前: 读取 task_list.md
# tasks = parse_task_list(TASK_LIST)

# 改造后: 读取 LoopX heartbeat
import subprocess
heartbeat = subprocess.run(
    ["loopx", "heartbeat-prompt", "--project", str(REPO_ROOT)],
    capture_output=True, text=True
)
tasks = parse_loopx_heartbeat(heartbeat.stdout)
```

关键改动点：
1. **任务来源**: `task_list.md` → `loopx heartbeat-prompt`
2. **Agent 选择**: 硬编码 `AGENTS` 字典 → 从 LoopX registry 读取 agent_profiles
3. **结果回写**: 更新 `.loop/STATE.md` → `loopx writeback` + `loopx todo complete`
4. **并发控制**: 保持 `MAX_CONCURRENT_AGENTS = 3`（GPU 约束不变）
5. **模型就绪门**: 保持 `model-ready-check.sh`（LoopX quota 层的前置 gate）

### Step 4: 迁移现有状态

将 `.loop/STATE.md` 中的高优先级任务迁移为 LoopX todos：

```bash
# NVFP4 Step 0 — 等待人工决策
loopx todo add --goal-id deploy --text "NVFP4 Step 0 测试启动" --gate "human_approval"

# GPU 内存瓶颈 — 需要方案
loopx todo add --goal-id deploy --text "GPU 内存瓶颈解决 (27B+ 模型并发)" --priority high

# vllm-next 编译 — 暂停中
loopx todo add --goal-id deploy --text "vllm-next 编译完成" --status blocked
```

### Step 5: 配额与预算

用 LoopX 的 quota 系统替换 `loop-budget.md`：

```json
// .loopx/quota.json
{
  "daily_max_runs": 2,
  "daily_max_tokens": 100000,
  "max_sub_agent_spawns": 3,
  "loop_pause_all": false
}
```

在 `loop-harness.py` 中，派生 Agent 前检查：

```bash
loopx quota should-run || echo "Budget exceeded, switching to report-only"
```

---

## 四、整合后的数据流

```
GitHub Actions (cron 08:00 UTC weekdays)
    │
    ▼
scripts/loop-agent-run.sh (wrapper)
    │ 1. model-ready-check.sh (端口 9070/15721)
    │ 2. loopx quota should-run (预算检查)
    │ 3. GitHub Issues → loopx todo add (任务入队)
    ▼
loopx heartbeat-prompt (生成执行指令)
    │
    ▼
scripts/loop-harness.py (改造后)
    │ 读取 LoopX heartbeat → 解析任务 + Agent 分配
    │ ThreadPoolExecutor(max_workers=3)
    │
    ├──→ grok-deploy ← todo: "triage issue #42"
    ├──→ claude-deploy ← todo: "fix proxy routing"
    └──→ omp-deploy ← todo: "update e2e tests"
    │
    ▼
loopx writeback (结果回写)
    │ 1. loopx todo complete --evidence "..."
    │ 2. loopx evidence-log --thin
    │ 3. git commit + push
    ▼
GitHub (PRs, Issue comments, STATE.md)
```

---

## 五、收益与风险

### 收益

| 收益 | 说明 |
|------|------|
| **结构化状态** | Markdown 文本 → JSON registry，可查询、可投影 |
| **Provider-neutral** | 添加新 Agent 只需注册 profile，不改动 harness 代码 |
| **证据链** | 每个 Agent 的执行记录在 thin ledger，可追溯 |
| **标准生命周期** | todo 的 claim → complete → archive，状态明确 |
| **配额决策** | quota should-run 替代手动预算文本 |
| **多项目复用** | LoopX registry 可被多个项目共享 |

### 风险

| 风险 | 缓解措施 |
|------|---------|
| **迁移成本** | 渐进式迁移：先双写（Markdown + LoopX），验证后再切 |
| **loop-harness 改造** | 保留 `--legacy` flag，回退到 Markdown 模式 |
| **LoopX 学习曲线** | deploy 的 AGENTS.md 中补充 LoopX 操作速查 |
| **GitHub Actions 兼容** | runner 层不变，只在 harness 层改造 |

---

## 六、推荐迁移路径（渐进式）

```
Phase 1 (Week 1): 双写模式
  - 安装 LoopX，初始化 registry
  - loop-harness 同时写入 .loop/STATE.md 和 LoopX todo
  - 验证 LoopX 状态与 Markdown 一致

Phase 2 (Week 2): 读取切换
  - loop-harness 从 LoopX heartbeat 读取任务
  - 保留 Markdown 写入作为 backup
  - 验证 Agent 执行结果正确回写

Phase 3 (Week 3): 全面切换
  - 移除 Markdown 双写
  - .loop/STATE.md 改为从 LoopX 投影生成
  - loop-budget.md → LoopX quota

Phase 4 (Week 4): 清理
  - 移除 task_list.md 依赖
  - 简化 loop-agent-run.sh（去掉 Markdown 解析）
  - 更新 AGENTS.md 文档
```

---

## 七、最小可行整合（MVP — 本周可完成）

如果不想做完整迁移，可以先做最小整合：

1. **在 deploy 中安装 LoopX**（editable install）
2. **用 `loopx todo` 管理高优先级任务**（替代 TODO.md 的手动维护）
3. **用 `loopx quota should-run` 替代 loop-budget.md 的手动检查**
4. **保留 loop-harness.py 不变**（渐进式改造）

这样可以在不改动现有自动化管道的情况下，获得 LoopX 的结构化状态管理和配额控制。
