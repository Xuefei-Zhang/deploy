# Qwen3.5-9B — vLLM Deployment

**Model:** [Qwen3.5-9B](https://huggingface.co/Qwen/Qwen3.5-9B)
**Architecture:** Hybrid (Gated Delta Network + Full Attention), multimodal (text + vision)
**Format:** HuggingFace `.safetensors` (BF16)
**Hardware:** NVIDIA Blackwell RTX PRO 6000 (96 GB GDDR7, CUDA 13.2)
**vLLM:** 0.21.0 (Zero-Compile Mode, TRITON_ATTN)

---

## Overview

This project deploys the Qwen3.5-9B model using vLLM on port **9072**. It is designed to coexist with the existing deployments on port 9070:

| Deployment | Port | Engine | Model |
|-----------|:----:|--------|-------|
| vLLM prod / Qwopus | **9070** | vLLM | Qwen3.6-27B-FP8 |
| Qwen35B | **9070** | llama.cpp | Qwen3.6-35B-A3B GGUF |
| **Qwen3.5-9B** 👈 | **9072** | vLLM | **Qwen3.5-9B** |

## Architecture Notes

### Qwen3.5 Hybrid Architecture

- **32 hidden layers** with hybrid attention:
  - Pattern: 3× `linear_attention` (Mamba2-style) + 1× `full_attention`
- **GQA**: 16 query heads → 4 KV heads, head_dim=256
- **KV cache per token**: ~64 KB (BF16), ~32 KB (FP8 KV)
- **Native context**: 262,144 tokens (deployed at 131,072 for balance)

### Multimodal Capabilities

Qwen3.5-9B includes a vision encoder (`hidden_size=1152`, 27 layers) supporting:
- Image understanding via `image_token_id=248056`
- Video understanding via `video_token_id=248057`

To send images, use OpenAI-compatible vision API format through the vLLM endpoint.

### Why vLLM (not llama.cpp)

- Model is in native HuggingFace `.safetensors` format (18.2 GB)
- README explicitly lists vLLM compatibility
- vLLM supports multimodal models (vision encoder)
- Reuses existing `~/deploy/vllm-prod/.venv/` (shared venv)

## Quick Start

```bash
# Start
qwen35-9b start

# Check status
qwen35-9b status

# Stop
qwen35-9b stop

# Restart
qwen35-9b restart
```

Or via systemd directly:
```bash
systemctl --user start qwen35-9b
systemctl --user status qwen35-9b
systemctl --user stop qwen35-9b
```

## Testing the deployment

```bash
# List models
curl http://localhost:9072/v1/models

# Quick chat completion
curl -X POST http://localhost:9072/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "Qwen3.5-9B",
    "messages": [{"role": "user", "content": "Hello, who are you?"}],
    "max_tokens": 100
  }'
```

## Integration with cc-switch proxy

The CLI starts a proxy on port **15722** that maps to `localhost:9072`. To use with Claude Code:

```json
// ~/.claude/settings.local.json
{
  "projects": {
    "your-project": {
      "env": {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:15722"
      }
    }
  }
}
```

## Live metrics

```bash
# vLLM Prometheus metrics
curl http://localhost:9072/metrics | grep vllm

# nvidia-smi
nvidia-smi --query-gpu=memory.used,memory.free,utilization.gpu --format=csv
```

## Coexistence with Qwen35B

Qwen3.5-9B uses port 9072 (not 9070), so it can run simultaneously with:

- **Qwen3.6-35B-A3B GGUF** (llama.cpp on :9070)
- **vLLM prod / Qwopus** (vLLM on :9070)

VRAM breakdown with both running:
| Component | VRAM |
|-----------|:----:|
| Qwen3.5-9B weights (BF16) | ~18 GB |
| Qwen3.5-9B KV cache + overhead | ~2-5 GB |
| vLLM `gpu-mem-util=0.45` reserved | ~43 GB |
| Remaining for Qwen35B | **~53 GB** ✅ |

## Project Structure

```
~/deploy/qwen35-9b-prod/
├── README.md              # This file
├── .nocompile             # Lock file: prevents flash-attn installation
├── start.sh               # vLLM serve entry point (venv + args)
├── qwen35-9b              # CLI command: start/stop/status/restart
└── services/
    └── qwen35-9b.service  # systemd user service (manual start only)
```

## Key Parameters

| Parameter | Value | Reason |
|-----------|-------|--------|
| `--port` | 9072 | Non-conflicting with 9070 deployments |
| `--max-model-len` | 131072 | 128K context, balanced VRAM usage |
| `--gpu-memory-utilization` | 0.45 | Leaves ~53 GB for other models |
| `--tensor-parallel-size` | 1 | Single GPU |
| `--max-num-seqs` | 8 | 8 concurrent agent slots |
| `--attention-backend` | TRITON_ATTN | Stable on Blackwell |
| `--enable-auto-tool-choice` | enabled | Agent tool use support |

## Related Projects

- `~/deploy/vllm-prod/` — Qwen3.6-27B-FP8 deployment (sister project)
- `~/deploy/qwopus-prod/` — Qwopus3.6-27B-v2-FP8 deployment
- `~/deploy/qwen35b-prod/` — Qwen3.6-35B-A3B GGUF deployment (llama.cpp)
