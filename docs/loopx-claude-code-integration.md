# LoopX × Claude Code — 本机配置实践

> 生成日期: 2026-08-11
> 以本机已安装的 Claude Code 为例，展示如何将 LoopX 控制平面接入现有 Agent

---

## 一、本机 Claude Code 现状

### 安装与环境

| 项目 | 值 |
|------|-----|
| **二进制** | `/home/xuefeiz2/.local/bin/claude` |
| **版本** | `2.1.159` |
| **别名** | `c` → `claude --dangerously-skip-permissions` |
| **继续** | `cc` → `claude --dangerously-skip-permissions --continue` |
| **带 lobster** | `C` / `CC` → 追加 `--dangerously-load-development-channels plugin:lobster-channel@lobster-lab` |
| **Headroom 代理** | `hcc` / `HCC` → 经 headroom proxy (8787) 转发的 token-optimized 模式 |
| **模型链路** | Claude Code → LiteLLM proxy (15721) → vLLM (9070) → GPU |

### 当前在 deploy 项目中的角色

Claude Code 通过 `loop-harness.py` 的 `AGENTS["claude"]` 被调度：

```python
# deploy/scripts/loop-harness.py
AGENTS = {
    "claude": {
        "cmd": ["claude", "-p"],
        "desc": "Claude Code (headless)",
    },
}
```

**痛点**：任务来自 Markdown 文本（`task_list.md` + `.loop/STATE.md`），Agent 执行后手动更新 STATE.md，没有结构化生命周期。

---

## 二、LoopX 控制平面概览

LoopX 的核心是一个 **本地 JSON registry**，管理以下结构化状态：

```
.loopx/
├── registry.json          # goal + todo + gate + evidence + quota
└── (skills 由 Agent surface 自动管理)
```

| 概念 | 说明 |
|------|------|
| **Goal** | 长期目标，包含 objective、registered_agents、coordination |
| **Todo** | 结构化任务：claim → complete → archive 生命周期 |
| **Gate** | 人工审批门：Agent 遇到 gate 时等待，不自行决策 |
| **Evidence** | 每次 Agent 执行的 thin ledger，可追溯 |
| **Quota** | 预算控制：`loopx quota should-run` 决定是否继续 |
| **Heartbeat** | 生成 Agent 执行 prompt：当前状态 + 待办 + 约束 |

LoopX 支持的 Agent 类型（`host_loop_activation.py`）：

| agent_type | runtime_profile | 说明 |
|------------|-----------------|------|
| `claude-code` | `claude_code_visible` | Claude Code 原生 /loop |
| `codex-cli` | `codex_cli_visible` | Codex CLI |
| `opencode` | `generic_cli_agent_loop` | OpenCode |
| `pi` | `generic_cli_agent_loop` | oh-my-pi |
| `gemini-cli` | `generic_cli_agent_loop` | Gemini CLI |
| `cursor-agent` | `generic_cli_agent_loop` | Cursor Agent |

---

## 三、配置步骤

### Step 1: 确认 LoopX 已安装

```bash
# LoopX 已在本机 editable install
~/3rd/loopx/.venv/bin/loopx --help
```

如果未安装：

```bash
cd ~/3rd/loopx
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[test]"
```

### Step 2: 在 deploy 项目中初始化 LoopX

```bash
cd ~/deploy

# 初始化 goal
loopx start-goal --guided --project . --goal-text "vLLM 部署运维自动化"
```

这将创建 `.loopx/registry.json`，结构如下：

```json
{
  "goals": [
    {
      "id": "deploy",
      "objective": "vLLM 部署运维自动化",
      "agent_type": "claude-code",
      "coordination": {
        "registered_agents": ["claude-deploy"],
        "agent_profiles": {
          "claude-deploy": {
            "agent_id": "claude-deploy",
            "binary": "/home/xuefeiz2/.local/bin/claude",
            "args": ["--dangerously-skip-permissions"],
            "env": {
              "ANTHROPIC_API_KEY": "sk-vllm-local",
              "ANTHROPIC_BASE_URL": "http://127.0.0.1:15721",
              "ANTHROPIC_AUTH_TOKEN": "sk-litellm-proxy"
            }
          }
        }
      }
    }
  ]
}
```

### Step 3: 安装 LoopX 项目技能

LoopX 为不同 Agent surface 提供项目技能（skill 文件），让 Agent 理解 LoopX 状态：

```bash
# 为 Claude Code 安装 LoopX 技能
loopx slash-commands --install --surface claude-code
```

这会在 `~/.claude/skills/` 下创建 `/loopx` 技能文件，使 Claude Code 能够：

- 理解 `/loopx` slash command
- 读取当前 goal 状态和待办
- 执行 writeback（完成 todo、追加证据）

### Step 4: 迁移现有任务为 LoopX Todo

将 `TODO.md` 中的高优先级任务迁移为结构化 todo：

```bash
# NVFP4 Step 0 — 等待人工决策
loopx todo add --goal-id deploy \
  --text "NVFP4 Step 0 测试启动" \
  --gate human_approval \
  --priority high

# GPU 内存瓶颈
loopx todo add --goal-id deploy \
  --text "GPU 内存瓶颈解决 (27B+ 模型并发 OOM)" \
  --priority high

# vllm-next 编译 — 暂停中
loopx todo add --goal-id deploy \
  --text "vllm-next 编译完成 (MLIR 版本升级)" \
  --status blocked

# 各模型 E2E 测试
loopx todo add --goal-id deploy \
  --text "vllm-next E2E 测试 (编译完成后)" \
  --depends "vllm-next 编译完成"
```

### Step 5: 配置配额

```bash
# 设置每日配额
loopx quota set --goal-id deploy \
  --max-runs 2 \
  --max-tokens 100000 \
  --max-sub-agents 3
```

### Step 6: 配置 Heartbeat Prompt

LoopX 的 heartbeat 是 Agent 每次执行前读取的 prompt，包含：

- 当前 goal objective
- 活跃 todo 列表（含优先级、gate 状态）
- 配额状态
- 项目约束（从 `loop-constraints.md` 读取）
- 最近的证据链

```bash
# 生成 heartbeat prompt（供 Claude Code 使用）
loopx heartbeat-prompt --goal-id deploy --agent-type claude-code
```

输出示例：

```
## Goal: vLLM 部署运维自动化

### Active Todos (3)
1. [HIGH] NVFP4 Step 0 测试启动 — ⏸ GATE: human_approval
2. [HIGH] GPU 内存瓶颈解决 — 📋 Ready
3. [MED]  vllm-next 编译完成 — 🔴 Blocked

### Quota
Runs: 0/2 | Tokens: 0/100k | Sub-agents: 0/3

### Constraints
- Don't push before telling me
- Never auto-merge to main without human approval
- Max 3 fix attempts per item
- Frozen: nvfp4-prod/, qwen35-9b-deepseek-prod/, vllm-next/, vllm-nightly/

### Next Action
Review todo #2 (GPU 内存瓶颈). Port 9070 exclusive — check current model before any change.
```

---

## 四、Claude Code 执行流程

### 交互式使用（日常）

```bash
cd ~/deploy

# 启动 Claude Code，自动加载 LoopX 技能
claude --dangerously-skip-permissions

# 在 Claude Code 中
> /loopx                        # 查看当前状态
> /loopx                        # Claude 读取 heartbeat，执行待办
```

Claude Code 的执行循环：

```
1. /loopx → 读取 heartbeat-prompt
2. 检查 quota should-run
3. 挑选下一个 ready 的 todo
4. 检查 gate（human_approval → 等待）
5. 执行任务（如：诊断 GPU 瓶颈）
6. loopx todo complete --evidence "..."
7. 回到步骤 2
```

### 自动化使用（通过 loop-harness）

改造 `scripts/loop-harness.py` 的 Agent 调用部分：

```python
# 改造前 — 硬编码 prompt
result = subprocess.run(
    ["claude", "-p"],
    input=task_prompt,          # 从 Markdown 拼装的 prompt
    capture_output=True, text=True
)

# 改造后 — 从 LoopX 读取 heartbeat
heartbeat = subprocess.run(
    ["loopx", "heartbeat-prompt", "--goal-id", "deploy", "--agent-type", "claude-code"],
    capture_output=True, text=True
)

result = subprocess.run(
    ["claude", "-p"],
    input=heartbeat.stdout,
    capture_output=True, text=True
)

# 结果回写
subprocess.run([
    "loopx", "todo", "complete",
    "--goal-id", "deploy",
    "--evidence", result.stdout
])
```

### Headroom 代理模式

对于 token-optimized 的 Claude Code（`hcc` 别名），heartbeat 同样适用：

```bash
# headroom 代理的 Claude Code 也读取同一个 heartbeat
ANTHROPIC_API_KEY="sk-vllm-local" headroom wrap claude --no-proxy \
  -- --dangerously-skip-permissions < <(loopx heartbeat-prompt --goal-id deploy)
```

---

## 五、数据流全景

```
┌─────────────────────────────────────────────────────────────┐
│  触发层 (保持 deploy 现有)                                    │
│                                                             │
│  GitHub Actions (cron 08:00 UTC weekdays)                   │
│  systemd timer (local 6h)                                   │
│  手动: claude --dangerously-skip-permissions                 │
└──────────────────────┬──────────────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────────────┐
│  LoopX 控制平面 (.loopx/registry.json)                       │
│                                                             │
│  1. loopx quota should-run  →  预算检查                      │
│  2. loopx heartbeat-prompt  →  生成执行指令                  │
│     ├── goal objective                                         │
│     ├── active todos (优先级 + gate 状态)                      │
│     ├── 项目约束 (loop-constraints.md)                         │
│     └── 最近证据链                                             │
└──────────────────────┬──────────────────────────────────────┘
                       │ heartbeat prompt
                       ▼
┌─────────────────────────────────────────────────────────────┐
│  Claude Code 执行                                            │
│                                                             │
│  /home/xuefeiz2/.local/bin/claude                           │
│    --dangerously-skip-permissions                            │
│    → LiteLLM proxy (15721) → vLLM (9070) → GPU             │
│                                                             │
│  执行内容:                                                   │
│  ├── 诊断 GPU 内存瓶颈                                       │
│  ├── 更新部署配置                                            │
│  └── (遇到 gate → 等待人工审批)                               │
└──────────────────────┬──────────────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────────────┐
│  结果回写                                                     │
│                                                             │
│  loopx todo complete --evidence "..."                        │
│  loopx evidence-log --thin                                  │
│  git commit + push                                          │
└─────────────────────────────────────────────────────────────┘
```

---

## 六、关键配置对照表

| 配置项 | deploy 现有方式 | LoopX 方式 |
|--------|----------------|------------|
| **Agent 注册** | `loop-harness.py` 硬编码 `AGENTS` 字典 | `.loopx/registry.json` → `agent_profiles` |
| **任务队列** | `task_list.md` (Markdown) | `loopx todo` (结构化 JSON) |
| **状态管理** | `.loop/STATE.md` (Markdown) | `.loopx/registry.json` (JSON) |
| **执行 prompt** | 脚本拼装 Markdown 文本 | `loopx heartbeat-prompt` |
| **人工审批** | `loop-constraints.md` 文本约定 | `loopx todo --gate human_approval` |
| **预算控制** | `loop-budget.md` 手动文本 | `loopx quota should-run` |
| **证据链** | `loop-run-log.md` 追加日志 | `loopx evidence-log --thin` |
| **结果回写** | 手动更新 STATE.md | `loopx todo complete --evidence` |
| **模型就绪门** | `scripts/model-ready-check.sh` | 保持不变（LoopX 的前置 gate） |

---

## 七、最小可行实践（本周可完成）

### 1. 初始化 LoopX registry

```bash
cd ~/deploy
~/3rd/loopx/.venv/bin/loopx start-goal --guided --project . --goal-text "vLLM 部署运维自动化"
```

### 2. 安装 Claude Code 技能

```bash
~/3rd/loopx/.venv/bin/loopx slash-commands --install --surface claude-code
```

### 3. 添加关键 todo

```bash
loopx todo add --goal-id deploy --text "GPU 内存瓶颈解决" --priority high
loopx todo add --goal-id deploy --text "NVFP4 Step 0 测试启动" --gate human_approval
```

### 4. 日常使用

```bash
cd ~/deploy
claude --dangerously-skip-permissions
# 在 Claude Code 中:
> /loopx
```

Claude Code 将读取 heartbeat，了解当前待办、约束、配额，然后执行下一个 ready 的任务。

### 5. 自动化集成（后续）

改造 `loop-harness.py`，将 prompt 来源从 Markdown 切换为 `loopx heartbeat-prompt`，结果回写从手动更新 STATE.md 切换为 `loopx todo complete`。

---

## 八、扩展到其他 Agent

同一套 LoopX registry 可以接入本机所有 Code Agent：

| Agent | alias | agent_type | 接入方式 |
|-------|-------|-----------|---------|
| Claude Code | `c` / `cc` | `claude-code` | 已配置 |
| Grok | `grok` | `other-agent` | 注册 profile，heartbeat 同样适用 |
| OpenCode | `o` / `ovllm` | `opencode` | `loopx slash-commands --install --surface opencode` |
| oh-my-pi | `p` / `omp` | `pi` | `loopx slash-commands --install --surface pi` |
| jcode | `jcode` | `other-agent` | 注册 profile |
| Headroom CC | `hcc` | `claude-code` | 同 Claude Code，环境变量不同 |

每个 Agent 共享同一个 registry 中的 goal 和 todo，通过 `claimed_by` 字段区分谁在执行哪个任务。GPU 并发约束（max 3）由 quota 层控制。
