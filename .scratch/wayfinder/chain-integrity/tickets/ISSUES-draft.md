# 链路修复 Issue 拆分草案

> **生成时间**: 2026-07-21
> **基于**: OMP PRD (`PRD-chain-fixes.md`) + Wayfinder MAP + T01/T02 原始范围
> **状态**: 待 review

---

## Issue-1: 将 LiteLLM proxy 后端前缀从 `openai/` 迁移到 `anthropic/`

**优先级**: P0 — 阻塞性
**阻塞关系**: 无前置依赖
**被阻塞**: Issue-2, Issue-3

### 背景

当前 proxy 使用 `openai/` 前缀路由所有请求。当 Agent 通过 Anthropic API 格式发送请求时，LiteLLM 执行 OpenAI→Anthropic 格式转换，会在 SSE 流中产生重复的 `message_start` 事件，导致 Anthropic SDK（Claude Code 使用）静默终止流 — 尤其在 tool_use 场景下约 50% 概率断流。

vLLM 0.21.0 原生支持 Anthropic Messages API（`/v1/messages`），可以直接用 `anthropic/` 前缀绕过 LiteLLM 的格式转换层。

### 根因分析（来自 OMP 诊断）

```
openai/ 前缀 → LiteLLM 转换 OpenAI→Anthropic → 重复 message_start → SDK 断流
anthropic/ 前缀 → 直连 vLLM 的 /v1/messages → 无转换 → 无重复事件
```

上次 Grok 尝试修改时只改了 `model` 前缀，没改 `api_base`，导致 URL 变成 `/v1/v1/messages` → 404 全链路中断。

### 具体改动

**文件**: `proxy-switch/litellm-proxy-config.template.yaml`

所有三个 `model_list` 条目同时修改两处：

```yaml
# 改前
      model: openai/__CURRENT_MODEL__
      api_base: http://localhost:{{BACKEND_PORT}}/v1

# 改后
      model: anthropic/__CURRENT_MODEL__
      api_base: http://localhost:{{BACKEND_PORT}}
```

**关键约束**:
- `anthropic/` 前缀 + `api_base` 不能以 `/v1` 结尾（LiteLLM 的 anthropic handler 会自动 append `/v1/messages`）
- `openai/` 前缀 + `api_base` 以 `/v1` 结尾（append `/chat/completions`）
- 三个 route 都需修改：`Qwen3.6-27B-FP8`、`claude-*`、`*`

**不需要修改的文件**:
- `generate-litellm-config.py` — 只做占位符替换，不涉及前缀逻辑
- `litellm-register.sh` — 不包含前缀硬编码

### 验证步骤

1. 修改 template 后，重新生成 config（`litellm-register.sh` 或手动运行 generate 脚本）
2. 重启 proxy
3. 验证 Anthropic API 通路：
   ```bash
   curl -s -H "Authorization: Bearer sk-litellm-proxy" \
     http://localhost:15721/v1/messages \
     -d '{"model":"claude-sonnet-4-0","max_tokens":10,"messages":[{"role":"user","content":"hi"}]}'
   ```
4. 验证 OpenAI API 通路（通过 proxy 转发）：
   ```bash
   curl -s -H "Authorization: Bearer sk-litellm-proxy" \
     http://localhost:15721/v1/chat/completions \
     -d '{"model":"Qwen3.6-27B-FP8","max_tokens":10,"messages":[{"role":"user","content":"hi"}]}'
   ```
5. 验证路由正确性（`verify_routing` 模式）：发送一个 `chat/completions` 请求，确认响应来自正确模型

### 回滚方案

如果修改后链路不通，立即恢复 `openai/` 前缀 + `/v1` 后缀：
```bash
# 恢复 template 为 HEAD 版本
git checkout HEAD -- proxy-switch/litellm-proxy-config.template.yaml
# 重新生成 config 并重启 proxy
```

### 风险

- **高风险操作**: 修改 proxy 配置影响所有 Agent（Claude Code、Grok、Codex、OMP）
- **必须在修改前确认**: 当前 proxy 正常运行（`curl http://localhost:15721/health`）
- **修改后必须立即验证**: 不能留下未验证的改动

---

## Issue-2: 验证重复 `message_start` 消除 + Claude Code tool_use 断流修复

**优先级**: P0 — 阻塞性
**阻塞关系**: 依赖 Issue-1 完成
**被阻塞**: Issue-4

### 目标

确认 `anthropic/` 前缀迁移后，Claude Code 在本机 loopback 路径上执行 tool_use 任务时不再断流。

### 手动验证

1. 使用 Claude Code 执行一个需要 tool_use 的任务（例如：读取文件 + 运行命令）
2. 执行 5 轮 tool_use 循环，确认流不终止
3. 检查 `/tmp/litellm-advanced.log` 确认无重复 `message_start` 事件

### 自动化验证（新增测试断言）

**文件**: `e2e_streaming/tests/test_anthropic.py`

在现有 `tool_call_loop` 测试中新增 SSE 事件完整性断言：

```python
# 断言：message_start 类型在完整 SSE 流中只出现一次
message_start_count = sum(1 for e in events if e.get('type') == 'message_start')
assert message_start_count == 1, \
    f"Expected 1 message_start, got {message_start_count} — duplicate events may break SDK"
```

同时在 `sse.py` 的 `parse_anthropic_sse()` 返回结果中暴露事件类型统计，方便下游测试断言。

### 验收标准

- [ ] `python3 -m e2e_streaming` 中 Anthropic 测试全部通过
- [ ] `message_start` 重复断言通过
- [ ] 手动 Claude Code tool_use 测试：5 轮循环不中断

---

## Issue-3: 恢复 CI workflow 并验证 chain-test.yml

**优先级**: P1
**阻塞关系**: 无前置依赖（可与 Issue-1/2 并行）
**被阻塞**: 无

### 背景

当前有三个 workflow 文件：
- `e2e-test.yml` — 部署生命周期测试（需要 self-hosted runner + GPU），已被 `.disabled`
- `proxy-ci.yml` — proxy unit 测试 + smoke 测试，已被 `.disabled`
- `chain-test.yml` — 新建的轻量级链路测试（Grok Line B 产出）

### 决策选项

| 选项 | 操作 | 理由 |
|------|------|------|
| A | 保留 `.disabled` 备份 | 最保守，需要时手动恢复 |
| B | 恢复共存 | 三个 workflow 触发路径不同，不会冲突 |
| C | 删除旧的 | 如果 chain-test.yml 完全覆盖 |

**推荐**: B — 恢复 `e2e-test.yml` 和 `proxy-ci.yml`，与 `chain-test.yml` 共存。三个 workflow 职责不同：
- `e2e-test.yml`: 部署后验证（手动触发或部署 workflow 调用）
- `proxy-ci.yml`: proxy 代码变更时自动触发
- `chain-test.yml`: 链路测试，轻量级，假设服务已运行

### 具体操作

1. 恢复文件名：
   ```bash
   mv .github/workflows/e2e-test.yml.disabled .github/workflows/e2e-test.yml
   mv .github/workflows/proxy-ci.yml.disabled .github/workflows/proxy-ci.yml
   ```
2. 检查 `chain-test.yml` 的触发条件是否与恢复的 workflow 冲突
3. 如有冲突，调整触发条件（例如加 `paths:` 过滤）

---

## Issue-4: 重建 Line A 票据 + 更新文档

**优先级**: P2
**阻塞关系**: 依赖 Issue-1, Issue-2 完成
**被阻塞**: 无

### 需要重建的文件

| 文件 | 内容 |
|------|------|
| `tickets/T01-diagnosis.md` | Claude Code streaming 断流的诊断过程与根因分析 |
| `tickets/T02-fix.md` | `anthropic/` 前缀迁移的完整修复方案 |

### 文档更新

**`AGENTS.md` — Proxy Lifecycle 部分**:

新增回归记录：

```markdown
### Regression: anthropic/ 前缀迁移不完整 (2026-07-20)

**现象**: 所有通过 proxy 的请求返回 404
**根因**: `model` 前缀从 `openai/` 改为 `anthropic/`，但 `api_base` 仍保留 `/v1` 后缀，
导致 LiteLLM 拼接出 `/v1/v1/messages` → vLLM 返回 Not Found
**修复**: `api_base` 从 `http://localhost:{{BACKEND_PORT}}/v1` 改为 `http://localhost:{{BACKEND_PORT}}`
**规则**: `anthropic/` 前缀与 `api_base` 必须配对修改 — api_base 不能以 `/v1` 结尾
```

**`AGENTS.md` — Critical Constraints**:

新增约束：

```markdown
### 9. LiteLLM proxy 前缀约束

`anthropic/` 前缀要求 `api_base` 不能以 `/v1` 结尾。修改 proxy 配置时必须同时修改
`model` 前缀和 `api_base`，否则会导致全链路 404。
```

### MAP.md 更新

更新 `.scratch/wayfinder/chain-integrity/MAP.md`：
- 在 Decisions so far 中补充 T01/T02 的决策记录
- 标记 Line A 完成

---

## 执行顺序

```
Issue-1 (迁移 anthropic/ 前缀) ──▶ Issue-2 (验证断流修复) ──▶ Issue-4 (文档)
                                                         │
Issue-3 (CI workflow) ──────────────────────────────────┘ (并行)
```

**总工作量估计**:
- Issue-1: 15 分钟（改 1 个文件 + 验证）
- Issue-2: 20 分钟（加断言 + 跑测试 + 手动验证）
- Issue-3: 10 分钟（恢复文件 + 检查冲突）
- Issue-4: 15 分钟（写文档 + 更新 MAP）
