#!/usr/bin/env bash
set -eu
source ~/deploy/common/port9070-guard.sh

source /home/xuefeiz2/deploy/vllm-prod/.venv/bin/activate

# 关键设置：
# 1. TRITON_ATTN — 纯 Triton 内核，避免 uncalibrated scaling factors
# 2. VLLM_USE_PRECOMPILED_FUSED_MOE=1 — 预编译 MoE kernel
export VLLM_USE_PRECOMPILED_FUSED_MOE=1

# ─── 环境自检 ───────────────────────────────────────────────
if pip list 2>/dev/null | grep -q "^flash-attn "; then
    echo "FATAL: flash-attn is installed — this causes compile crash on this HW."
    echo "Remove it: uv pip uninstall flash-attn"
    exit 1
fi

VLLM_VER=$(python -c "import vllm; print(vllm.__version__)" 2>/dev/null || echo "0.0.0")
TORCH_VER=$(python -c "import torch; print(torch.__version__)" 2>/dev/null || echo "0.0.0")
if [[ "$VLLM_VER" != "0.21.0" ]]; then
    echo "WARN: vLLM version is $VLLM_VER (expected 0.21.0)"
fi
if ! echo "$TORCH_VER" | grep -q "cu130"; then
    echo "WARN: torch version $TORCH_VER does not match cu130"
fi
# ─────────────────────────────────────────────────────────────

MODEL="/home/xuefeiz2/models/Qwen3.6-27B-NVFP4"
CHAT_TEMPLATE="/home/xuefeiz2/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja"

# ── NVFP4 关键参数 ──
# 1. --quantization modelopt_mixed: 必须是 NVFP4 混合精度加载的方式
#    不加此参数导致 vLLM 按 BF16 方式加载 8704 尺寸的 FP4 压缩权重
#    错误: RuntimeError: start (0) + length (17408) exceeds dimension size (8704)
# 2. 不要加 --kv-cache-dtype fp8: KV Cache 已经在 hf_quant_config.json 里声明了
# 3. gpu-memory-utilization: 0.85 — NVFP4 4-bit 压缩，权重只有 ~21% FP8 大小

guard_port9070 "nvfp4-prod" || exit 1
exec vllm serve "$MODEL" \
  --quantization modelopt \
  --attention-backend TRITON_ATTN \
  --host 0.0.0.0 \
  --port 9070 \
  --chat-template "$CHAT_TEMPLATE" \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 200000 \
  --trust-remote-code \
  --gpu-memory-utilization 0.85 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 8 \
  --max-num-batched-tokens 16384 \
  --disable-custom-all-reduce \
  --async-scheduling
