# The Sandwich Bottleneck — Domain Model

**Date:** 2026-06-26
**Context:** Architecture grilling session — vLLM concurrency analysis

## The Structure

```
┌──────────────────────────────────────────────────────────────┐
│                    LAYER 1: AGENT LAYER                      │
│  Claude Code  |  Codex  |  Browser Sidebar  |  Open Code     │
│  🔴 High concurrency  |  🔴 Uncontrollable  |  🔴 Long CTX   │
└──────────────────────┬───────────────────────────────────────┘
                       │ 10 concurrent requests
                       ▼
┌──────────────────────────────────────────────────────────────┐
│                   LAYER 2: VLLM MIDDLEWARE                    │
│  max-num-seqs: 4         ← 🟡 Hard concurrency ceiling       │
│  gpu-memory-util: 0.75   ← 🟡 Severe KV cache cap            │
│  partitioned-batches: 1  ← 🟡 Single prefill slot            │
│  batch-tokens: 8392      ← 🟡 6 chunks for 50K prompts       │
└──────────────────────┬───────────────────────────────────────┘
                       │ serialized through narrow pipe
                       ▼
┌──────────────────────────────────────────────────────────────┐
│                    LAYER 3: GPU H/W                          │
│  Blackwell RTX PRO 6000  |  96GB  |  SM_120                 │
│  ✨ Should handle this easily                                │
└──────────────────────────────────────────────────────────────┘
```

## The Symptom

GPU at "100% utilization" but slow token output — because the 100% is
**memory kernel churn from KV eviction/recompute**, not compute-bound
throughput.

## The Diagnosis

The middle layer is the bottleneck. Reducing it to two interventions:

### Upstream: Queue/Shape the Input
- Add request buffering in cc-switch-proxy
- Priority routing (Claude Code > Codex > Sidebar)
- Backpressure so agents self-regulate

### Internal: Widen the Pipe
- `max-num-seqs 4 → 8` (wider concurrency)
- `max-num-partitioned-batches 1 → 2` (dual pipeline)
- `gpu-memory-utilization 0.75 → 0.85` (more KV per agent)
- `max-num-batched-tokens 8392 → 16384` (half the prefill latency)

## The Theory

The "cliff-drop" at ~5 agents is a **phase transition**, not a gradient.

Below `max-num-seqs`, requests get GPU time. Above it, they queue.
At 4 seqs + 5 agents = 60% of requests queue → cliff.

The fix is to push the cliff higher (8 seqs) so 10 agents → 20% queue.
