#!/usr/bin/env bash
set -eu
source ~/deploy/common/port9070-guard.sh

source /home/xuefeiz2/deploy/sglang-qwen4-nvfp4-prod/.venv/bin/activate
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

echo "Starting Qwen4-35B-A3B-NVFP4..."

guard_port9070 "sglang-qwen4-nvfp4-prod" || exit 1
sglang serve \
  --model-path "/home/xuefeiz2/models/Qwen4-35B-A3B-NVFP4" \
  --host 0.0.0.0 \
  --port 9070 \
  --tp-size 1 \
  --mem-fraction-static 0.85 \
  --context-length 262144 \
  --trust-remote-code \
  --served-model-name Qwen3.6-27B-FP8 \
  --no-ple-offload-embedding \
  --qsa-indexer-dtype fp8_e4m3 \
  --linear-attn-prefill-backend flashinfer \
  --linear-attn-decode-backend flashinfer \
  --tool-call-parser qwen4 \
  --reasoning-parser qwen4 \
  --schedule-policy fcfs \
  --max-running-requests 8 \
  --chunked-prefill-size 8192 \
  --mamba-ssm-dtype bfloat16 \
  --cuda-graph-max-bs-decode 8 \
  --disable-prefill-cuda-graph \
  --disable-flashinfer-autotune \
  --watchdog-timeout 900 \
  --speculative-algorithm DFLASH \
  --speculative-draft-model-path /home/xuefeiz2/models/Qwen4-35B-A3B-Dflash2 \
  --speculative-dflash-block-size 8 \
  --speculative-draft-kv-cache-dtype bf16 \
  --speculative-use-block-verification \
  --log-requests --log-requests-level 2 \
  --enable-metrics --enable-cache-report
