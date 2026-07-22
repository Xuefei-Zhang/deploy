# Loop Engineering 修订设计 — 基于 Loop Engineering 框架

> 状态：草案 v2，待讨论
> 日期：2026-07-22
> 参考：~/projects/loop-agentic/loop-engineering/

---

## 一、Loop Engineering 框架回顾

### 核心定义

Loop Engineering 不是写 prompt，而是**设计控制系统**：

```
调度器触发 → 读状态 → Skill 编排 → Sub-agent 执行 → 验证门控 → 人类升级
```

### 六大原语

| 原语 | 作用 |
|------|------|
| **1. Automations / Scheduling** | 心跳——没有调度就是一次性 agent run |
| **2. Worktrees** | 并行不混乱——每个 agent 独立工作目录 |
| **3. Skills** | 持久化的"意图"——约定、规则、领域知识 |
| **4. Plugins & Connectors (MCP)** | 连接外部系统（GitHub、Linear、Slack） |
| **5. Sub-agents (Maker/Checker)** | 修复与验证永远分离 |
| **+ Memory / State** | 跨 session 的持久记忆 |

### 三种部署模式

| | TUI 调度器 | GitHub Actions | 混合模式 |
|---|---|---|---|
| **定时器在哪** | 本地 TUI 进程 | GitHub 服务器 | GitHub + 本机 |
| **Agent 在哪跑** | 本地 TUI 进程 | Actions runner VM | 本机 |
| **需要一直开着** | 是 — TUI 进程 | 否 — GitHub 托管 | 是 — 本机接收事件 |
| **适合阶段** | L1 试跑 | L2+ 生产 | **L2+ 需要本机 Agent 能力** |

### 关键发现：GitHub Actions 示例是"骨架"

`examples/github-actions/daily-triage.yml` 的第三步是**占位符**：

```yaml
- name: Run triage agent
  run: |
    echo "::notice::Wire this step to your agent harness."
    echo "TODO: Wire your agent harness here"
```

**Loop Engineering 框架明确说：GitHub Actions 本身不包含 AI Agent——你需要自己把 Agent 接进来。** 接线方式有三种：

| 方式 | 怎么接线 | 适用场景 |
|------|---------|---------|
| **Codex CLI** | Actions 里直接调 `codex` 命令行 | 用 OpenAI 模型 |
| **repository_dispatch + Self-Hosted Runner** | Actions 发事件到本机 runner，runner 上跑 Grok/Claude | 用 Grok 或 Claude |
| **自定义脚本** | 纯规则脚本（不需要 AI） | L0 级别 |

---

## 二、当前问题

### 问题 1：脚本代替了 Agent

当前 `gather-tasks.sh` 和 `comment-new-issues.sh` 是硬编码逻辑。Loop Engineering 的原语中没有"自定义脚本"作为信号处理单元——**Skill 才是**。

### 问题 2：Cloud VM 没有本机上下文

`runs-on: ubuntu-latest` 跑在 GitHub 的虚拟机上，无法访问本机状态（GPU、端口、进程）。对于 deploy 项目来说，这意味着云端层看不到"vLLM 是否活着"。

### 问题 3：缺少模型就绪检查

Agent 的工作依赖本地模型（通过 proxy 15721 → vLLM 9070）。如果模型没部署或挂了，Agent 无法工作。需要一个**模型就绪检查**机制：
- 检测模型是否部署
- 如果没部署 → 执行 offload/restart/start
- 模型 ready 后才开始 Agent 工作

### 问题 4：Gather Skill 不存在 — 概念本身就是错的

Loop Engineering 框架中**没有 "gather" 这个概念**。正确的术语是 **Triage（分诊）**。

信号收集不是独立步骤——它是 triage 的第一阶段。Triage Skill 的输入就是原始信号（Issue/PR/CI），输出是分类后的结果。中间没有"先 gather 再 triage"的两步。

原始设计中的 `watchdog-triage.mds` 是我们自己创造的，分类体系（High/Medium/Low）也不对。Loop Engineering 的标准分类是四个桶：

| 分类 | 含义 | 后续 |
|------|------|------|
| **Fix** | 可以自动修复 | L2+ 自动执行 |
| **Quarantine** | 不确定，隔离观察 | 标记，下次再看 |
| **Escalate** | 超出 Agent 能力 | 通知用户 |
| **Noise** | 忽略 | 不处理 |

---

## 三、修订方案

### 核心变更

采用 Loop Engineering 的**混合模式**（模式三）：

```
之前：GitHub Actions (Cloud VM) → gather-tasks.sh → task_list.md
之后：GitHub Event → Self-Hosted Runner (本机) → Agent (Grok) → task_list.md
```

### 新架构

```
┌──────────────────────────────────────────────────────────────────┐
│  GitHub Event (schedule / issue / PR)                           │
│  触发器: 工作日 08:00 UTC + Issue 创建/重开/打标签 + 评论        │
└──────────────────────┬───────────────────────────────────────────┘
                       │ webhook
                       ▼
┌──────────────────────────────────────────────────────────────────┐
│  GitHub Actions Workflow (runs-on: self-hosted)                  │
│  运行在本机 self-hosted runner 上，不再用 ubuntu-latest           │
└──────────────────────┬───────────────────────────────────────────┘
                       │ spawn (grok -p "prompt")
                       ▼
┌──────────────────────────────────────────────────────────────────┐
│  Agent: Triage (Grok primary, OMP fallback, headless)           │
│                                                                 │
│  前置: 模型就绪检查 (port 9070 + 15721)                          │
│    → 如果模型未就绪: vllm_fp8 start → 等待 healthy               │
│    → 如果模型已就绪: 继续                                        │
│                                                                 │
│  输入:                                                           │
│    - gh issue list / gh pr list (原始信号)                       │
│    - .loop/STATE.md (上次运行状态)                               │
│    - 本机部署状态 (ss -tlnp, nvidia-smi, curl /health)           │
│                                                                 │
│  工作:                                                           │
│    1. 读取所有 open Issue 和 PR 的详细内容                       │
│    2. 结合 STATE.md 判断哪些是重复/已处理/噪声                    │
│    3. 分类: High-Priority / Watch / Noise                        │
│    4. 生成 task_list.md (Markdown, 人类可读)                     │
│    5. 新 Issue 智能回复 (Agent 写，不是模板)                     │
│                                                                 │
│  输出:                                                           │
│    - task_list.md                                                │
│    - .loop/STATE.md 更新                                        │
│    - Issue 评论                                                  │
│                                                                 │
│  约束:                                                           │
│    - 5 分钟超时                                                 │
│    - L1 模式: 只报告，不修改部署配置                             │
│    - 只写 task_list.md + STATE.md + Issue comment               │
└──────────────────────┬───────────────────────────────────────────┘
                       │ git commit + push
                       ▼
┌──────────────────────────────────────────────────────────────────┐
│  Git Repo (task_list.md)                                        │
└──────────────────────┬───────────────────────────────────────────┘
                       │ git pull
                       ▼
┌──────────────────────────────────────────────────────────────────┐
│  Local: systemd Timer → loop-harness.py → Agent: Triage         │
│  (保持不变)                                                      │
└──────────────────────────────────────────────────────────────────┘
```

---

## 四、Agent 配置

### 主备 Agent

| 角色 | Agent | 命令 | 理由 |
|------|-------|------|------|
| **Primary** | Grok | `grok -p "prompt"` | 独立进程，headless 稳定，不依赖本地模型 |
| **Alternative** | OMP (oh-my-pi) | `omp -p "prompt"` | Grok 不可用时降级，本地模型链路 |

### 各 Agent 的无交互模式

| Agent | Headless 命令 | Auto-approve | JSON 输出 | 无 TTY 运行 |
|-------|-------------|-------------|-----------|------------|
| **OMP (oh-my-pi)** | `omp -p "prompt"` | `--auto-approve` | `--mode json` | ✅ |
| **Grok** | `grok -p "prompt"` | `--always-approve` | `--output-format json` | ✅ |
| **Claude Code** | `claude -p "prompt"` | `--allowedTools` | `--output-format json` | ✅（稳定性问题） |
| **Codex CLI** | `codex exec "prompt"` | `--ask-for-approval never` | `--json` (JSONL) | ✅ |

**结论**：所有主流 Agent 都支持 `agent -p "prompt"` 模式——把 prompt 作为参数传入，Agent 执行后输出到 stdout 并退出。这就是 Loop Engineering 说的"接线"。

### OMP 特殊配置

- 模型链路：OMP → proxy (127.0.0.1:15721) → vLLM (9070) → GPU
- 环境变量：`PI_CONFIG_DIR=~/.pi`, `PI_CODING_AGENT_DIR=~/.pi/agent`
- 额外参数：`--no-session`（无状态）, `--no-extensions`（减少干扰）

### Workflow 中 spawn Agent 的方式

推荐方案：**Wrapper 脚本**

```yaml
# daily-triage.yml
- name: Run triage agent
  run: timeout 300 bash scripts/loop-agent-run.sh
  env:
    GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
    LOOP_PROMPT_FILE: .loop/skills/triage.mds
```

```bash
# scripts/loop-agent-run.sh
#!/usr/bin/env bash
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")"/.. && pwd)"

# 1. 模型就绪检查 — 使用已有的 health_check 模块
check_model_ready() {
  python3 -c "
import sys; sys.path.insert(0, '$REPO_ROOT/proxy-switch')
from core.health_check import check_backend, check_proxy_health
backend = check_backend(9070)
proxy = check_proxy_health(15721)
ok = backend.healthy and proxy.get('healthy', False)
print(f'backend={backend.healthy} proxy={proxy.get(\"healthy\", False)}')
sys.exit(0 if ok else 1)
"
}

# 2. 如果模型或 proxy 未就绪，执行两阶段恢复
restore_model() {
  echo "Model/Proxy not ready — offloading and restoring..."

  # Phase 1: Offload + restart vLLM
  vllm_fp8 stop 2>/dev/null || true
  sleep 5
  vllm_fp8 start
  # vllm_fp8 start 的第 6 步会调用 register_litellm（proxy 重启），
  # 但该步骤标记为 non-fatal，所以需要独立验证 proxy 状态

  # 等待 vLLM healthy (最多 120s)
  for i in $(seq 1 24); do
    sleep 5
    if curl -sf http://localhost:9070/v1/models >/dev/null 2>&1; then
      echo "vLLM healthy"
      break
    fi
    if [[ $i -eq 24 ]]; then
      echo "vLLM restore failed after 120s"
      return 1
    fi
  done

  # Phase 2: Verify proxy (15721) — 独立于 vLLM
  for i in $(seq 1 12); do
    sleep 5
    if curl -sf http://localhost:15721/health >/dev/null 2>&1; then
      echo "Proxy healthy"
      return 0
    fi
  done

  # Proxy 未恢复 — 强制重启 LiteLLM
  echo "Proxy not healthy after vllm_fp8 start — force restarting LiteLLM..."
  bash proxy-switch/start-litellm.sh --force --no-config 2>/dev/null || true
  for i in $(seq 1 12); do
    sleep 5
    if curl -sf http://localhost:15721/health >/dev/null 2>&1; then
      echo "Proxy recovered after force restart"
      return 0
    fi
  done

  echo "Proxy restore failed after 120s"
  return 1
}

check_model_ready || restore_model || { echo "Model restore failed, skipping"; exit 1; }

# 2. 构建 prompt (Skill + 上下文)
PROMPT=$(cat .loop/skills/triage.mds)
PROMPT="$PROMPT

Current state:
$(cat .loop/STATE.md)

Signal:
$(gh issue list --state open --json title,number,labels,createdAt)"

# 3. Spawn Agent (Grok primary, OMP fallback)
if timeout 300 grok -p --always-approve "$PROMPT"; then
  echo "Grok completed successfully"
else
  echo "Grok failed, falling back to OMP..."
  # OMP 需要本地模型就绪
  bash scripts/model-ready-check.sh || { echo "OMP also needs model, skipping"; exit 1; }
  timeout 300 omp -p --auto-approve --no-session "$PROMPT"
fi

# 4. Commit + push
git add task_list.md .loop/STATE.md .loop/loop-run-log.md
git diff --cached --quiet || {
  git commit -m "loop: triage run ($(date -u +%Y-%m-%dT%H:%M:%SZ))"
  git push origin HEAD || echo "WARNING: push failed"
}
```

**为什么用 wrapper 而不是直接在 YAML 里写 `grok -p`：**
- YAML 里的 prompt 很难维护（多行字符串、转义问题）
- Wrapper 可以加模型就绪检查、超时控制、错误处理
- Skill 文件独立管理，不耦合到 CI 配置

---

## 五、Skill 设计

### Loop Engineering 的 Skill 体系

原始框架的 Skill 集合：

| Skill | 作用 | deploy 项目 |
|-------|------|-----------|
| `loop-triage` | 核心——读信号，分类为 Fix/Quarantine/Escalate/Noise | ✅ 需要 |
| `loop-budget` | Token 预算检查 | ❌ 不需要（本地模型） |
| `loop-verifier` | Maker/Checker 验证 | ✅ L2+ 需要 |
| `minimal-fix` | 简单修复 | ✅ L2+ 需要 |

**没有 "gather" skill，因为信号收集是 triage 的第一阶段，不是独立步骤。**

每个 Pattern 有自己的 triage 变体：`ci-triage`、`pr-review-triage`、`issue-triage` 等。Triage 的输出格式是四个分类桶，不是 High/Medium/Low。

Skill 是**静态的 `SKILL.md` 文件**——不是动态组合的 prompt。`loop-init` CLI 负责根据 pattern 和 tool 生成正确的文件。

### 修订：统一为一个 Triage Skill

云端和本地不需要两个不同的 skill。Loop Engineering 的设计是：**一个 skill，不同上下文**。

Triage 是信号收集 + 分类的完整过程——不是"先 gather 再 triage"的两步。

| | 云端 Triage (Runner) | 本地 Triage (Harness) |
|---|---|---|
| **输入** | Issue/PR + 本机部署状态 + STATE.md | task_list.md + Issue 详情 + STATE.md |
| **输出** | task_list.md + STATE.md + Issue 评论 | STATE.md 更新 + Issue 评论 |
| **Skill** | 同一个 `.loop/skills/triage.mds` | 同一个 `.loop/skills/triage.mds` |
| **分类** | Fix / Quarantine / Escalate / Noise | Fix / Quarantine / Escalate / Noise |
| **区别** | 有本机上下文，做初步 triage | 读云端结果，做深度 triage |

### 模型就绪检查 — 复用已有基础设施

这是 deploy 项目特有的需求。原始 Loop Engineering 没有"硬件就绪"的概念。

**实现方式**：wrapper 脚本调用已有的 `proxy-switch/core/health_check.py`，不写新 Skill。

```
check_model_ready():
  1. check_backend(9070) → auto-detect engine + health
  2. check_proxy_health(15721) → proxy health
  3. 全部正常 → 继续

restore_model():
  1. vllm_fp8 stop (offload 清理)
  2. vllm_fp8 start (重新部署 vllm-prod 基础模型)
  3. 等待 vLLM healthy (最多 120s, 每 5s 检查 port 9070)
  4. 验证 Proxy healthy (检查 port 15721)
     → 注意：vllm_fp8 start 的第 6 步会调用 register_litellm 重启 proxy，
       但该步骤标记为 non-fatal，proxy 可能未恢复
  5. 如果 Proxy 未恢复 → 强制重启 LiteLLM (`bash proxy-switch/start-litellm.sh --force --no-config`)
  6. 全部 healthy → 继续 / 失败 → escalation → 通知用户 → 跳过
```

**两端都做**：云端 runner 和本地 harness 在 spawn Agent 之前都执行同样的检查。

---

## 六、Self-Hosted Runner 设计

### Runner 作为轻量级 Bootloader

Runner 的角色：
1. **守护进程** — systemd service，开机自启
2. **任务接收器** — 监听 GitHub webhook，接收 workflow 任务
3. **Agent 启动器** — 执行 wrapper 脚本，spawn Agent

### 架构

```
systemd user service
  └── gh-runner-deploy.service
       └── ~/.github-runner/deploy/Run
            └── scripts/loop-agent-run.sh (wrapper)
                 └── omp -p "prompt" (Primary Agent)
                 └── grok -p "prompt" (Fallback)
```

### Runner 配置

| 配置项 | 值 |
|--------|---|
| 安装目录 | `~/.github-runner/deploy/` |
| 用户 | `xuefeiz2` (当前用户) |
| systemd | `~/.config/systemd/user/gh-runner-deploy.service` |
| 标签 | `deploy`（已有） |
| 认证 | `gh auth login` (当前用户的 PAT) |
| 开机自启 | `systemctl --user enable gh-runner-deploy` |
| 重启策略 | `Restart=on-failure`, `RestartSec=30` |

---

## 七、需要做的事

### Phase 1: Runner 基础设施

1. **安装 Self-Hosted Runner**
   - 从 GitHub repo settings 下载 runner
   - 配置 `config.sh --unattended --labels deploy`
   - 注册为 systemd user service
   - 验证：`systemctl --user status gh-runner-deploy`

2. **Wrapper 脚本**
   - `scripts/loop-agent-run.sh` — Agent 启动 wrapper（含模型就绪检查）
   - `scripts/model-ready-check.sh` — 独立可调用的模型就绪检查脚本

### Phase 2: Workflow + Skill

3. **修改 daily-triage.yml**
   - `runs-on: [self-hosted, deploy-loop]`
   - 用 wrapper 脚本代替 `gather-tasks.sh`

4. **统一 Triage Skill**
   - 删除 `watchdog-triage.mds`
   - 新建 `.loop/skills/triage.mds`（基于 Loop Engineering 的 `loop-triage` 模板）
   - 加入 deploy 特定规则（端口检查、GPU 状态、模型 offload）

5. **新建 Model Ready 脚本**
   - `scripts/model-ready-check.sh` — 复用 `health_check.py` + `deploy` CLI

### Phase 3: 清理 + 文档

6. **删除旧脚本**
   - `scripts/gather-tasks.sh`
   - `scripts/comment-new-issues.sh`

7. **更新文档**
   - `.loop/LOOP.md` — 新架构
   - `.scratch/loop-architecture.d2` — 新图
   - 更新本设计文档为最终版

---

## 八、待讨论问题

### Q1: Gather vs Triage — 答案：没有 Gather，只有 Triage

**调研结论**：Loop Engineering 框架中**不存在 "gather" 这个概念**。信号收集是 triage 的第一阶段，不是独立步骤。

**修订方案：统一为一个 Triage Skill**
- 云端和本地用同一个 `.loop/skills/triage.mds`
- 云端 triage 有本机上下文（端口、GPU），输出 task_list.md
- 本地 triage 读 task_list.md，做深度 triage
- 分类使用标准四桶：Fix / Quarantine / Escalate / Noise
- 符合 Loop Engineering 原设计（一个 skill，不同上下文）

**旧脚本删除**：`gather-tasks.sh`、`comment-new-issues.sh`、`watchdog-triage.mds`

### Q2: 模型就绪检查 — 全自动恢复（✅ 已定）

**已有基础设施**：

| 文件 | 能力 |
|------|------|
| `proxy-switch/core/health_check.py` | vLLM metrics、llama-server、proxy 健康检查 |
| `proxy-switch/core/backend_detect.py` | 自动检测端口上的引擎类型 |
| `proxy-switch/deploy.sh` | 完整部署验证（profile-based） |
| `model-deploy/deploy` | 统一 start/stop/status CLI |

**模型恢复链路（全自动，两阶段）**：

```
wrapper 脚本启动
  → health_check.py 检测链路 (port 9070 + 15721)
  → 全部正常 → 继续 Agent 工作
  → 任一异常：
      → Phase 1: vllm_fp8 stop → vllm_fp8 start
        → 等待 vLLM healthy (port 9070, 最多 120s)
        → vllm_fp8 start 内部会调用 register_litellm 重启 proxy
      → Phase 2: 独立验证 Proxy (port 15721)
        → 如果 Proxy healthy → 继续 Agent 工作
        → 如果 Proxy 未恢复 → 强制重启 LiteLLM
          (bash proxy-switch/start-litellm.sh --force --no-config)
        → 等待 Proxy healthy (最多 60s)
  → 恢复失败 → 记录 escalation → 通知用户 → 跳过本轮（不 block）
```

**为什么需要两阶段**：`vllm_fp8 start` 的第 6 步会调用 `register_litellm`
（来自 `deploy-lib/litellm-register.sh`），但该步骤标记为 **non-fatal**——
如果 proxy 重启失败，vLLM 仍然报告 start 成功。因此需要在 wrapper 脚本中
**独立验证** proxy 状态，并在必要时强制重启。

**两端都做**：云端 runner 和本地 harness 在 spawn Agent 之前都执行同样的模型就绪检查。

### Q3: Runner 的 `gh` 认证（✅ 已调研）

**调研结果**：

本机 `gh` CLI 的 token 已过期（`/usr/bin/gh auth status` 报 invalid）。
但这对 Runner 工作流**没有影响**——原因如下：

| 认证类型 | 文件/来源 | 作用 | 状态 |
|---------|----------|------|------|
| Runner 自身认证 | `~/.github-runner/deploy/.credentials` | Runner 与 GitHub Actions 服务通信 | 安装时配置，长期有效 |
| Workflow 内的 `gh` CLI | `GITHUB_TOKEN` 环境变量 | Actions 自动注入，workflow step 内可用 | 每次 workflow 运行自动生效 |
| 本机 `gh auth login` | `~/.config/gh/hosts.yml` | 用户交互式 `gh` 命令 | 已过期，需 `gh auth login` 重新认证 |

**结论**：Runner 的 workflow step 中使用 `gh` CLI 时，GitHub Actions 会自动注入
`GITHUB_TOKEN` 环境变量——**不需要本机 `gh auth login`**。这是选项 B。

如果需要在本机直接调试 `gh` 命令（非 workflow 环境），则需要重新 `gh auth login`。

### Q4: 并发限制（✅ 已定）

**不是调度时间错开的问题——是 GPU 并发上限。**

所有 Agent 共享同一块 GPU 和同一个 vLLM 实例（port 9070）。理论上可以并行
启动很多 Agent 进程，但超过 2-3 个并发后，vLLM 内部会陷入 KV cache 频繁切换
和 scheduling overhead，输出 token 的效率急剧下降。

**约束**：编排层维护一个信号量，同一时间最多 **3 个 Agent** 并发执行。

```
任务队列: [T1, T2, T3, T4, T5]
         ↓
编排层 (semaphore max=3)
         ↓
并发槽: [Agent(T1)] [Agent(T2)] [Agent(T3)]  ← 满
         ↓ T1 完成
并发槽: [___]        [Agent(T2)] [Agent(T3)]
         ↓ 填入 T4
并发槽: [Agent(T4)] [Agent(T2)] [Agent(T3)]
```

调度时间（云端 08:00、本地 02/14/20）仍然需要错开，避免两端同时触发大量任务，
但核心限制是并发槽位数，不是调度时间。

### Q5: 通知通道 — 延后，先用 Markdown 记录（✅ 已定）

**当前阶段不接入外部通知通道**（Telegram / Gmail / Lark 等）。原因：
- 引入新依赖 = 新 bug 面，可能影响基础功能
- 用户不熟悉这些配置，绑定过程有风险

**替代方案**：所有 escalation 写入 `.loop/escalations.md`（append-only markdown）。
用户可以在方便时查看这个文件，了解系统遇到了哪些问题。

格式：
```markdown
## 2026-07-22T08:15:32Z
- **类型**: 模型恢复失败
- **详情**: vllm_fp8 start 后 120s 内 port 9070 未响应
- **处理**: 跳过本轮 triage
- **重试**: 下一轮自动重试
```

**未来**：当系统稳定运行后，再接入 Telegram/邮箱等通知通道。

### Q6: 权限边界 — 设计之初就定死

**设计原则：Agent 能做的全自动做，做不了的通知用户，永远不 block 等确认。**

权限在设计阶段就定死，不在运行时弹出"请确认"。

| 操作 | Agent 权限 |
|------|-----------|
| 读取 Issue/PR、本机状态 | **全权** |
| 分类、优先级判断、写评论 | **全权** |
| 生成/更新 task_list.md、STATE.md | **全权** |
| 模型未就绪 → start/restart vLLM | **全权** |
| 简单修复（文档、注释、配置小修） | **全权** |
| 修改 systemd service / proxy 核心路由 | **暂不实现** — 放在后面讨论 |
| 修改 Frozen 区域（NVFP4、DeepSeek 等） | **禁止** — denylist |

### Escalation = 异步通知，不是同步阻塞

Agent 遇到处理不了的情况时：

1. **记录** — 写入 `.loop/escalations.md`（append-only）
2. **继续** — 不 block，处理下一个任务

```
Agent 遇到无法处理的问题
  → 追加记录到 .loop/escalations.md
  → 继续下一个任务（不等用户回复）

用户查看 .loop/escalations.md
  → 自己处理（手动修 / 回复 Issue / 调整配置）
  → 或者忽略
```

**连续失败处理**：同一个 Issue 连续 3 次 fix 失败 → 记录 escalation → 不再重试。

**资源异常**：GPU OOM / 磁盘满 → 记录 escalation → 跳过本轮。

### 通知通道

**当前阶段**：所有 escalation 写入 `.loop/escalations.md`。
**未来**：接入 Telegram/邮箱等（系统稳定后再做）。
**已有**：GitHub Issue comment（系统内通知，不需要额外配置）。

### Q7: 编排层（Harness）— 固定代码 vs Agent（✅ 已定）

**核心认知**：Agent 不是编排层。Agent 是被编排的对象。

```
触发信号 (Issue/PR/Timer)
    ↓
┌─────────────────────────────────────────────┐
│  编排层 (Harness) — 固定代码                  │
│  Python/Go/Rust，硬逻辑，无 AI                │
│                                             │
│  职责：                                       │
│  1. 读信号 → 解析任务                         │
│  2. 模型就绪检查（port 9070 + 15721）         │
│  3. 并发控制（semaphore max=3）              │
│  4. 组合 prompt（Skill + STATE.md + 信号）    │
│  5. spawn Agent 进程                         │
│  6. 等待完成 / 超时杀死                       │
│  7. 检查结果 → 决定重试/降级/escalation       │
│  8. git commit + push                        │
└──────────────────────┬──────────────────────┘
                       ↓ spawn (subprocess)
┌─────────────────────────────────────────────┐
│  Agent (Grok / OMP) — 执行单元               │
│                                             │
│  接收：组合好的 prompt（字符串）               │
│  输出：修改后的文件 + exit code               │
│  生命周期：独立进程，启动 → 执行 → 退出        │
│  无状态：不记得上一次运行                      │
└─────────────────────────────────────────────┘
```

**关键区分**：

| | 编排层 (Harness) | Agent |
|---|---|---|
| **是什么** | 固定代码（Python 脚本） | LLM 推理进程 |
| **做什么** | 流程控制、检查、超时、重试 | 理解、分类、写代码 |
| **有状态吗** | 通过文件（STATE.md）读状态 | 无状态，每次新进程 |
| **prompt 在哪** | 编排层从 Skill 文件组合 prompt | 接收组合好的 prompt |
| **谁调用谁** | 编排层 spawn Agent | — |

**为什么需要这一层**：

之前你写 C++ 代码时，Agent 是"对话对象"——你 prompt，它返回，你修正。
Loop Engineering 的本质是**把你从循环中剔除**：

- **有人的循环**：你 → prompt Agent → 看结果 → 修正 → 再 prompt
- **Loop Engineering**：Issue/PR 触发 → 编排层 → spawn Agent → 检查结果 → 继续

所有 prompt 要么固定在代码里（system prompt、Skill 文件），
要么是 Agent 生成后发给另一个 Agent（implementer → reviewer）。
**中间没有人参与。**

**编排层的具体形态**：

云端路径：`scripts/loop-agent-run.sh`（wrapper 脚本）
- 由 GitHub Actions workflow 调用
- 做模型检查 → 组合 prompt → spawn Agent → 检查结果 → commit

本地路径：`scripts/loop-harness.py`（Python 脚本）
- 由 systemd Timer 触发
- 做 git pull → 模型检查 → 解析任务 → 并发 spawn Agent → commit

两者共享相同的检查逻辑（模型就绪、超时控制、escalation 记录）。

---

## 八、预算与并行设计

### 预算：本地模型 = 无 API 成本

**关键前提**：所有 Agent 使用本机模型（vLLM / llama.cpp），不产生 API 费用。

| 对比项 | Cloud API 模式 | 本机模型模式（我们） |
|--------|---------------|-------------------|
| Token 成本 | 按量计费，需要预算控制 | **无** |
| 上下文限制 | 200K-256K，需要控制 | 200K-256K，超了就存文件 |
| 并发限制 | 受 API rate limit 限制 | **有**：最多 3 个 Agent 并发（GPU/KV cache 限制） |
| 实际瓶颈 | 钱 | GPU 内存（port 9070 独占） |

**结论**：不需要 token 预算限制、不需要 kill switch、不需要 cost tracking。

**.loop/loop-budget.md 修订**：

```markdown
# Deploy · Loop Budget

## 模式：本地模型（无 API 成本）

- 所有 Agent 使用本机模型（vLLM / llama.cpp）
- 无 token 计费 → 无 daily/per_run cap
- 无 API rate limit → 但有 GPU 并发限制（最多 3 个 Agent 同时运行）

## 实际约束

- GPU 内存：port 9070 独占，同一时间只能跑一个推理模型
- 上下文窗口：200K-256K → 超出则持久化到 STATE.md 等文件
- 磁盘 I/O：Agent 读写大量文件时注意

## 上下文持久化策略

一个 Agent session 干不完的任务，通过文件持久化交接：

1. 当前 Agent 写入 STATE.md / task_list.md / run-log
2. 新 Agent 启动时读取这些文件，知道之前的工作
3. 不需要限制单轮 token 数——干不完就存下来，下一轮继续

## 并行设计

多 Agent 并行工作模式（L2+）：

| Agent 角色 | 职责 | 隔离方式 |
|-----------|------|---------|
| Implementer | 按 triage 结果执行修复 | git worktree |
| Reviewer | 独立验证修复质量 | 独立 session |
| Tester | 运行测试，验证正确性 | 独立 session |

并行调度：
- 每个 Agent 是独立的 `grok -p` / `claude -p` 进程
- 通过 git worktree 隔离文件系统
- 通过 STATE.md 协调任务分配
- GPU 内存共享（都走同一个 vLLM 端口）
- **并发上限：3 个 Agent 同时运行**（超过则排队等待空槽）

## Run Log

- 每次运行 append 到 loop-run-log.md
- 记录：时间、任务数、结果、duration
- 不记录 token cost（无此概念）
```

## 九、风险与约束

| 风险 | 影响 | 缓解 |
|------|------|------|
| Runner 不在线 | Workflow 排队 | systemd service + Restart=on-failure |
| Agent 超时 | task_list 不更新 | wrapper 脚本 5min timeout |
| 模型就绪检查失败 | Agent 跳过本轮，通知用户 | 自动尝试 start，失败则 escalation |
| 资源竞争 | 多个 Agent 同时占用 GPU | 编排层 semaphore max=3 |
| Runner 安全 | 恶意 workflow 在本机执行 | 只注册 trusted repo |
| `gh` 认证失效 | 无法读 Issue | workflow 用 GITHUB_TOKEN（Actions 注入），不依赖本机 |

---

## 十、文件变更清单

| 文件 | 操作 | 说明 |
|------|------|------|
| `.github/workflows/daily-triage.yml` | 修改 | `runs-on: self-hosted`，wrapper 脚本 |
| `scripts/gather-tasks.sh` | 删除 | 被 Agent 替代 |
| `scripts/comment-new-issues.sh` | 删除 | 被 Agent 替代 |
| `scripts/loop-agent-run.sh` | 新建 | Agent 启动 wrapper |
| `scripts/model-ready-check.sh` | 新建 | 模型就绪检查 |
| `.loop/skills/triage.mds` | 新建 | 统一 triage skill（替换 watchdog-triage.mds） |
| `.loop/skills/watchdog-triage.mds` | 删除 | 被 triage.mds 替代 |
| `scripts/model-ready-check.sh` | 新建 | 模型就绪检查 + 自动恢复（复用 health_check.py） |
| `.loop/loop-budget.md` | 修订 | 去掉 token 预算，改为本地模型模式 |
| `.loop/escalations.md` | 新建 | Escalation 记录（append-only markdown，替代外部通知） |
| `.loop/LOOP.md` | 修改 | 新架构描述 |
| `.scratch/loop-architecture.d2` | 修改 | 新架构图 |
| `~/.github-runner/deploy/` | 新建 | Self-hosted runner |
| `~/.config/systemd/user/gh-runner-deploy.service` | 新建 | Runner systemd 服务 |

---

## 附录：Loop Engineering 关键引用

> "GitHub Actions 本身不包含 AI Agent——它只是一个运行 shell 脚本的环境。你需要自己把 Agent 接进来。"
> — `lessons/0004-how-loops-actually-run.html`

> "接线方式：Codex CLI / repository_dispatch + self-hosted runner / 自定义脚本"
> — `examples/github-actions/README.md`

> "Loop 不是写 prompt，而是设计控制系统——调度器触发 → 读状态 → Skill 编排 → Sub-agent 执行 → 验证门控 → 人类升级。"
> — `blueprint.md`

> "Start report-only. Add action only when triage quality is consistently good."
> — `patterns/daily-triage.md`
