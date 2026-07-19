#!/usr/bin/env bash
set -eu
source ~/deploy/common/port9070-guard.sh


LLAMA_CPP_DIR="$HOME/3rd/llm_inference/llama.cpp"
BUILD_DIR="$HOME/3rd/llm_inference/llama.cpp/build_release"
MODEL_PATH="/home/xuefeiz2/models/Qwen3.6-35B-A3B-GGUF/Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"

export LD_LIBRARY_PATH="$BUILD_DIR/lib:$BUILD_DIR/src:${LD_LIBRARY_PATH:-}"

if [ ! -f "$MODEL_PATH" ]; then
    echo "FATAL: Model not found at $MODEL_PATH"
    exit 1
fi
if [ ! -f "$BUILD_DIR/bin/llama-server" ]; then
    echo "FATAL: llama-server not found"
    exit 1
fi

echo "Starting Qwen3.6-35B-A3B-GGUF..."

guard_port9070 "qwen35b-prod" || exit 1
exec "$BUILD_DIR/bin/llama-server" \
  --model "$MODEL_PATH" \
  --host 0.0.0.0 \
  --port 9070 \
  --n-gpu-layers 99 \
  --ctx-size 1048576 \
  --rope-scaling yarn \
  --yarn-orig-ctx 262144 \
  --yarn-ext-factor 4.0 \
  --yarn-attn-factor 0.1 \
  --yarn-beta-fast 32 \
  --yarn-beta-slow 1 \
  --cache-type-k q4_0 \
  --cache-type-v q4_0 \
  --threads "$(nproc)" \
  --batch-size 2048 \
  --ubatch-size 512 \
  --parallel 4 \
  --cont-batching
