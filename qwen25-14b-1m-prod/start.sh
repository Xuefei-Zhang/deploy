#!/usr/bin/env bash
set -eu

# ═══════════════════════════════════════════════════════════════
# start.sh — Qwen2.5-14B-Instruct-1M vLLM 部署
#
# 用途: 启动 vLLM 服务，加载 Qwen2.5-14B-Instruct-1M 模型
#       原生支持 1M token 上下文（最大位置编码 1,010,000）
# 端口: 9070（与其他模型互斥部署）
#
# 硬件: NVIDIA RTX PRO 6000 Blackwell (96 GB GDDR7)
# vLLM: 0.21.0 (TRITON_ATTN)
#
# 架构要点:
# - Qwen2 标准 Transformer，14B 参数，BF16 (~28 GB)
# - 48 层, hidden_size=5120, 40 attn heads, 8 KV heads
# - KV cache: ~96 KB/token (BF16), ~48 KB/token (FP8)
# - 原生 1M 上下文（无需 YaRN 扩展）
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

echo "Starting Qwen2.5-14B-Instruct-1M on :9070..."
echo "  Model: $MODEL"
echo "  GPU mem util: 0.55 | Context: 131072 | Port: 9070"

# gpu-memory-utilization: 0.55
#   - 14B BF16 权重: ~28 GB
#   - KV cache: ~22 GB (BFIN16) → ~230K tokens 容量
#   - 足够 4-8 个 Agent session
#
# 使用 tokenizer_config.json 内嵌的 chat_template（无独立 .jinja 文件）

vllm serve "$MODEL" \
  --attention-backend TRITON_ATTN \
  --dtype bfloat16 \
  --host 0.0.0.0 \
  --port 9070 \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen2.5-14B-Instruct-1M \
  --max-model-len 131072 \
  --trust-remote-code \
  --gpu-memory-utilization 0.55 \
  --kv-cache-dtype fp8 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 8 \
  --max-num-batched-tokens 8192 \
  --disable-custom-all-reduce \
  --async-scheduling
