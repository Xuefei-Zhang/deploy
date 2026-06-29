#!/usr/bin/env bash
set -eu

source ~/deploy/vllm-prod/.venv/bin/activate

# 关键设置：
# 1. attention-backend 通过 CLI --attention-backend TRITON_ATTN 强制指定
#    - vLLM 0.21.0 已废弃 VLLM_ATTENTION_BACKEND 环境变量
#    - TORCH_SDPA 只对 ViT 有效，decoder 模型只能用 TRITON_ATTN / FLEX_ATTENTION / FLASHINFER
#    - TRITON_ATTN: 纯 Triton 内核，无 FP8 attention kernel，避免 uncalibrated scaling factors 问题
# 2. VLLM_USE_PRECOMPILED_FUSED_MOE=1 -> 尝试使用预编译的 MoE 内核 (如果 vLLM 包里有的话)
export VLLM_USE_PRECOMPILED_FUSED_MOE=1

# ─── 环境自检 ──────────────────────────────────────────────
# 防止 flash-attn 被意外安装后导致编译 crash
# (注意：用 pip list 而非 import，因为 ~/flash_attn/ 目录会被 Python 误识别为 namespace 包)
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

echo "Starting Qwen3.6-27B-FP8 with TRITON_ATTN attention backend..."

##vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
##  --host 0.0.0.0 \
##  --port 9070 \
##  --tensor-parallel-size 1 \
##  --max-model-len 200000 \
##  --gpu-memory-utilization 0.70 \
##  --kv-cache-dtype fp8 \
##  --quantization fp8 \
##  --trust-remote-code \
##  --enforce-eager \
##  --chat-template /home/xuefeiz2/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja \
##  --tool-call-parser qwen3_coder \
##  --reasoning-parser qwen3

# gpu-memory-utilization: 0.75 → 0.85 (2026-06-26 tuning)
# max-num-seqs: 4 → 8 (2026-06-26 tuning)
# max-num-batched-tokens: 8392 → 16384 (2026-06-26 tuning)
vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
  --attention-backend TRITON_ATTN \
  --host 0.0.0.0 \
  --port 9070 \
  --chat-template /home/xuefeiz2/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 200000 \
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

