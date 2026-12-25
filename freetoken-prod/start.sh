#!/usr/bin/env bash
set -eu
source ~/deploy/common/port9070-guard.sh

source ~/deploy/freetoken-prod/.venv/bin/activate

# ─── 环境自检 ──────────────────────────────────────────────
FT_VER=$(python -c "import freetoken; print(freetoken.__version__)" 2>/dev/null || echo "0.0.0")
TORCH_VER=$(python -c "import torch; print(torch.__version__)" 2>/dev/null || echo "0.0.0")

if [ "$FT_VER" = "0.0.0" ]; then
  echo "FATAL: freetoken is not installed"
  exit 1
fi

if ! echo "$TORCH_VER" | grep -q "cu130"; then
  echo "WARN: torch version $TORCH_VER does not match cu130"
fi
# ─────────────────────────────────────────────────────────────

echo "Starting Qwen3.8-27B-FP8..."

guard_port9070 "freetoken-prod" || exit 1
ft serve \
  --model-path "/home/xuefeiz2/models/Qwen3.8-27B-FP8" \
  --host 0.0.0.0 \
  --port 9070 \
  --served-model-name Qwen3.6-27B-FP8 \
  --memory-ratio 0.85 \
  --max-seq-len-override 262144 \
  --max-running-requests 8 \
  --max-prefill-length 8192 \
  --cache-type radix \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --moe-strategy auto
