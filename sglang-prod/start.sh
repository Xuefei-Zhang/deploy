#!/usr/bin/env bash
set -eu
# RETIRED 2026-12-06 — 权重目录已删除，本 profile 已停用（勿手动启动）。
if [ ! -d "/home/xuefeiz2/models/Qwen3.6-27B-FP8" ]; then
  echo "FATAL: profile 'sglang-prod' retired 2026-12-06 — /home/xuefeiz2/models/Qwen3.6-27B-FP8 missing." >&2
  echo "Use the current production profile instead (e.g. sglang-coder390-mixed)." >&2
  exit 1
fi
source ~/deploy/common/port9070-guard.sh

source ~/deploy/vllm-prod/.venv/bin/activate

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

echo "Starting Qwen3.6-27B-FP8..."

guard_port9070 "sglang-prod" || exit 1
sglang serve \
  --model-path "/home/xuefeiz2/models/Qwen3.6-27B-FP8" \
  --host 0.0.0.0 \
  --port 9070 \
  --tp-size 1 \
  --mem-fraction-static 0.75 \
  --context-length 262144 \
  --trust-remote-code \
  --served-model-name Qwen3.6-27B-FP8 \
  --quantization fp8 \
  --kv-cache-dtype fp8 \
  --attention-backend flashinfer \
  --tool-call-parser qwen3_coder \
  --schedule-policy fcfs \
  --max-running-requests 8 \
  --chunked-prefill-size 2048 \
  --enable-metrics
