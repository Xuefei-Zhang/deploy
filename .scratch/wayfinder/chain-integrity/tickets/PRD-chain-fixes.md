# 链路完整性修复 — 错误分析与 TODO

> **生成时间**: 2026-07-21 16:00
> **上下文**: Grok Build Agent 于 2026-07-20 执行「链路完整性」任务（Line A + Line B），在 Line A 阶段终止。次日发现 proxy 全线 404，本会话（Claude Code）诊断并临时回退。本 PRD 用于让 Grok Build 继续完成 Line A。

---

## 一、Grok 为什么失败了？

**直接原因**: API rate limit → 无法 auto-compact → 上下文溢出 → 会话终止。

**时间线**:

```
00:00  Grok Build 开始执行链路完整性任务
00:01  提交 commit 773a272 — Line B 全部完成（T03-T07）
       之后继续 Line A（T01-T02）
00:xx  Grok 修改了 proxy 配置模板（anthropic/ 前缀），未提交
01:xx  触发了 "hit your team API rate limit"
       因为 rate limit，无法调用 Anthropic API 进行 auto-compact
       上下文持续膨胀直至溢出
       会话终止
```

**根本原因**:

1. **Rate limit 是连锁故障的起点**。Grok Build 在并行执行 Line B 的 sub-agent 开发和 Line A 的 proxy 修复时，并发请求触发了 Anthropic team API 的速率限制。

2. **无 auto-compact 意味着无退路**。一旦 rate limit 触发，Claude 无法请求 compact，上下文只能增长。对于需要大量代码读写和调试的 Line A 任务（反复修改配置文件 + 查看日志），上下文增长更快。

3. **Line A 的修改发生在 rate limit 之前**，所以 Grok 确实完成了诊断和修复尝试，但因为会话终止，改动停留在 untracked 状态，没有 commit。

---

## 二、为什么现在调用不了 Grok（以及其他 Agent）？

**现象**: 所有通过 LiteLLM proxy（15721）的请求返回 404：

```
litellm.NotFoundError: AnthropicException - {"detail":"Not Found"}
Received Model Group=Qwen3.6-27B-FP8
```

**根因**: Grok 修改了 `litellm-proxy-config.template.yaml`，将 `openai/` 前缀改为 `anthropic/`，但 **没有同步修改 `api_base`**。

**URL 错误链路**:

```
anthropic/ 前缀 + api_base: http://localhost:9070/v1
→ LiteLLM append /v1/messages
→ 实际请求: http://localhost:9070/v1/v1/messages
→ vLLM 返回: {"detail":"Not Found"}
```

**影响范围**:

- 所有通过 proxy 路由的请求全部 404
- 包括 Claude Code、Grok Build、Codex、OMP 等所有依赖该链路的 Agent
- vLLM 本身正常（直接请求 `/v1/chat/completions` 和 `/v1/messages` 都返回 200）

**为什么早上才发现**:

1. Grok 在 00:01 修改了 template 文件（untracked）
2. 今天早上 11:09，deploy 脚本或 `start-litellm.sh` 基于修改后的 template 重新生成了 `litellm-proxy-config.yaml`
3. Proxy 重启加载了有 bug 的 config
4. 所有 Agent 首次发起请求时才发现 404

---

## 三、Grok 改动了什么？

### 3.1 已提交（commit `773a272`）— 无问题

这些是 **Line B** 的完整交付，不需要修复：

| 文件 | 作用 |
|------|------|
| `e2e_streaming/__init__.py` | 包入口 |
| `e2e_streaming/config.py` | 配置（端口、密钥、超时） |
| `e2e_streaming/sse.py` | SSE 解析（Anthropic + OpenAI） |
| `e2e_streaming/__main__.py` | CLI 入口 |
| `e2e_streaming/tests/test_openai.py` | OpenAI API 4 个测试 |
| `e2e_streaming/tests/test_anthropic.py` | Anthropic API 4 个测试 |
| `e2e_streaming/tests/test_multi_agent.py` | Agent CLI 测试 |
| `e2e_streaming/tests/test_scenarios.py` | 场景测试 |
| `.github/workflows/chain-test.yml` | CI workflow |
| `.scratch/wayfinder/chain-integrity/MAP.md` | 决策记录 |
| `.scratch/wayfinder/chain-integrity/reports/T03-review.md` | Code review 报告 |

### 3.2 未提交 — 有 bug

这些是 **Line A** 的半成品，导致链路断裂：

#### A. `proxy-switch/litellm-proxy-config.template.yaml`

```diff
 # 第 7 行
-#   2. claude-*         → Anthropic 格式转换
+#   2. claude-*         → Anthropic API 直连 vLLM（vLLM 0.21.0 原生支持）
+#
+# IMPORTANT: Uses `anthropic/` prefix (not `openai/`) because vLLM 0.21.0
+# natively supports the Anthropic Messages API. Using `openai/` forces
+# LiteLLM to convert OpenAI→Anthropic format, which emits duplicate
+# `message_start` SSE events that break the Anthropic SDK (used by
+# Claude Code), causing silent stream termination in tool_use scenarios.

 # 第 15 行（以及第 24、33 行）
-      model: openai/__CURRENT_MODEL__
+      model: anthropic/__CURRENT_MODEL__
```

**意图**: 正确。用 `anthropic/` 前缀绕过 LiteLLM 的格式转换层，消除重复 `message_start` SSE 事件。

**Bug**: 只改了 `model` 前缀，没改 `api_base`。

#### B. `proxy-switch/litellm-proxy-config.yaml`（由模板重新生成）

同样的 `anthropic/` 前缀被应用到生成的 config 中。今天早上 11:09 由 `start-litellm.sh` 或 `litellm-register.sh` 基于修改后的 template 重新生成。

#### C. `.github/workflows/`（Workflow 重命名）

```
e2e-test.yml  →  e2e-test.yml.disabled
proxy-ci.yml  →  proxy-ci.yml.disabled
```

这是 Grok 在 T07 决策中提到的 "防止干扰"，不是 bug。

#### D. `tickets/` 目录（untracked，已丢失）

应该是 T01（诊断报告）和 T02（修复方案）的详细内容。

---

## 四、Grok Build 继续开发的 TODO

### P0 — 修复 proxy 配置（必须立即做）

**任务**: 将 `anthropic/` 前缀修复应用到 template 和生成脚本。

```yaml
# proxy-switch/litellm-proxy-config.template.yaml
# 所有三个 model_list 条目都需要同时改 model 和 api_base：

  - model_name: 'Qwen3.6-27B-FP8'
    litellm_params:
      model: anthropic/__CURRENT_MODEL__              # ✓ Grok 已做
      api_base: http://localhost:{{BACKEND_PORT}}     # ✗ 需要去掉 /v1
      ...

  - model_name: 'claude-*'
    litellm_params:
      model: anthropic/__CURRENT_MODEL__              # ✓ Grok 已做
      api_base: http://localhost:{{BACKEND_PORT}}     # ✗ 需要去掉 /v1
      ...

  - model_name: '*'
    litellm_params:
      model: anthropic/__CURRENT_MODEL__              # ✓ Grok 已做
      api_base: http://localhost:{{BACKEND_PORT}}     # ✗ 需要去掉 /v1
      ...
```

**关键约束**:

- `anthropic/` 前缀 + `api_base` 不能以 `/v1` 结尾
- LiteLLM 的 anthropic handler 会 append `/v1/messages`
- `openai/` 前缀 + `api_base` 以 `/v1` 结尾（append `/chat/completions`）
- 修改后需要重新生成 config 并重启 proxy 才能生效
- 验证命令：`curl -s -H "Authorization: Bearer sk-litellm-proxy" http://localhost:15721/v1/chat/completions ...`

**同步修改**: 无。`generate-litellm-config.py` 只做 `__CURRENT_MODEL__` 和 `{{BACKEND_PORT}}` 的占位符替换，不涉及前缀逻辑。修改 template 后，下次生成 config 会自动应用。`litellm-register.sh` 也不包含前缀硬编码。

### P1 — 验证重复 `message_start` 是否消除

**背景**: AGENTS.md 记录了回归历史 — "All Green but Broken"（2026-07-20, commit dd8738c），根因是 Anthropic SDK 收到重复 `message_start` SSE 事件。

**验证步骤**:

1. 使用 Claude Code 执行一个需要 tool_use 的任务
2. 确认流不会静默终止
3. 可以临时在 `/tmp/litellm-advanced.log` 中查看是否有 `message_start` 重复

**自动化验证（推荐）**:

在 `e2e_streaming/tests/test_anthropic.py` 中新增一个断言：SSE 事件流中 `message_start` 类型只出现一次。

```python
# 在 parse_anthropic_sse 后的分析中添加：
assert events.count(lambda e: e.get('type') == 'message_start') == 1, \
    "Duplicate message_start events detected"
```

### P2 — Workflow 处理

**需要决策**: 旧的 CI workflow 是否需要恢复。

- `e2e-test.yml` — 部署生命周期测试（需要 self-hosted runner + GPU）
- `proxy-ci.yml` — proxy unit 测试 + smoke 测试
- `chain-test.yml` — Grok 新建的轻量级链路测试

选项：
- A) 保留 `.disabled` 作为备份
- B) 恢复共存（三个 workflow 并存，各有不同触发条件）
- C) 删除旧的（如果新的完全覆盖）

**建议**: 选 B，因为三个 workflow 触发路径和用途不同，不会冲突。

### P3 — 票据重建

**已丢失**: `.scratch/wayfinder/chain-integrity/tickets/` 目录

**需要重建**:

| 文件 | 内容 |
|------|------|
| `T01-diagnosis.md` | Claude Code streaming 断流的诊断过程与根因 |
| `T02-fix.md` | 修复方案：从 `openai/` 到 `anthropic/` 的迁移计划 |

Line B 的票据（T03-T07）不需要重建，因为代码已提交。

### P4 — 文档更新

- [ ] `AGENTS.md` — 记录 `anthropic/` 前缀的使用约束（api_base 不能带 `/v1`）
- [ ] `AGENTS.md` — 更新 "Proxy Lifecycle" 回归历史，新增本次 `anthropic/` 前缀修复

---

## 五、当前状态（Grok 接手时）

| 组件 | 状态 |
|------|------|
| vLLM (9070) | ✓ 运行中，Qwen3.6-27B-FP8 |
| LiteLLM proxy (15721) | ✓ 运行中，**使用 `openai/` 前缀**（Claude Code 临时回退） |
| `litellm-proxy-config.template.yaml` | HEAD 版本（`openai/`，**不是** Grok 的 `anthropic/`） |
| `litellm-proxy-config.yaml` | 由 template 生成（`openai/`） |
| 工作区 | 干净（`git status` 无改动） |
| `e2e_streaming/` 包 | ✓ 完整，所有测试文件在位 |
| CI workflows | `chain-test.yml`（新）+ `e2e-test.yml` + `proxy-ci.yml`（全部存在） |

**重要**: 当前 proxy 使用 `openai/` 前缀是**临时回退**，保证链路可用。这意味着重复 `message_start` 的问题仍然存在（Claude Code 的 tool_use 场景仍可能断流）。你需要应用 `anthropic/` 修复（P0）来彻底解决问题。
