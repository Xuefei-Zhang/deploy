#!/usr/bin/env bash
set -eu

# ═══════════════════════════════════════════════════════════════
# start-1m.sh — Qwen2.5-14B-Instruct-1M 长上下文部署
#
# 使用更大的 gpu-memory-utilization 来支持更长的上下文
# - gpu-mem-util 0.80: KV cache ~46 GB (FP8) → ~960K tokens
# - 接近模型原生 1,010,000 上下文极限
#
# 注意: 此配置会占用大部分显存，不适合与 Qwen35B 等其他模型共存
# ═══════════════════════════════════════════════════════════════

source ~/deploy/vllm-prod/.venv/bin/activate

# ─── 环境自检 ──────────────────────────────────────────────
if pip list 2>/dev/null | grep -q "^flash-attn "; then
    echo "FATAL: flash-attn is installed — this causes compile crash on this hardware."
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
# ─────────────────────────────────────────────────────────────

MODEL="/home/xuefeiz2/models/Qwen2.5-14B-Instruct-1M"

echo "Starting Qwen2.5-14B-Instruct-1M on :9073 (1M context mode)..."
echo "  GPU mem util: 0.80 | Context: 524288 | Port: 9073"
echo "  ⚠ This reserves ~77 GB VRAM — other models can't run simultaneously"

# gpu-memory-utilization: 0.80
#   - 14B BF16 权重: ~28 GB
#   - KV cache (FP8): ~46 GB → ~960K tokens
#   - 接近原生 1M 上限 (1,010,000)
#
# kv-cache-dtype fp8: 将 KV cache 减半，最大化上下文容量

vllm serve "$MODEL" \
  --attention-backend TRITON_ATTN \
  --dtype bfloat16 \
  --host 0.0.0.0 \
  --port 9073 \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen2.5-14B-Instruct-1M \
  --max-model-len 524288 \
  --trust-remote-code \
  --gpu-memory-utilization 0.80 \
  --kv-cache-dtype fp8 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 4 \
  --max-num-batched-tokens 16384 \
  --disable-custom-all-reduce \
  --async-scheduling
