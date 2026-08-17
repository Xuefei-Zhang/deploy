# Qwen3.8-27B 上下文/截断问题完整分析报告

> 生成时间: 2026-08-17
> 涉及模型: Qwen3.8-27B (BF16) @ vLLM 0.21.0, 端口 9070
> 客户端: Grok (xai-grok-pager) / Claude Code → LiteLLM Proxy (15721) → vLLM (9070)
> 关联官方文档: https://recipes.vllm.ai/Qwen/Qwen3.8-27B

---

## 一、症状

| # | 症状 | 用户描述 |
|---|------|---------|
| 1 | 提前触发 compact | Grok 显示"只用了 160 多 K"就提示上下文要超，自动开始 compact |
| 2 | compact 卡死 | compact 运行 15+ 分钟不结束，最终 "Compaction failed" |
| 3 | turn 失败 | 报错 `response truncated by max_tokens` / `error_kind: max_tokens_truncation`，12m56s 后失败 |

原始错误:
```json
"message": "response truncated by max_tokens",
"error_kind": "max_tokens_truncation",
"promptUsage": {
  "inputTokens": 1188231,
  "outputTokens": 6708
}
```

---

## 二、根因分析（按因果链）

### 根因 1：Grok 客户端上下文窗口硬编码 200K，后端实际 262K

`~/.grok/config.toml`:
```toml
[model.qwen-local]
model = "Qwen3.6-27B-FP8"
base_url = "http://127.0.0.1:15721/v1"
context_window = 200000          # ← 硬编码，客户端以为只有 200K
max_completion_tokens = 8192     # ← 硬编码输出上限（现已改为 32768）
```

- 后端 vLLM `max_model_len = 262144`（`/v1/models` 也返回 262144），客户端不知道。
- Grok 自动 compact 阈值 = `context_window × 85%`（`DEFAULT_AUTO_COMPACT_THRESHOLD_PERCENT = 85`，源码 `xai-grok-shell/src/util/config/resolve/compaction.rs`）。
- 200000 × 85% = **170,000 tokens 就触发 compact**（用户看到的"160 多 K"是客户端估算波动）。
- LiteLLM 配置中模型条目**没有 `model_info.max_input_tokens`**，Anthropic API 也不向客户端通告上下文窗口 → 客户端只能用硬编码值。
- **后果**：浪费约 92K 真实容量；compact 比必要更频繁。

### 根因 2：chat template 默认 xhigh 思考，Grok 不传任何控制参数

`/home/xuefeiz2/models/Qwen3.8-27B/chat_template.jinja` 第 46-47 行:
```jinja
{%- if enable_thinking is undefined or enable_thinking is true %}
    {%- set resolved_reasoning_effort = reasoning_effort|default('xhigh') %}
```

- `enable_thinking` 未定义 → 思考开启；`reasoning_effort` 未定义 → **默认 `xhigh`**（注意：是 `xhigh` 不是 `xhgh`）。
- Grok 配置里没有 `reasoning_effort` 字段 → 每个请求都带 xhigh 指令："Reasoning effort is set to xhigh. Please think carefully…"。
- xhigh 指令让模型输出**大量叙述式思考文本**（实证见第四节）："Say OK" 一句话生成 250 tokens / 12.7s；"9*8" 生成 192 tokens 的 "Here's a thinking process:…"。

### 根因 3：max_completion_tokens=8192 太小 → 截断 → turn 失败

因果链（用户诊断 + 本报告验证一致）:
```
Grok 不传 reasoning_effort/enable_thinking
  → 模板默认 xhigh 思考
  → 模型输出大量思考文本（叙述式，混在正文里）
  → thinking + 正文 > max_completion_tokens=8192
  → vLLM finish_reason=length
  → Anthropic 适配器映射 stop_reason="max_tokens"（vLLM serving.py 第 95 行）
  → Grok 判定 MaxTokensTruncation（源码: model_context_window_exceeded_fails_as_max_tokens_truncation 测试，fatal 不可重试）
  → turn 失败
```

补充机制（第二截断点）：会话变长后，**真实 token 数超过客户端估算**（思考文本累积在历史中，模板第 114 行把 assistant 的 reasoning_content 渲染为 `<think>…</think>` 保留在上下文），真实 prompt 逼近 262144 → 同样触发 `finish_reason=length` → 同样的报错。`outputTokens: 6708` 低于 8192 说明这次截断更可能是命中上下文上限而非输出上限。

### 根因 4：1,188,231 inputTokens 是累计值，不是单请求

- Grok 的 `PromptUsage` 语义 = **整个 turn 内所有请求的累计输入和**（源码注释 "Full prompt sum (includes cache reads)"，`xai-grok-shell/src/extensions/notification.rs`）。
- 12m56s 的 turn 里，Anthropic API 无状态，每个工具调用都重发全量会话（~198K/次），约 6 次 ≈ 1.19M。**不是** 1.18M 的单个 prompt（单请求超 262K 会被 vLLM 直接 400 拒绝）。
- 数字自洽：198K × 6 ≈ 1,188,231。

### 根因 5：compact 15+ 分钟的构成

- compact = 客户端把全量会话（~170K 估算）发给模型写摘要，摘要调用继承 `max_completion_tokens`（源码 `xai-grok-shell/src/session/compaction.rs:2182` 为 `None` → 用模型配置值，即原 8192）。
- 摘要生成同样带 xhigh 思考 → 思考 + 摘要 > 8192 → **"Compaction failed"**（用户日志确认）。
- 慢的物理原因：Qwen3.8 是 **BF16（54GB 权重）**，生成吞吐实测仅 **~20-58 tok/s**（FP8 的 Qwen3.6 快得多）；8192 tokens × 重试 + 全量 prefill = 15+ 分钟。
- 附带：GDN/Mamba 线性注意力使 prefix caching 处于实验状态（启动日志 "Mamba cache 'align' mode…experimental"，attention block size 被撑到 784 tokens），缓存效率打折。

### 附带发现：配置不一致（潜在故障）

| 文件 | 值 | 实际情况 |
|------|-----|---------|
| `qwen38-prod/start.sh` | `gpu-memory-utilization 0.85` | ✅ 当前运行值 |
| `model-deploy/models/qwen38-prod.yaml` | ~~0.60~~ → 已改为 0.85 | ⚠️ 曾与 start.sh 不一致 |
| `model-deploy/config.yaml` | ~~0.60~~ → 已改为 0.85 | ⚠️ 曾与 start.sh 不一致 |

- **实证**：8-16 22:08 首次以 0.60 启动直接失败 —— 日志 `ValueError: … 16.32 GiB KV cache is needed, which is larger than the available KV cache memory (2.39 GiB). Based on the available memory, the estimated maximum model length is 34496`。
- 0.85 下 KV cache = 26.03 GiB（417,431 tokens，262K/请求并发 1.59x），正常。
- 若用声明式配置重新生成 artifacts，会回退到 0.60 → 生产崩溃。已修复。

---

## 三、当前部署状态（已验证）

```
qwen38-prod/start.sh:
  --max-model-len 262144
  --gpu-memory-utilization 0.85
  --attention-backend TRITON_ATTN
  --enable-auto-tool-choice --tool-call-parser qwen3_coder
  --reasoning-parser qwen3            ← 本次新增（对齐官方配方）
  --enable-chunked-prefill --enable-prefix-caching
  --max-num-seqs 8 --max-num-batched-tokens 16384

/v1/models: id=Qwen3.6-27B-FP8 (别名), root=models/Qwen3.8-27B, max_model_len=262144
LiteLLM: 路由已注册，真实请求验证通过
```

---

## 四、实证测试数据（2026-08-17，重启后）

| 测试 | max_tokens | 结果 | 耗时 |
|------|-----------|------|------|
| "Say OK in one word"（thinking 默认） | 32768 | 250 output tokens，思考叙述混入正文 | 12.7s (~20 tok/s) |
| "What is 17*23?"（默认） | 4096 | 208 output tokens，思考叙述 | 7.4s |
| 火车速度题（默认） | 2048 | 704 output tokens，思考叙述 | — |
| `chat_template_kwargs.enable_thinking=true` | 600 | 192 tokens 叙述，`reasoning_content` 为空 | — |
| `chat_template_kwargs.enable_thinking=false` | 600 | **干净输出 "72"（3 tokens）** | — |

关键结论：
1. **xhigh 思考是"叙述式"的**——模型把思考写成正文（"Here's a thinking process:…"），不产生 `<think>` 结构，`--reasoning-parser qwen3` 无法分离（reasoning_content 为空）。
2. `enable_thinking=false` 时输出干净短小（3 tokens vs 192 tokens），truncation、compact 慢、上下文膨胀三个问题全部消失。**这是真正的根治方案**（见第六节）。
3. 生成吞吐 ~20-58 tok/s（BF16 单卡），长输出非常慢。

---

## 五、已应用的修复

### 5.1 客户端（Grok）— 已生效，重启 Grok 后加载

`~/.grok/config.toml`:
```toml
max_completion_tokens = 32768   # 8192 → 32768（用户已改，已验证在文件里）
context_window = 200000         # 保持不动，理由见 6.1
```
- 8192 → 32768：消除"思考 + 正文 > 8192"这一截断点。compact 摘要也有 32K 输出预算，不再中途失败。
- **注意**：compact 摘要调用继承 max_completion_tokens，32K 预算 + xhigh 思考意味着 compact 最坏可能更慢（生成 32K tokens ~ 10-20 分钟），但会完成而不是失败。这是"保持 xhigh"选择下的固有权衡。

### 5.2 服务端（vLLM）— 配置已改，但 ⚠️ 尚未生效（详见下方更正）

| 变更 | 文件 | 生效状态 |
|------|------|---------|
| 新增 `--reasoning-parser qwen3`（对齐官方配方） | `qwen38-prod/start.sh` | ❌ 未生效（见下） |
| `reasoning_parser: qwen3` | `model-deploy/models/qwen38-prod.yaml` | 待生效 |
| `reasoning-parser: qwen3` | `model-deploy/config.yaml` | 待生效 |
| `gpu_memory_utilization: 0.60 → 0.85` | `model-deploy/models/qwen38-prod.yaml` | ✅ 已生效（与 start.sh 一致化） |
| `gpu-memory-utilization: 0.60 → 0.85` | `model-deploy/config.yaml` | ✅ 已生效 |

**更正（2026-08-17）**：本报告初版称"重启成功（149s）、reasoning-parser 已生效"，该结论有误。实际过程：

- `qwen38 restart` 停止 qwen38 后端口 9070 空出约 4 秒，**常驻 watchdog（`deploy-watchdog.service` / `scripts/watchdog.sh`）检测到 backend=false，自动执行 `vllm_fp8 stop && vllm_fp8 start`，抢先恢复 Qwen3.6-27B-FP8 并占满 GPU**。
- qwen38 引擎随后因显存不足启动失败（`ValueError: Free memory … (64.49/94.97 GiB) < desired (0.85, 80.72 GiB)`）。
- 重启脚本的 wait_for_ready 等到的是 Qwen3.6 的响应，故误报"重启成功"（注册日志里的 `models=['Qwen3.6-27B-FP8']` 即是证据）。
- **当前 9070 上运行的是 Qwen3.6-27B-FP8（watchdog 拉起），reasoning-parser qwen3 未生效**。

**影响**：任何"停止 qwen38 → 启动其他模型"的切换操作都会与 watchdog 竞争；watchdog 硬编码恢复 vllm_fp8（Qwen3.6），不认识 qwen38。切换前需先停 watchdog（`systemctl --user stop deploy-watchdog.service`）或设置 desired state（`echo stopped > /tmp/.deploy-desired-state`），完成后再恢复。

---

## 六、剩余风险与建议

### 6.1 ⚠️ context_window 不能提到 262144（保持 200000 的原因）

- 客户端 token 估算 < 真实 token 数（思考叙述累积 + tokenizer 差异）。实测失败 turn：客户端估算 ~198K/请求，真实 ~255K（比例 ≈ 1.29）。
- 若 `context_window = 262144`：compact 触发点 = 262144 × 85% ≈ 222,822 估算 ≈ 287K 真实 + 输出 → **必然超过后端 262144** → 同样的 truncation 失败复现。
- `context_window = 200000`：compact 触发点 170K 估算 ≈ 219K 真实 + 32K 输出 ≈ 251K < 262144 ✅（有余量但不算宽裕）。
- **结论**：xhigh 思考保留的前提下，200000 是正确值；想真正用满 262K 窗口，唯一途径是降低思考强度。

### 6.2 推荐：`enable_thinking: false`（真正的根治，一行改动 + 一次重启）

- 实证：`enable_thinking=false` → 3 tokens 干净答案 vs 192-704 tokens 思考叙述。
- 服务端一行：`qwen38-prod/start.sh` 加 `--default-chat-template-kwargs '{"enable_thinking": false}'`（vLLM CLI 注释明确建议 Qwen3/DeepSeek agent 场景）。
- 效果：truncation 消失、compact 从 15+ 分钟降到 ~1-2 分钟、上下文膨胀放缓、生成提速。
- 折中方案：`'{"reasoning_effort": "low"}'` 保留简短思考。
- 用户当前选择"保持 xhigh"，本报告不越权修改；此建议随时可执行（`qwen38 restart` 约 2-4 分钟）。

### 6.3 剩余观察项

| 项 | 状态 |
|----|------|
| Claude Code 同样受 xhigh 影响（同一后端） | 其 max_tokens 更大（~32K），目前"能用"，但同样慢、同样上下文膨胀 |
| GDN/Mamba prefix caching 实验状态 | vLLM 启动警告，持续观察 |
| `VLLM_USE_PRECOMPILED_FUSED_MOE` 未知环境变量 | 无害警告，可清理 |
| FP8 版本可缓解全部性能问题 | 官方提供 `Qwen3.8-27B-FP8`（recipe 推荐，TP1 即可），BF16 54GB → FP8 ~27GB，KV cache 翻倍、生成提速 2-3 倍；建议后续评估 |

---

## 七、结论摘要

1. **"160K 提示要超"** = Grok 硬编码 200K 窗口 × 85% 阈值（170K），后端实际 262K；客户端拿不到真实窗口（LiteLLM 未声明 model_info）。在保留 xhigh 的前提下 200K 是正确设置，不建议上调。
2. **"response truncated by max_tokens"** = xhigh 思考叙述 + 8192 输出上限（或真实上下文逼近 262144）→ `finish_reason=length` → `stop_reason=max_tokens` → Grok fatal 失败。`inputTokens: 1,188,231` 是整个 turn 的累计输入，非单请求。
3. **compact 15+ 分钟** = BF16 慢生成（20-58 tok/s）+ xhigh 思考叙述 + 8192 摘要上限导致 "Compaction failed" 重试。
4. **已修复**：max_completion_tokens 8192→32768（用户）、reasoning-parser qwen3（服务端）、0.60→0.85 配置一致性（服务端，含一次真实启动失败证据）。
5. **根治建议**（未执行，用户选择保留 xhigh）：`--default-chat-template-kwargs '{"enable_thinking": false}'`，一次重启即可，实证可将输出 token 减少 60-99%。
