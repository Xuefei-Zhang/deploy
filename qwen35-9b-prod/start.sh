#!/usr/bin/env bash
set -eu

# ═══════════════════════════════════════════════════════════════
# start.sh — Qwen3.5-9B vLLM 部署启动脚本
#
# 用途: 启动 vLLM 服务，加载 Qwen3.5-9B 多模态模型
# 端口: 9072（与现有的 Qwen35B/vLLM prod 9070 不冲突）
#
# 硬件: NVIDIA RTX PRO 6000 Blackwell (96 GB GDDR7)
# vLLM: 0.21.0 (Zero-Compile Mode, TRITON_ATTN)
#
# 架构要点:
# - Qwen3.5-9B: 9B 参数，BF16 (~18 GB)，32 层
# - 混合注意力: 3× linear_attention + 1× full_attention
# - GQA: 16 query heads → 4 KV heads，head_dim=256
# - 多模态: 含 vision encoder（支持图文理解）
# - 原生上下文: 262,144 tokens
# ═══════════════════════════════════════════════════════════════

source ~/deploy/vllm-prod/.venv/bin/activate

# ─── 环境自检 ──────────────────────────────────────────────
# 防止 flash-attn 被意外安装后导致编译 crash
if pip list 2>/dev/null | grep -q "^flash-attn "; then
    echo "FATAL: flash-attn is installed — this causes compile crash on this hardware."
    echo "Remove it: uv pip uninstall flash-attn"
    exit 1
fi

# 确认关键版本
VLLM_VER=$(python -c "import vllm; print(vllm.__version__)" 2>/dev/null || echo "0.0.0")
TORCH_VER=$(python -c "import torch; print(torch.__version__)" 2>/dev/null || echo "0.0.0")

if [ "$VLLM_VER" != "0.21.0" ]; then
    echo "WARN: vLLM version is $VLLM_VER, expected 0.21.0"
fi
if ! echo "$TORCH_VER" | grep -q "cu130"; then
    echo "WARN: torch version $TORCH_VER does not match cu130"
fi
# ─────────────────────────────────────────────────────────────

MODEL="/home/xuefeiz2/models/Qwen3.5-9B"
CHAT_TEMPLATE="$MODEL/chat_template.jinja"

echo "Starting Qwen3.5-9B on :9072 with TRITON_ATTN..."
echo "  Model: $MODEL"
echo "  GPU mem util: 0.45 | Context: 131072 | Port: 9072"

# gpu-memory-utilization: 0.45
#   - 9B BF16 权重: ~18 GB
#   - KV cache: ~23 GB (BF16) → ~360K tokens 容量
#   - 足够 4-8 个 Agent session (每 session ~30K tokens)
#
# 端口 9072: 与现有 9070 部署不冲突，可同时运行
#   - Qwen35B (llama.cpp) → :9070 或
#   - vLLM prod / Qwopus → :9070
#   - Qwen3.5-9B → :9072

vllm serve "$MODEL" \
  --attention-backend TRITON_ATTN \
  --dtype bfloat16 \
  --host 0.0.0.0 \
  --port 9072 \
  --chat-template "$CHAT_TEMPLATE" \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.5-9B \
  --max-model-len 131072 \
  --trust-remote-code \
  --gpu-memory-utilization 0.45 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 8 \
  --max-num-batched-tokens 8192 \
  --disable-custom-all-reduce \
  --async-scheduling
