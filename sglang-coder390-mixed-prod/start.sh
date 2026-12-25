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

echo "Starting Qwen3.8-27B-Coder390-W4A4-W8A8..."

guard_port9070 "sglang-coder390-mixed-prod" || exit 1
sglang serve \
  --model-path "/home/xuefeiz2/models/Qwen3.8-27B-Coder390-EfficientThink-Opus5.5-GPT6Astra-Grok4.7-DSV4Pro-K3-SFT-RLOO-MTP-DFlash2/NVFP4/W4A4-W8A8" \
  --host 0.0.0.0 \
  --port 9070 \
  --tp-size 1 \
  --mem-fraction-static 0.75 \
  --context-length 262144 \
  --trust-remote-code \
  --served-model-name Qwen3.6-27B-FP8 \
  --attention-backend flashinfer \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --schedule-policy fcfs \
  --max-running-requests 8 \
  --chunked-prefill-size 2048 \
  --mamba-full-memory-ratio 0.8 \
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
  --enable-metrics --enable-cache-report
