# Qwen3.6-27B-FP8 vs Qwen3.8-27B-FP8 性能对比分析

**日期**: 2026-08-26
**硬件**: RTX PRO 6000 (Blackwell sm_120) | vLLM 0.21.0 | TRITON_ATTN | FP8

## 结论（一句话）

**GPU 引擎速度两者完全相同（~50.8 tok/s）。Qwen3.8 体感慢 100% 是因为它的
chat template 默认开启 xhigh 强度 extended thinking，thinking tokens 在
第一个可见 token 之前（甚至吃掉全部 max_tokens 预算）被消耗掉。**

## 原始基准数据（thinking 默认开启状态）

| 生成量 | Qwen3.6 TTFT | Qwen3.6 速度 | Qwen3.8 TTFT | Qwen3.8 端到端速度 |
|--------|-------------|-------------|-------------|------------------|
| 64 tok | 0.032s | 50.55 tok/s | 0.050s | 18.59 tok/s |
| 256 tok | 0.031s | 50.88 tok/s | 0.050s | 21.36 tok/s |
| 1024 tok | 0.043s | 50.87 tok/s | 0.068s | 22.39 tok/s |
| 2048 tok | 0.044s | 50.81 tok/s | 0.050s | 16.92 tok/s |
| 4096 tok | 0.050s | 50.70 tok/s | 0.056s | 44.24 tok/s |

（Qwen3.8 的 TTFT 列是首个 thinking token，不是首个可见 token）

## 决定性证据：thinking 开关消融实验

同一 prompt（134 token 长写作任务），同一 max_tokens=1024：

| 配置 | 首个可见 token | thinking tokens | 可见 tokens | 端到端速度 |
|------|---------------|----------------|------------|-----------|
| 默认 (xhigh thinking) | **20.96s**（另一轮为 0，全部预算被吞） | 1062 | 0~985 | ~0-22 tok/s |
| `reasoning_effort: low` | 5.68s | 286 | 737 | 36.5 tok/s |
| `enable_thinking: false` | **0.05s** | 0 | 1024 | **50.8 tok/s** |

关闭 thinking 后 Qwen3.8 速度 **50.8 tok/s**，与 Qwen3.6 的 50.87 tok/s
无差异。引擎日志（loggers.py）也证实两模型引擎层速度均为 ~50.7 tok/s。

## 根因分析

### 1. Chat template 差异（核心）

| | Qwen3.6 | Qwen3.8 |
|--|---------|---------|
| template | `qwen3.6-enhanced.jinja` | 模型自带 `chat_template.jinja` |
| thinking | **默认关闭** | **默认开启，`reasoning_effort` 默认 `xhigh`** |
| 关闭方式 | 无需关闭 | `chat_template_kwargs: {enable_thinking: false}` |

Qwen3.8 template 关键逻辑（第 46-56 行）：

```jinja
{%- if enable_thinking is undefined or enable_thinking is true %}
    {%- set resolved_reasoning_effort = reasoning_effort|default('xhigh') %}
    ...
    'Reasoning effort is set to xhigh. Please think carefully through the task...'
```

`enable_thinking` 未传时 = 开启，且推理强度默认 `xhigh`。

### 2. 启动参数差异

| 参数 | Qwen3.6 (vllm-prod) | Qwen3.8 (qwen38-fp8-prod) |
|------|---------------------|---------------------------|
| `--reasoning-parser` | 无 | `qwen3` |
| `--gpu-memory-utilization` | 0.7 | 0.85 |
| chat template | 独立 enhanced 模板 | 模型目录自带 |

`--reasoning-parser qwen3` 让 vLLM 把 thinking 拆到独立的 `delta.reasoning`
字段（而非混入 content），所以客户端能看到 thinking 内容但流式 UI 可能
只显示 content → 表现为"一分多钟没有 token"。

### 3. 模型架构：完全相同

两者 config.json 唯一差异是 `transformers_version`（4.57.1 vs 5.8.0.dev0），
架构均为 `Qwen3_5ForConditionalGeneration`，hidden_size / 层数 / 头数完全一致。
不存在"新模型算得慢"的硬件层面原因。

## 重要副作用：thinking 吞噬 max_tokens 预算

`max_tokens` 计入 thinking tokens。默认 xhigh 下，一次简单中文写作任务
就产生 1000+ thinking tokens。如果客户端设置的 max_tokens 较小（如 512），
**回答可能一个字都出不来**（实测 Run 3：completion=512，可见 tokens=0）。

另外注意：Qwen3.8 的 template **不识别 `/no_think` 提示词**（实测无效，
模型甚至把 `/no_think` 当作普通文本理解），只能走 `chat_template_kwargs`。

## 建议

1. **客户端层面**：通过 LiteLLM 代理透传 `chat_template_kwargs: {enable_thinking: false}`
   （或按场景用 `reasoning_effort: low`），即可恢复 50 tok/s + 50ms TTFT。
2. **服务层面（可选）**：如果希望本机默认快速响应，可以在
   `qwen38-fp8-prod` 的部署 YAML 里换用关闭 thinking 的 template，
   或者接受 xhigh 为默认（更高质量，但慢 + 费 token）。
3. **token 预算**：thinking 开启时，给 agent 类客户端的 max_tokens
   上限要预留 thinking 开销（建议 >= 4096，或按 xhigh 经验值 1024+ 留余量）。
4. **计费/统计**：`completion_tokens` 包含 thinking tokens，
   成本统计需按此口径。

## 文件索引

| 文件 | 内容 |
|------|------|
| `qwen36_fp8_benchmark.json` | Qwen3.6 基准数据 |
| `qwen38_fp8_benchmark.json` | Qwen3.8 基准数据（thinking 开启态） |
| `qwen36_fp8_metrics_full.txt` / `qwen36_fp8_metrics_post.txt` | Qwen3.6 Prometheus 快照 |
| `qwen38_fp8_metrics_full.txt` | Qwen3.8 Prometheus 快照（pre） |
