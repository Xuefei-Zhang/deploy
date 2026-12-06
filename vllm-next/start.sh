#!/usr/bin/env bash
set -eu

# ═══════════════════════════════════════════════════════════════
# start.sh — vllm-next (vLLM 0.24.0) 部署启动脚本
#
# 用途: 使用隔离的 vLLM 环境部署模型，模型文件统一存放在 ~/models/
# 端口: 9070（与其他模型互斥部署，通过 guard_port9070 保证）
#
# 用法:
#   bash start.sh                                           # 默认模型（需编辑脚本）
#   MODEL_NAME=Qwen3.6-27B-FP8 bash start.sh                # 通过环境变量指定
#   bash start.sh /path/to/model                             # 通过参数指定
#
# 安装:
#   cd ~/deploy/vllm-next && uv sync
#
# 硬件: NVIDIA RTX PRO 6000 Blackwell (96 GB GDDR7)
# vLLM: 0.24.0 (最新版)
#
# ═══════════════════════════════════════════════════════════════

source ~/deploy/common/port9070-guard.sh

cd "$(dirname "$0")"
SCRIPT_DIR="$(pwd)"

# 激活项目 venv（由 uv sync 自动创建）
if [ -d "$SCRIPT_DIR/.venv" ]; then
    source "$SCRIPT_DIR/.venv/bin/activate"
else
    echo "ERROR: No virtual environment found. Run 'uv sync' first."
    exit 1
fi

# ─── 环境自检 ──────────────────────────────────────────────
if pip list 2>/dev/null | grep -q "^flash-attn "; then
    echo "FATAL: flash-attn is installed — this causes compile crash on this hardware."
    echo "Remove it: uv pip uninstall flash-attn"
    exit 1
fi

VLLM_VER=$(python -c "import vllm; print(vllm.__version__)" 2>/dev/null || echo "0.0.0")
TORCH_VER=$(python -c "import torch; print(torch.__version__)" 2>/dev/null || echo "0.0.0")

echo "vLLM: $VLLM_VER | PyTorch: $TORCH_VER"

# ─── 模型选择（优先级: 命令行参数 > 环境变量 > 默认） ────
MODEL_DIRS=(
    # RETIRED 2026-12-06: 目录已删除，保留注释仅作历史记录
    # "/home/xuefeiz2/models/Qwen3.6-27B-FP8"       # vLLM-prod FP8
    "/home/xuefeiz2/models/Qwen3.6-27B-NVFP4"      # NVFP4
    "/home/xuefeiz2/models/Qwen3.5-9B"              # Qwen3.5-9B
    "/home/xuefeiz2/models/Qwopus3.6-27B-v2-FP8"    # Qwopus FP8
    "/home/xuefeiz2/models/Qwen2.5-14B-Instruct-1M" # Qwen2.5-14B-1M
    "/home/xuefeiz2/models/Qwen3.5-9B-DeepSeek-V4-Flash" # DeepSeek V4 Flash
)

MODEL="${1:-}"
if [ -z "$MODEL" ] && [ -n "${MODEL_NAME:-}" ]; then
    # 环境变量方式
    MODEL="/home/xuefeiz2/models/$MODEL_NAME"
fi

if [ -z "$MODEL" ]; then
    # 默认使用第一个存在的模型
    for dir in "${MODEL_DIRS[@]}"; do
        if [ -d "$dir" ]; then
            MODEL="$dir"
            break
        fi
    done
fi

if [ -z "$MODEL" ] || [ ! -d "$MODEL" ]; then
    echo "ERROR: Model not found. Usage:"
    echo "  bash start.sh <model-path>"
    echo "  MODEL_NAME=<model-dirname> bash start.sh"
    echo ""
    echo "Available models in ~/models/:"
    ls -1 /home/xuefeiz2/models/ 2>/dev/null | head -20
    exit 1
fi

MODEL_NAME="$(basename "$MODEL")"
echo "  Model: $MODEL_NAME ($MODEL)"

# ─── Chat template 检测 ────────────────────────────────────
CHAT_TEMPLATE_ARG=""
for templ in "$MODEL/chat_template.jinja" \
             "/home/xuefeiz2/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja"; do
    if [ -f "$templ" ]; then
        CHAT_TEMPLATE_ARG="--chat-template $templ"
        echo "  Chat template: $templ"
        break
    fi
done

# ─── NVFP4 检测 ────────────────────────────────────────────
QUANT_ARG=""
if [ -f "$MODEL/hf_quant_config.json" ]; then
    echo "  Quantized model detected"
    QUANT_ARG="--quantization modelopt"
fi

guard_port9070 "vllm-next" || exit 1

# ─── vLLM serve ────────────────────────────────────────────
# ─── Served model name ───────────────────────────────────
# 默认使用目录名，可通过 SERVED_NAME 环境变量覆盖
SERVED_NAME="${SERVED_NAME:-$MODEL_NAME}"
echo "  Served as: $SERVED_NAME"

exec vllm serve "$MODEL" \
  --attention-backend TRITON_ATTN \
  --host 0.0.0.0 \
  --port 9070 \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name "$SERVED_NAME" \
  --max-model-len 131072 \
  --trust-remote-code \
  --gpu-memory-utilization 0.85 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  ${QUANT_ARG:+$QUANT_ARG} \
  ${CHAT_TEMPLATE_ARG:+$CHAT_TEMPLATE_ARG} \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 8 \
  --max-num-batched-tokens 16384 \
  --disable-custom-all-reduce \
  --async-scheduling

# 注意:
# - 如果模型不支持 tool calling（如 Qwen2.5-14B），删掉 --enable-auto-tool-choice
# - 如果模型不支持 reasoning（如 Qwen2.5），删掉 --reasoning-parser qwen3
#   (但 Qwen3/Qwopus 系列推荐保留)
# - 也可通过 SERVED_NAME 环境变量覆盖 served model name
