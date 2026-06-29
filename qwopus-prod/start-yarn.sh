#!/usr/bin/env bash
set -eu

# ────────────────────────────────────────────────────────────
# start-yarn.sh — YaRN-extended context version
#
# Extends Qwopus3.6-27B-v2-FP8 context from 262K to 384K using
# YaRN (Yet another RoPE extensioN) via vLLM's --rope-scaling.
#
# Usage:  systemctl --user stop qwopus (if running)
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

MODEL="/home/xuefeiz2/models/Qwopus3.6-27B-v2-FP8"
CHAT_TEMPLATE="$MODEL/chat_template.jinja"

echo "Starting Qwopus3.6-27B-v2-FP8 with YaRN 384K context (TRITON_ATTN)..."

vllm serve "$MODEL" \
  --attention-backend TRITON_ATTN \
  --host 0.0.0.0 \
  --port 9070 \
  --chat-template "$CHAT_TEMPLATE" \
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
  --max-num-seqs 4 \
  --max-num-batched-tokens 8392 \
  --disable-custom-all-reduce \
  --async-scheduling
