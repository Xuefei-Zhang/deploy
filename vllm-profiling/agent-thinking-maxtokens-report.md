# Agent × 本地 Qwen 后端：thinking 可见性 + max_tokens 摸底报告

**日期**: 2026-08-26
**方法**: 透明捕获代理（`capture-proxy.py`，15799→15721 代理路径 / 15798→9070 直连路径）
逐个 agent 实测真实请求的 model / max_tokens / SSE 字段，再交叉验证协议层字段名。

---

## 1. 后端实际状态（先澄清一个混淆点）

9070 上跑的进程：

```
vllm serve /home/xuefeiz2/models/Qwen3.8-27B-FP8 \
  --served-model-name Qwen3.6-27B-FP8   ← 固定别名
  --reasoning-parser qwen3 \
  --max-model-len 262144 --gpu-memory-utilization 0.85 \
  --attention-backend TRITON_ATTN
```

**权重是 Qwen3.8-27B-FP8，但 API 名称（served-model-name）被固定为
`Qwen3.6-27B-FP8`**，因为这是所有 agent 历史配置里用的请求名，改了会断所有客户端。
所以：所有 agent 请求 "Qwen3.6-27B-FP8" 时，实际跑的都是 Qwen3.8。
`/v1/models` 显示 3.6 名称不代表后端是 3.6。

---

## 2. 核心发现：thinking 为什么"有的 agent 有、有的没有"

### 2.1 协议层根因 —— 字段名不匹配

vLLM 的 OpenAI 兼容端点（9070 直连）输出的 reasoning 字段名是**非标准的
`reasoning`**；OpenAI 生态标准是 **`reasoning_content`**。

实测对比（同一模型、同一请求）：

```
直连 9070  (vLLM 原生):
  "delta":{"reasoning":"用户"}

经 15721 (LiteLLM 归一化):
  "delta":{"reasoning_content":"用户","thinking_blocks":[{"type":"thinking",...}]}
```

LiteLLM 的转换层把 `reasoning` → `reasoning_content`（并合成 `thinking_blocks`）。
**凡是只认标准 `reasoning_content` 的客户端，直连 9070 就拿不到 thinking，
走代理就拿得到。** 这不是 thinking 没生效（模型确实在想，reasoning_tokens
在 usage 里），是客户端字段名对不上导致丢弃。

### 2.2 各端点 thinking 可见性

| 链路 | thinking 字段 | 可见性 |
|------|--------------|--------|
| 9070 OpenAI 端点（直连） | `reasoning`（非标准） | 严格 OpenAI 客户端**丢弃** |
| 15721 OpenAI 端点 | `reasoning_content` + `thinking_blocks` | ✅ 可见 |
| 15721/5577 Anthropic 端点 | 标准 `thinking` block | ✅ 可见 |
| 15721 Responses 端点（Codex 用） | `reasoning_summary` | ✅ 可见 |

### 2.3 附带 bug（已记录，未改）

vLLM 直连发的字段叫 `reasoning`，而 Qwen3.8 chat template 回传历史时读的是
`message.reasoning_content`。走 9070 直连的多轮会话，assistant 的 thinking
在下一轮会被模板当成空 → **历史 thinking 丢失**，影响多轮连贯性。

**2026-08-26 实证**：
- 走代理路径回传 `reasoning_content` 历史 → 多轮记忆保持（"代号蓝鹰" 第二问
  答对），**代理链路下无此问题**。
- 走 9070 直连的客户端理论上会触发丢失，但当前已无 agent 直连 9070
  （aider、OpenCode 均已切代理），无实际影响。

---

## 3. 逐 agent 实测结果

| Agent | 路径 | 请求 max_tokens | thinking 可见 | 备注 |
|-------|------|----------------|--------------|------|
| **Claude Code** | 5577(ccxray)→15721 (Anthropic) | 32000 | ✅ `thinking` block | 全链路正常 |
| **Codex** | 15721 (Responses) | 不发（用默认） | ✅ `reasoning_summary` | 0.149.1 无 `model_max_output_tokens` 配置键 |
| **Grok** | 15721 (OpenAI) | 32768 (`max_tokens`) | ✅ `reasoning_content` | `~/.grok/config.toml` |
| **OMP (Oh My Pi)** | 15721 (OpenAI) | 32000 (`max_completion_tokens`) | ✅ | 原默认模型 ollama/... 慢到 60s 超时，已切代理 |
| **DeepSeek Harness (dsh)** | 15721 (OpenAI) | 32768 | ✅（读 `reasoning_content`） | `~/.dsh/settings.yaml` 已正确 |
| **Jcode（本 agent）** | 15721 (OpenAI) | 由 CLI 控制 | ✅ | `~/.config/jcode/openai-compatible.env` |
| **aider** (`a` alias) | ~~9070 直连~~ → **已改 15721** | 不发 | ~~❌~~ → ✅ | 见 §4.3，顺带修了 gpt-4o 子模型 404 |
| **OpenCode** | ~~9070 直连~~ → **15721 代理** | ~~8192~~ → **32768** | ~~⚠️~~ → ✅ | 2026-08-26 已切代理，实测捕获到 `reasoning_content`+`thinking_blocks`，thinking 可见 |

**OpenCode 注**（2026-08-26 已解决）：原 9070 直连路径下，OpenCode 的 AI SDK
解析 `"reasoning_content"`，与 vLLM 直连发的 `reasoning` 不匹配，thinking 被丢弃。
已把 `baseURL` 切到 `http://127.0.0.1:15721/v1`（key `sk-litellm-proxy`），
并用捕获代理实测：请求走 `/v1/chat/completions`、返回 `reasoning_content` +
`thinking_blocks`、主请求 max_tokens=32768，thinking 确认可见。

**G-Code**：本机未找到对应实体（无二进制、无配置、无 alias、文档无引用）。
llm_agent 目录下最接近的是 `guidance`/`guidellm` 研究目录。如果指的是某个具体
工具，请给个路径或命令名。

---

## 4. 本次改动（全部小改动，不碰 thinking 默认行为）

### 4.1 `~/.config/systemd/user/cc-switch-proxy.service`
`DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS` 16384 → **32768**（已 daemon-reload + restart，
端到端验证通过）。这是 Codex 等"不发 max_tokens"客户端的兜底上限。

### 4.2 OMP：新建 `~/.omp/agent/models.yml` + 改 `config.yml` 默认模型
- 新增 `litellm` provider → `http://127.0.0.1:15721/v1`，
  `maxTokens: 32768`，`reasoningContentField: reasoning_content`
- `modelRoles.default`: `ollama/qwen3.6-27b-code:latest` → `litellm/Qwen3.6-27B-FP8`
  （Ollama 那个 60s 超时不可用）
- 修复了"无 models.yml 时 OMP 不认识任何本地模型"的问题

### 4.3 aider：`~/.zshrc` alias `a`
- 9070 直连 → **15721 代理**（thinking 从丢失变为可见）
- 加 `--weak-model` / `--editor-model` 指本地模型（原来 fallback 到 `gpt-4o`
  → 每次 404 报错）
- `~/.aider.conf.json` 原样保留（用户原设计就是靠 alias 传参，conf 里 model 故意
  用 `_` 前缀禁用）

### 4.4 OpenCode：`~/.config/opencode/opencode.json`
- `limit.output` 8192 → **32768**
- `baseURL` `http://localhost:9070/v1` → **`http://127.0.0.1:15721/v1`**（key
  `sk-litellm-proxy`），2026-08-26 补切：thinking 从丢弃变为可见（见 §3 注）

### 4.5 Codex：`~/.codex/config.toml`
加 `model_context_window = 262144`（消除 "Model metadata not found, defaulting to
fallback" 警告 + 正确上下文预算）。max output 由代理 32768 兜底
（Codex 0.149.1 二进制确认没有 `model_max_output_tokens` 配置键）。

---

## 5. 未改 / 遗留

- **thinking 默认行为未动**（按用户要求）：Qwen3.8 模板默认开 xhigh thinking，
  各 agent 都实际在用 thinking（reasoning_tokens 实测非零）。
- **thinking 吃 max_tokens 预算**的问题仍在（3.8 模板固有行为）：xhigh 思考可消耗
  8k+ token，预算小的客户端（改前 OMP 8192 / OpenCode 8192 / LiteLLM 兜底 16384）
  会出现"想了一堆、正文为 0"。本次通过统一提到 32768 缓解，没有关 thinking。
  **2026-08-26 复现实证**：budget=128 时 `finish_reason=length`，
  `reasoning_tokens=128, text_tokens=0`，可见输出 0 字符（空回答，失败模式坐实）；
  budget=32768 时正常（5518 可见 token + 278 reasoning token）。
- **9070 直连多轮 thinking 丢失**（§2.3）：vLLM 字段名问题。已无 agent 直连 9070
  （aider、OpenCode 均已切代理），此问题不再有实际影响；仅影响未来新加的直连客户端。
- **G-Code**：待用户确认指什么。

## 6. 复测工具

`capture-proxy.py`：透明 HTTP 捕获代理（流式安全），记录每个请求的 path/model/
max_tokens/SSE delta 字段名，日志为 JSONL。用法：

```bash
python3 capture-proxy.py 15799 15721 > capture_15799.jsonl   # 代理路径
python3 capture-proxy.py 15798 9070  > capture_15798.jsonl   # 直连路径
# 把 agent 的 base_url 指到 15799/15798，跑完改回
```
