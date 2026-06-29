# Qwopus3.6-27B-v2-FP8 — vLLM Deployment

**Model:** [Jackrong/Qwopus3.6-27B-v2-FP8](https://huggingface.co/Jackrong/Qwopus3.6-27B-v2-FP8-vllm)
**Base:** Qwen3.6-27B, fine-tuned on Claude Opus 4.6/4.7 trace inversion datasets
**Quantization:** FP8 (E4M3, block-128)
**Hardware:** NVIDIA Blackwell RTX PRO 6000 (sm_120, CUDA 13.2)
**vLLM:** 0.21.0 (Zero-Compile Mode)

---

## Overview

This project deploys the Qwopus3.6-27B-v2-FP8 model using vLLM with the TRITON_ATTN attention backend. It shares port 9070 with the existing `vllm-prod` (Qwen3.6-27B-FP8) deployment — you can switch between the two models by stopping one and starting the other.

## Quick Start

```bash
# Start Qwopus (will fail if vllm-fp8 is already running on port 9070)
qwopus start

# Check status
qwopus status

# Stop Qwopus
qwopus stop

# Restart
qwopus restart
```

## Switching Between Models

Since both projects use port 9070, only one can run at a time:

```bash
# Switch from Qwen3.6 to Qwopus
vllm_fp8 stop
qwopus start

# Switch from Qwopus to Qwen3.6
qwopus stop
vllm_fp8 start
```

## Project Structure

```
~/deploy/qwopus-prod/
├── README.md              # This file
├── .nocompile             # Lock file: prevents flash-attn installation
├── start.sh               # vLLM serve entry point (venv + args)
├── qwopus                 # CLI command: start/stop/status/restart
└── services/
    └── qwopus.service     # systemd user service (manual start only)
```

## CLI Reference

```
qwopus start    — Launch Qwopus model + cc-switch proxy
qwopus stop     — Stop Qwopus + proxy
qwopus status   — Show vLLM process, GPU, KV cache metrics
qwopus restart  — Stop then start
```

The `qwopus` command is symlinked to `~/.local/bin/qwopus` and available in PATH.

## Architecture Notes

### Attention Backend: TRITON_ATTN

This model uses `--attention-backend TRITON_ATTN` instead of the default FLASHINFER. Reason:

1. **Qwopus3.6-27B-v2-FP8 is missing q/k/v FP8 scaling factors** — the checkpoint's `quantization_config` only has `activation_scheme`, `fmt`, `quant_method`, `modules_to_not_convert`, and `weight_block_size`.
2. **FLASHINFER** has FP8 attention kernels that need these scaling factors. Without them, vLLM uses `1.0` as fallback → precision errors under high load → **GPU crash**.
3. **TRITON_ATTN** uses pure Triton kernels for attention — no FP8 attention kernels, no scaling factors needed. The model's **linear layer weights remain FP8** (Marlin kernel), only attention computation uses Triton.

**Performance:** TRITON_ATTN is ~70-85% of FLASHINFER throughput (15-30% slower) but stable.

### Shared Infrastructure

- **Python venv:** Reuses `~/deploy/vllm-prod/.venv/` (same vLLM 0.21.0, torch, etc.)
- **cc-switch proxy:** `~/deploy/vllm-prod/cc-switch-proxy.py` running on port 15721
- **Model path:** `~/models/Qwopus3.6-27B-v2-FP8/` (29GB, 7 shards)

### Key Parameters

| Parameter | Value | Reason |
|-----------|-------|--------|
| `--max-model-len` | 200000 | Long context support |
| `--gpu-memory-utilization` | 0.85 | Higher than vllm-prod (0.75) for better throughput |
| `--kv-cache-dtype` | fp8 | Native FP8 KV cache |
| `--attention-backend` | TRITON_ATTN | Stability on FP8 models without scaling factors |
| `--max-num-seqs` | 4 | Matches 4 concurrent agent connections |
| `--served-model-name` | Qwen3.6-27B-FP8 | Matches vllm-fp8 for seamless agent switching |

### Known Issues

- **MTP module:** The model has MTP (Multi-Token Prediction) tensors. vLLM 0.21.0 should auto-detect them. If startup fails with MTP-related errors, try adding `--multi-token-prediction 1` to `start.sh`.
- **Scaling factors:** If Jackrong releases an updated checkpoint with q/k/v scaling factors, you can switch to FLASHINFER for 15-30% performance gain by changing `--attention-backend TRITON_ATTN` to `--attention-backend FLASHINFER`.

## Git History

```
(initial) Project scaffold: Qwopus3.6-27B-v2-FP8 deployment
```

## Related Projects

- `~/deploy/vllm-prod/` — Qwen3.6-27B-FP8 deployment (sister project, same port 9070)
- `~/deploy/vllm-prod/vllm-attention-backend-analysis.md` — Full analysis of the TRITON_ATTN vs FLASHINFER crash root cause
- `~/deploy/vllm-prod/patches/` — Git patches documenting the fix
