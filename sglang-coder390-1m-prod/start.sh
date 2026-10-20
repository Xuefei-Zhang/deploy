#!/usr/bin/env bash
set -eu
source ~/deploy/common/port9070-guard.sh

source ~/.venv/bin/activate

# ─── 环境自检 ──────────────────────────────────────────────
SGLANG_VER=$(python -c "import sglang; print(sglang.__version__)" 2>/dev/null || echo "0.0.0")
TORCH_VER=$(python -c "import torch; print(torch.__version__)" 2>/dev/null || echo "0.0.0")

if [ "$SGLANG_VER" = "0.0.0" ]; then
  echo "FATAL: sglang is not installed"
  exit 1
fi

if ! echo "$TORCH_VER" | grep -q "cu130"; then
  echo "WARN: torch version $TORCH_VER does not match cu130"
fi
# ─────────────────────────────────────────────────────────────
# 模型路径：长上下文 profile 用「影子模型目录」
# ─────────────────────────────────────────────────────────────
# 不用 --json-model-override-args: transformers PretrainedConfig.update() 是浅
# setattr，{"text_config": {...rope...}} 会把 text_config **整体替换**
# （实测 34 键 → 1 键）。主模型因此丢结构参数，DFlash2 草稿 config 也被污染，
# 启动时直接崩在草稿的配置解析:
#   AttributeError: 'PreTrainedConfig' object has no attribute
#                   'max_position_embeddings'
# 正确做法: 把「完整 config（只改 rope_parameters 三个键）」落成真文件，其余
# 条目 symlink 到检查点，--model-path 指影子目录。草稿模型走自己的路径，
# 完全不受影响。生成器: scripts/make_longctx_config.py（幂等）
SERVE_MODEL_PATH="/home/xuefeiz2/deploy/sglang-coder390-1m-prod/model-1m"
python3 "$(cd "$(dirname "$0")" && pwd)/../scripts/make_longctx_config.py" \
    --base "/home/xuefeiz2/models/Qwen3.8-27B-Coder390-EfficientThink-Opus5.5-GPT6Astra-Grok4.7-DSV4Pro-K3-SFT-RLOO-MTP-DFlash2/NVFP4/W4A4-W8A8/config.json" \
    --out "$SERVE_MODEL_PATH/config.json" \
    --context-length 1048576 \
    --shadow-from "/home/xuefeiz2/models/Qwen3.8-27B-Coder390-EfficientThink-Opus5.5-GPT6Astra-Grok4.7-DSV4Pro-K3-SFT-RLOO-MTP-DFlash2/NVFP4/W4A4-W8A8" || exit 1
# context_length 超过 checkpoint 原生 max_position_embeddings 时必须显式放行。
# ⚠️ 该 env 只放行长度，**不会**把 native RoPE 变成 YaRN —— YaRN 由上面影子目录
# 里 config.json 的 rope_parameters 提供。两者缺一不可：
#   缺 env    → ModelConfig._derive_context_length 直接 ValueError 拒绝启动（响）
#   缺 shadow → 启动了但位置编码仍是 native（静默错，见
#               docs/coder390-1m-enablement-plan-2026-10-19.md §3）
# 门禁：scripts/rope_config_gate.py
export SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN=1

echo "Starting Qwen3.8-27B-Coder390-W4A4-W8A8-1M..."

guard_port9070 "sglang-coder390-1m-prod" || exit 1
sglang serve \
  --model-path "$SERVE_MODEL_PATH" \
  --host 0.0.0.0 \
  --port 9070 \
  --tp-size 1 \
  --mem-fraction-static 0.88 \
  --context-length 1048576 \
  --trust-remote-code \
  --served-model-name Qwen3.6-27B-FP8 \
  --kv-cache-dtype fp8_e4m3 \
  --attention-backend flashinfer \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --schedule-policy fcfs \
  --max-running-requests 8 \
  --chunked-prefill-size 2048 \
  --mamba-full-memory-ratio 0.45 \
  --mamba-radix-cache-strategy extra_buffer_lazy \
  --mamba-ssm-dtype float32 \
  --cuda-graph-max-bs-decode 8 \
  --disable-prefill-cuda-graph \
  --disable-flashinfer-autotune \
  --watchdog-timeout 900 \
  --speculative-algorithm DFLASH \
  --speculative-draft-model-path /home/xuefeiz2/models/Qwen3.8-27B-Coder390-EfficientThink-Opus5.5-GPT6Astra-Grok4.7-DSV4Pro-K3-SFT-RLOO-MTP-DFlash2/NVFP4/W4A4-W8A8/DFlash2-FP8 \
  --speculative-draft-model-quantization fp8 \
  --speculative-num-draft-tokens 8 \
  --speculative-draft-kv-cache-dtype fp8_e4m3 \
  --log-requests --log-requests-level 2 \
  --enable-metrics
