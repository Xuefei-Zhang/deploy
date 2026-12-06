#!/usr/bin/env bash
set -eu

# RETIRED 2026-12-06 — Qwen3.6-27B-FP8 权重目录已删除，本脚本停用。
if [ ! -d /home/xuefeiz2/models/Qwen3.6-27B-FP8 ]; then
  echo "FATAL: start-test.sh retired 2026-12-06 — Qwen3.6-27B-FP8 weights removed." >&2
  echo "Use the current production profile instead." >&2
  exit 1
fi

source ~/deploy/vllm-prod/.venv/bin/activate

export VLLM_USE_PRECOMPILED_FUSED_MOE=1

# 测试模式: port 9071, gpu-memory-utilization 0.35 (仅够 load 权重)
echo "[TEST] Starting Qwen3.6-27B-FP8 on :9071 (gpu-mem-util=0.35)..."

vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
  --attention-backend TRITON_ATTN \
  --host 0.0.0.0 \
  --port 9071 \
  --chat-template /home/xuefeiz2/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 200000 \
  --trust-remote-code \
  --gpu-memory-utilization 0.35 \
  --kv-cache-dtype fp8 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 2 \
  --max-num-batched-tokens 2048 \
  --disable-custom-all-reduce \
  --async-scheduling
