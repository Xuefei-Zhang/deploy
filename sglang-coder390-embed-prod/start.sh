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

echo "Starting Qwen3-Embedding-8B..."

guard_port 9075 "sglang-coder390-embed-prod" || exit 1
# ─── 等主链就绪（开机自启路径）──────────────────────────────
# 主链没 ready 就抢显存，会让主链在 KV 池分配阶段失败：
# SGLang 的 --mem-fraction-static 是相对「启动那一刻的空闲显存」算的。
# 主链压根没在跑则直接拒绝，而不是干等 10 分钟再 OOM。
WAIT_UNIT="sglang-coder390-mixed.service"
WAIT_PORT="9070"
WAIT_TIMEOUT="600"
_state=$(systemctl --user is-active "$WAIT_UNIT" 2>/dev/null || true)
case "$_state" in
  active|activating) ;;
  *)
    echo "FATAL: 主链 ${WAIT_UNIT} 状态为 '${_state}' —— 本 sidecar 不能单独启动。"
    echo "  正确做法: 先起主链（sglang_coder390_mixed start），它会连带拉起本服务。"
    exit 1
    ;;
esac
_waited=0
while ! curl -sf -m 2 "http://localhost:${WAIT_PORT}/v1/models" >/dev/null 2>&1; do
  if [ "$_waited" -ge "$WAIT_TIMEOUT" ]; then
    echo "FATAL: 等主链 :${WAIT_PORT} 就绪超时（${WAIT_TIMEOUT}s）"
    exit 1
  fi
  sleep 2
  _waited=$((_waited + 2))
done
echo "  main chain ready on :${WAIT_PORT} (waited ${_waited}s)"
# ─── 显存预检 ──────────────────────────────────────────────
# 本 profile 是 sidecar：它排在主模型之后启动，只能吃「主模型划走之后」
# 剩下的显存。不够就明确拒绝，而不是让 SGLang 在权重加载中途 OOM
# （那种失败会在主模型的日志里留下一堆无关报错）。
FREE_MIB=$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits -i 0 | head -1 | tr -d ' ')
if [ "${FREE_MIB:-0}" -lt 17000 ]; then
  echo "FATAL: 显存不足 —— 当前空闲 ${FREE_MIB} MiB，本 profile 需要 17000 MiB。"
  echo "  这通常意味着当前链路不是它依附的那条（1M 链路只剩 ~9.8 GiB 空闲）。"
  echo "  嵌入服务只在 sglang-coder390-mixed-prod（262K）下提供能力。"
  exit 1
fi
echo "  free GPU memory: ${FREE_MIB} MiB (need >= 17000)"
sglang serve \
  --model-path "/home/xuefeiz2/models/Qwen3-Embedding-8B" \
  --host 127.0.0.1 \
  --port 9075 \
  --tp-size 1 \
  --mem-fraction-static 0.9 \
  --context-length 32768 \
  --is-embedding \
  --max-total-tokens 8192 \
  --trust-remote-code \
  --served-model-name qwen3-embedding-8b \
  --disable-cuda-graph \
  --disable-flashinfer-autotune \
