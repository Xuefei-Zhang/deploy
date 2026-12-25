#!/usr/bin/env bash
set -eu
source ~/deploy/common/port9070-guard.sh

source /home/xuefeiz2/deploy/sglang-muse-glimmer-1.5-prod/.venv/bin/activate
export CUDA_HOME=/usr/local/cuda
export LIBRARY_PATH="/usr/local/cuda/lib64:${LIBRARY_PATH:-}"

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

echo "Starting Muse Glimmer 1.5 30B NVFP4..."

guard_port9070 "sglang-muse-glimmer-1.5-prod" || exit 1
sglang serve \
  --model-path "/home/xuefeiz2/models/Muse-Glimmer-1.5-30B-NVFP4" \
  --host 0.0.0.0 \
  --port 9070 \
  --tp-size 1 \
  --mem-fraction-static 0.75 \
  --context-length 1048576 \
  --trust-remote-code \
  --served-model-name Muse-Glimmer-1.5-30B \
  --kv-cache-dtype bf16 \
  --tool-call-parser muse \
  --reasoning-parser muse \
  --schedule-policy fcfs \
  --max-running-requests 8 \
  --chunked-prefill-size 8192 \
  --cuda-graph-max-bs-decode 8 \
  --disable-prefill-cuda-graph \
  --disable-flashinfer-autotune \
  --watchdog-timeout 900 \
  --speculative-algorithm DFLASH \
  --speculative-draft-model-path /home/xuefeiz2/models/Muse-Glimmer-1.5-30B-NVFP4-assistant \
  --speculative-draft-model-quantization modelopt_fp4 \
  --speculative-num-draft-tokens 16 \
  --speculative-draft-kv-cache-dtype bf16 \
  --log-requests --log-requests-level 2 \
  --enable-metrics --enable-cache-report
