# ADR: vLLM Concurrency Tuning for Multi-Agent Blackwell

**Date:** 2026-06-26
**Status:** Proposed (corrected — initial draft had wrong KV per-token calculation)
**Context:** System architecture grilling session

## Problem

Single RTX PRO 6000 (96GB Blackwell) serving Qwen3.6-27B-FP8 to 5-10 concurrent Agent
sessions (Claude Code, Codex, browser sidebar, Open Code). Symptoms:

- GPU at 100% utilization but token speeds are slow
- Characteristic cliff-drop: ~3 agents fine, >5 agents dramatically slow
- Previously crashed at `gpu-memory-utilization 0.95`, current config at 0.75

## Current Config (start.sh)

```bash
--gpu-memory-utilization 0.75
--max-num-seqs 4
--max-num-batched-tokens 8392
--kv-cache-dtype fp8
--enable-chunked-prefill
--enable-prefix-caching
--attention-backend TRITON_ATTN
--async-scheduling
--disable-custom-all-reduce
# max-num-partitioned-batches: not set (default: 1)
```

## Model Architecture (Ground Truth from config.json)

Qwen3.6-27B-FP8 — **重度 GQA**: 24 query heads → 4 kv heads

```
num_hidden_layers:    64
hidden_size:           5120
num_attention_heads:   24
num_key_value_heads:   4    ← 极度 GQA
head_dim:              256
```

### KV Cache 计算

```
每层 K: 4 × 256 = 1,024 bytes (FP8)
每层 V: 4 × 256 = 1,024 bytes (FP8)
每 token (64 层): 2,048 × 64 = 131,072 bytes ≈ 0.12MB
```

> ⚠️ 初版错误：用 hidden_size(5120) 代替 kv_proj 输出来计算，少算了 5x。
> 已修正。感谢指正。

## Root Cause Analysis

### 1. KV Cache — 紧巴巴，但不是断崖式 (Corrected)

0.75 配置下：

```
KV 预算: 72GB - 28GB(权重) = ~44GB
总容量: ~360,000 tokens
10 agents → 每 agent ~36,000 tokens (~4.4GB)
```

一个 Claude Code session 通常 20-30K tokens。**单个 agent 够用。**

但问题：**10 个 agent 同时 50K tokens → 需要 ~61GB，但只有 44GB。**
所以是"总量不够分"而非"每个都不够"。

### 2. Structural Bottleneck: max-num-seqs = 4 (UNCHANGED — 这个才是核心)

With 10 agents and 4 sequence slots:
- 4 agents get GPU time
- 6 agents queue — **categorically blocked**
- Shown cliff-drop is this threshold in action

### 3. Partition Starvation

`max-num-partitioned-batches` defaults to 1. During chunked-prefill:
- Large agent prompt enters prefill
- Entire partition batch is consumed
- All other requests blocked until prefill completes

### 4. "100% GPU" Misleading Indicator

Three modes of 100%:
- Prefill / memory stall (many kernels firing, but memory-bound)
- KV cache swap / recompute (model working against itself)
- Scheduler starvation (kernels running but slots full)

Diagnostic: Check `queue_time` in vLLM metrics vs `time_per_output_token`.
If queue_time dominates → scheduling bottleneck, not compute bottleneck.

## Proposed Changes (Priority Order)

### P0 — Immediate

**1. Raise max-num-seqs to 8**
```bash
--max-num-seqs 8
```
Rationale: Doubles the concurrency window. At 4, 60% of agents queue at 10 agents.
At 8, only 20% queue.

**2. Raise max-num-partitioned-batches to 2**
```bash
--max-num-partitioned-batches 2
```
Rationale: Allows one batch to be code-switching (generated tokens) while another
is chunk-prefilling. Without this, P0 item 1 is partially wasted.

### P1 — Next Iteration

**3. Raise gpu-memory-utilization to 0.85 (iterate to 0.9 later)**
```bash
--gpu-memory-utilization 0.85
```
Rationale: 0.75 is "tight but not starving" at 10 agents. Still worth raising:
0.85 grants +9GB KV budget (44→53GB, +20%) while leaving 0.10 safety margin
from crash point.

**Per-agent KV at 0.85 with 10 agents: ~47,000 tokens** (comfortable for most sessions).

**4. Raise max-num-batched-tokens to 16384**
```bash
--max-num-batched-tokens 16384
```
Rationale: 50K prompt → 6 batches at 8392 vs. 3 at 16384. Half the chunks =
half the prefill latency. Since chunked-prefill is enabled, the per-batch
memory budget is the same.

### P2 — Structural (cc-switch-proxy)

**5. Add request queueing to cc-switch-proxy**

Current proxy has no backpressure — all agent requests fire simultaneously.
Add a simple asyncio Queue with maxsize matching max-num-seqs:

- If all slots full → agent request waits in proxy
- Agent gets HTTP 503 or slow response instead of a head-of-line request
- Observable via request_frequency in proxy logs

### P3 — Investigational

**6. Test FLEX_ATTENTION**

TRITON_ATTN is forced because flash-attn compiles on Blackwell.
But flex attention doesn't compile and may be 20% faster per-token on
SM_120 + CUDA 13.2.

## Open Questions

1. **[CRITICAL] What was the actual crash error at 0.95?** Without this,
   raising memory utilization is a guess.

2. **Is all agent traffic routed through cc-switch-proxy, or are some agents
   hitting vLLM directly?** Split brain = inconsistent rate limiting.

3. **Has `--enforce-eager` been removed intentionally?** Old config had it.
   Going from eager → graph mode increases memory pressure by ~30% for the
   same workload. This might explain the crash.

## Corrective Note

初始 ADR（2026-06-26 第一稿）错误地使用了 `hidden_size=5120` 来计算每 token
的 KV cache 大小，导致得出结论："10 个 agents 每 agent 只有 6,471 tokens"。
这是不对的，因为 KV cache 存的是 kv_proj 的输出（GQA：4 个 kv head × 256 head_dim =
1024 bytes/layer），而不是 hidden_size。修正后每 agent 约 36,000 tokens。

这个错误让 ADR 过分强调了"KV cache 饥饿"，低估了"调度窗口过小（max-num-seqs=4）"
才是核心问题的结论——这个核心结论本身是正确的。

## Glossary

- **max-num-seqs:** Maximum concurrent sequences vLLM schedules. Defines the
  "window" of agents that can be active simultaneously.

- **max-num-partitioned-batches:** How many batches can coexist during chunked
  prefill. Low values block all other requests while one request is in
  prefill.

- **max-num-batched-tokens:** Maximum tokens per batch step during chunked
  prefill. Lower = more chunks = slower prefill but less memory per chunk.

- **gpu-memory-utilization:** Fraction of GPU memory vLLM can use (weights +
  KV cache + runtime workspace). 0.75 means 72GB out of 96GB.

- **KV Cache per token:** 由 kv_proj 输出大小决定，不是 hidden_size。
  GQA 模型（query heads >> kv heads）的 KV cache 很小。
