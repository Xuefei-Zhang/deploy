#!/usr/bin/env bash
set -eu
source ~/deploy/common/port9070-guard.sh

source ~/deploy/vllm-prod/.venv/bin/activate

# ─── 环境自检 ──────────────────────────────────────────────
# 防止 flash-attn 被意外安装后导致编译 crash
if pip list 2>/dev/null | grep -q "^flash-attn "; then
  echo "FATAL: flash-attn is installed — this causes compile crash on this hardware."
  echo "Remove it: uv pip uninstall flash-attn"
  exit 1
fi

# 确认关键版本（与 requirements.lock 一致）
VLLM_VER=$(python -c "import vllm; print(vllm.__version__)" 2>/dev/null || echo "0.0.0")
TORCH_VER=$(python -c "import torch; print(torch.__version__)" 2>/dev/null || echo "0.0.0")

if [ "$VLLM_VER" != "0.21.0" ]; then
  echo "WARN: vLLM version is $VLLM_VER, expected 0.21.0"
fi

if ! echo "$TORCH_VER" | grep -q "cu130"; then
  echo "WARN: torch version $TORCH_VER does not match cu130"
fi
# ─────────────────────────────────────────────────────────────

echo "Starting Qwen3.8-27B-FP8..."

guard_port9070 "qwen38-fp8-prod" || exit 1
vllm serve "/home/xuefeiz2/models/Qwen3.8-27B-FP8" \
  --attention-backend TRITON_ATTN \
  --host 0.0.0.0 \
  --port 9070 \
  --chat-template "/home/xuefeiz2/models/Qwen3.8-27B-FP8/chat_template.jinja" \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 1048576 \
  --hf-overrides '{"text_config": {"rope_parameters": {"factor": 4.0, "original_max_position_embeddings": 262144, "rope_type": "yarn"}}}' \
  --trust-remote-code \
  --gpu-memory-utilization 0.85 \
  --kv-cache-dtype fp8 \
  --quantization fp8 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 8 \
  --max-num-batched-tokens 16384 \
  --disable-custom-all-reduce \
  --speculative-config '{"method":"mtp","num_speculative_tokens":1}' \
  --async-scheduling
