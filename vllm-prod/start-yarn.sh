#!/usr/bin/env bash
set -eu

# RETIRED 2026-12-06 — Qwen3.6-27B-FP8 权重目录已删除，本脚本停用。
if [ ! -d /home/xuefeiz2/models/Qwen3.6-27B-FP8 ]; then
  echo "FATAL: start-yarn.sh retired 2026-12-06 — Qwen3.6-27B-FP8 weights removed." >&2
  echo "Use the current production profile instead." >&2
  exit 1
fi

# ────────────────────────────────────────────────────────────
# start-yarn.sh — YaRN-extended context version
#
# Extends Qwen3.6-27B-FP8 context from 262K to 384K using
# YaRN (Yet another RoPE extensioN) via vLLM's --rope-scaling.
#
# Usage:  systemctl --user stop vllm  (if running)
#         ./start-yarn.sh
# ────────────────────────────────────────────────────────────

source ~/deploy/vllm-prod/.venv/bin/activate

export VLLM_USE_PRECOMPILED_FUSED_MOE=1

if pip list 2>/dev/null | grep -q "^flash-attn "; then
    echo "FATAL: flash-attn is installed - this causes compile crash on this hardware."
    echo "Remove it: uv pip uninstall flash-attn"
    exit 1
fi

VLLM_VER=$(python -c "import vllm; print(vllm.__version__)" 2>/dev/null || echo "0.0.0")
TORCH_VER=$(python -c "import torch; print(torch.__version__)" 2>/dev/null || echo "0.0.0")

if [ "$VLLM_VER" != "0.21.0" ]; then
    echo "WARN: vLLM version is $VLLM_VER, expected 0.21.0"
fi
if ! echo "$TORCH_VER" | grep -q "cu130"; then
    echo "WARN: torch version $TORCH_VER does not match cu130"
fi

echo "Starting Qwen3.6-27B-FP8 with YaRN 384K context (TRITON_ATTN)..."

# ─── YaRN 上下文扩展 ──────────────────────────────────────
# --max-model-len: 200000 → 393216 (384K)
# --rope-scoping:   YaRN, factor=1.5 (262K x 1.5 = 384K)
#
# 注意: 扩展至 1M tokens 受 VRAM 限制
#   KV/token: 2x64layersx4KV_headsx256head_dim = 128 KB (FP8)
#   1M tokens = 128 GB KV cache -> 超出 96 GB VRAM
#   384K tokens = 50 GB KV cache -> 预算内 (gpu-mem-util 0.85)
# ─────────────────────────────────────────────────────────

vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
  --attention-backend TRITON_ATTN \
  --host 0.0.0.0 \
  --port 9070 \
  --chat-template /home/xuefeiz2/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 393216 \
  --rope-scaling '{"type":"yarn","factor":1.5,"original_max_position_embeddings":262144}' \
  --trust-remote-code \
  --gpu-memory-utilization 0.85 \
  --kv-cache-dtype fp8 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 8 \
  --max-num-batched-tokens 16384 \
  --disable-custom-all-reduce \
  --async-scheduling
