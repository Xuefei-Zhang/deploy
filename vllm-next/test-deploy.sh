#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════
# test-deploy.sh — vllm-next (vLLM 0.23.1rc1) 前向兼容性测试
#
# 用途: 用自编译的新版 vLLM 部署旧模型 (FP8 先, NVFP4 后)
#       隔离测试到底是新版 vLLM 本身有问题, 还是 NVFP4 加载路径有问题
#
# 用法:
#   bash test-deploy.sh fp8        # 测试 Qwopus FP8 (基线)
#   bash test-deploy.sh nvfp4      # 测试 NVFP4
#   bash test-deploy.sh qwen3-fp8  # 测试 Qwen3.6-27B-FP8
#
# 硬件: RTX PRO 6000 Blackwell (96 GB)
# vLLM: 0.23.1rc1.dev774 (自编译, ~/3rd/llm_inference/vllm)
# ═══════════════════════════════════════════════════════════════

set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# ─── 系统内存保护 ──────────────────────────────────────────
# 清空 page cache (避免之前测试残留的 page cache 干扰)
if command -v sudo &>/dev/null; then
    echo "[mem] Clearing page cache before test..."
    sync
    sudo sysctl -w vm.drop_caches=1 2>/dev/null || true
    sudo sysctl -w vm.vfs_cache_pressure=200 2>/dev/null || true
fi

MEM_AVAIL=$(grep MemAvailable /proc/meminfo 2>/dev/null | awk '{print $2}')
if [ -n "$MEM_AVAIL" ] && [ "$MEM_AVAIL" -lt 4194304 ]; then
    echo "FATAL: Only $((MEM_AVAIL / 1024)) MB available — need at least 4 GB free."
    echo "  Run: sync && echo 1 | sudo tee /proc/sys/vm/drop_caches"
    exit 1
fi
# ─────────────────────────────────────────────────────────────

# 激活 vllm-next 自编译环境
if [ -d "$SCRIPT_DIR/.venv" ]; then
    source "$SCRIPT_DIR/.venv/bin/activate"
else
    echo "ERROR: vllm-next/.venv not found. Run 'uv sync' first."
    exit 1
fi

# 所有工作配置都需要的环境变量
export VLLM_USE_PRECOMPILED_FUSED_MOE=1

# 确认版本
VLLM_VER=$(python -c "import vllm; print(vllm.__version__)" 2>/dev/null || echo "0.0.0")
echo "vLLM: $VLLM_VER"

# 检测 NVFP4 量化
detect_quant() {
    local model_path="$1"
    if [ -f "$model_path/hf_quant_config.json" ]; then
        echo "--quantization modelopt"
    fi
}

# 检测是否需要 --kv-cache-dtype fp8
# FP8 模型需要显式指定，NVFP4 由 hf_quant_config.json 自动管理
detect_kv_cache() {
    local model_path="$1"
    # NVFP4 模型不指定 kv-cache-dtype (由 quant config 管理)
    if [ -f "$model_path/hf_quant_config.json" ]; then
        return
    fi
    # FP8 模型需要显式指定
    echo "--kv-cache-dtype fp8"
}

# 选择模型
MODE="${1:-fp8}"

case "$MODE" in
    fp8|qwopus)
        MODEL="/home/xuefeiz2/models/Qwopus3.6-27B-v2-FP8"
        SERVED_NAME="Qwen3.6-27B-FP8"
        GPU_UTIL=0.65
        ;;
    # RETIRED 2026-12-06: Qwen3.6-27B-FP8 权重已删除，分支保留仅作历史记录
    # qwen3-fp8)
    #     MODEL="/home/xuefeiz2/models/Qwen3.6-27B-FP8"
    #     SERVED_NAME="Qwen3.6-27B-FP8"
    #     GPU_UTIL=0.65
    #     ;;
    nvfp4)
        MODEL="/home/xuefeiz2/models/Qwen3.6-27B-NVFP4"
        SERVED_NAME="Qwen3.6-27B-FP8"
        GPU_UTIL=0.65
        ;;
    *)
        echo "Usage: $0 {fp8|qwopus|nvfp4}"
        exit 1
        ;;
esac

CHAT_TEMPLATE="/home/xuefeiz2/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja"
QUANT_ARG=$(detect_quant "$MODEL")
KV_CACHE_ARG=$(detect_kv_cache "$MODEL")

echo "═══════════════════════════════════════════════════"
echo "  vllm-next 前向兼容测试"
echo "═══════════════════════════════════════════════════"
echo "  模型:    $(basename $MODEL)"
echo "  引擎:    vLLM $VLLM_VER"
echo "  GPU util: $GPU_UTIL"
echo "  Quant:   ${QUANT_ARG:-无}"
echo "  KV cache: ${KV_CACHE_ARG:-auto (quant config)}"
echo "  端口:    9070"
echo "═══════════════════════════════════════════════════"
echo ""

# 检查端口
if ss -tlnp 'sport = :9070' 2>/dev/null | grep -q LISTEN; then
    echo "ERROR: Port 9070 already in use"
    ss -tlnp 'sport = :9070'
    exit 1
fi

echo "[test] Starting vLLM (timeout: 300s, log: /tmp/vllm-next-test.log)..."
echo ""

# 后台启动 + timeout，不阻塞终端
# 使用所有工作配置都带的参数，只改 venv (vllm-next vs vllm-prod)
timeout 300 \
    vllm serve "$MODEL" \
    --attention-backend TRITON_ATTN \
    ${QUANT_ARG:+$QUANT_ARG} \
    ${KV_CACHE_ARG:+$KV_CACHE_ARG} \
    --host 0.0.0.0 \
    --port 9070 \
    --chat-template "$CHAT_TEMPLATE" \
    --tensor-parallel-size 1 \
    --served-model-name "$SERVED_NAME" \
    --max-model-len 200000 \
    --trust-remote-code \
    --gpu-memory-utilization "$GPU_UTIL" \
    --enable-auto-tool-choice \
    --tool-call-parser qwen3_coder \
    --reasoning-parser qwen3 \
    --enable-chunked-prefill \
    --enable-prefix-caching \
    --max-num-seqs 8 \
    --max-num-batched-tokens 16384 \
    --disable-custom-all-reduce \
    --async-scheduling \
    > /tmp/vllm-next-test.log 2>&1 &

VLLM_SESSION_PID=$!
echo "[test] vLLM PID: $VLLM_SESSION_PID"
echo "[test] Waiting for API on port 9070 (timeout: 300s)..."

# 轮询等待
START_TS=$(date +%s)
TIMEOUT=300
while true; do
    NOW=$(date +%s)
    ELAPSED=$((NOW - START_TS))
    if [ $ELAPSED -gt $TIMEOUT ]; then
        echo "[test] ❌ TIMEOUT after ${TIMEOUT}s — vLLM did not become ready"
        echo "[test] Last 30 lines of log:"
        tail -30 /tmp/vllm-next-test.log 2>/dev/null
        # 杀整个进程组
        kill -- -$(ps -o pgid= -p $VLLM_SESSION_PID 2>/dev/null) 2>/dev/null || true
        exit 1
    fi

    # 检查进程是否还在 (用 /proc 更可靠)
    if [ ! -d "/proc/$VLLM_SESSION_PID" ]; then
        echo "[test] ❌ vLLM process exited (PID $VLLM_SESSION_PID)"
        # 获取退出码 (set -e 保护)
        rc=0
        wait $VLLM_SESSION_PID 2>/dev/null && rc=$? || rc=$?
        echo "[test] Exit code: $rc"
        echo "[test] Full log:"
        cat /tmp/vllm-next-test.log 2>/dev/null
        # 杀可能残留的进程
        pkill -f "vllm serve.*$(basename $MODEL)" 2>/dev/null || true
        exit 1
    fi

    # 检查 API 是否就绪
    if curl -sf --max-time 3 "http://localhost:9070/v1/models" >/dev/null 2>&1; then
        echo "[test] ✅ vLLM ready in ${ELAPSED}s!"
        echo "[test] Try: curl http://localhost:9070/v1/models"
        echo "[test] Stop: kill -- -$VLLM_SESSION_PID"
        break
    fi

    sleep 5
    if [ $((ELAPSED % 30)) -lt 5 ]; then
        echo "[test]   ...still waiting (${ELAPSED}s)..."
    fi
done
