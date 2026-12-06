#!/usr/bin/env bash
# ────────────────────────────────────────────────────────────
# model-deploy 一键测试脚本
# 用法: ./test-all.sh [--quick]
#   --quick: 仅启动 + curl 验证，不做 chat 测试
# ────────────────────────────────────────────────────────────
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DEPLOY_DIR="$HOME/deploy"
LLAMA_LOG="/tmp/test-llama.log"
VLLM_LOG="/tmp/test-vllm.log"
QWOPUS_LOG="/tmp/test-qwopus.log"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

PASS=0
FAIL=0

pass() { PASS=$((PASS+1)); echo -e "${GREEN}✅ $1${NC}"; }
fail() { FAIL=$((FAIL+1)); echo -e "${RED}❌ $1${NC}"; }
warn() { echo -e "${YELLOW}⚠️  $1${NC}"; }

cleanup() {
    local pid
    for pid in "$@"; do
        kill "$pid" 2>/dev/null || true
    done
    wait 2>/dev/null || true
}

check_port() {
    ss -tlnp 2>/dev/null | grep -q ":$1 "
}

wait_for_port() {
    local port=$1
    local timeout=$2
    local label=$3
    for i in $(seq 1 $timeout); do
        if check_port "$port"; then
            # Also check API
            if curl -sf "http://localhost:$port/v1/models" >/dev/null 2>&1; then
                pass "$label API ready on :$port (${i}s)"
                return 0
            fi
        fi
        sleep 2
    done
    fail "$label timeout after ${timeout}s on :$port"
    return 1
}

# ─── 环境检查 ───────────────────────────────────────────────
echo "═══════════════════════════════════════════════════"
echo "  model-deploy 一键测试"
echo "  $(date '+%Y-%m-%d %H:%M:%S')"
echo "═══════════════════════════════════════════════════"

# 检查 GPU
echo -n "GPU: "
nvidia-smi --query-gpu=name,memory.total --format=csv -i 0 2>/dev/null | tail -1 || warn "nvidia-smi 不可用"

# 检查依赖
command -v python3 >/dev/null 2>&1 || { fail "python3 未安装"; exit 1; }
python3 -c "import yaml" 2>/dev/null || warn "PyYAML 未安装 (pip install pyyaml)"

echo ""

# ─── 测试计划 ───────────────────────────────────────────────
echo "═══ Test Plan ═══"
echo "  1. qwen35b-prod (llama-server) — port 9070 — 已在运行, 跳过"
echo "  2. vllm-prod (vLLM) — port 9071 — 先停 qwen35b 后测试"
echo "  3. vllm-prod + YaRN — port 9071"
echo "  4. qwopus-prod (vLLM) — port 9072"
echo "  5. qwopus-prod + YaRN — port 9072"
echo ""
echo -n "继续? [y/N] "
read -r ans
[ "$ans" != "y" ] && { echo "Aborted."; exit 0; }

echo ""

# ─── 前置: 停掉 qwen35b ────────────────────────────────────
echo "═══ Step 0: Stop qwen35b (llama-server) ═══"
if check_port 9070; then
    echo "  qwen35b is running on :9070"
    echo -n "  Stop it now? [y/N] "
    read -r ans
    if [ "$ans" = "y" ]; then
        $DEPLOY_DIR/qwen35b-prod/qwen35b stop 2>/dev/null || true
        sleep 3
        if check_port 9070; then
            warn "qwen35b could not be stopped (port 9070 still in use)"
            echo "  Skipping vLLM tests."
        else
            pass "qwen35b stopped"
        fi
    else
        echo "  Skipping all vLLM tests."
        exit 0
    fi
else
    warn "qwen35b not running — safe to proceed"
fi
echo ""

# ⚠ RETIRED 2026-12-06: Test 1 / Test 2 使用的 Qwen3.6-27B-FP8 权重已删除，
#   整段注释保留，勿启用；替代链路见 model-deploy/models/sglang-coder390-*.yaml。
# ─── 测试 1: vllm-prod (不带 YaRN) ──────────────────────────
# echo "═══ Test 1: vllm-prod (standard) ═══"
# cd "$DEPLOY_DIR/vllm-prod"
# source .venv/bin/activate

# nohup vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
#   --host 0.0.0.0 --port 9071 \
#   --tensor-parallel-size 1 \
#   --served-model-name Qwen3.6-27B-FP8 \
#   --max-model-len 200000 \
#   --trust-remote-code \
#   --gpu-memory-utilization 0.85 \
#   --kv-cache-dtype fp8 \
#   --enable-auto-tool-choice \
#   --tool-call-parser qwen3_coder \
#   --reasoning-parser qwen3 \
#   --enable-chunked-prefill \
#   --enable-prefix-caching \
#   --max-num-seqs 8 \
#   --max-num-batched-tokens 16384 \
#   --attention-backend TRITON_ATTN \
#   --disable-custom-all-reduce \
#   --async-scheduling \
#   > "$VLLM_LOG" 2>&1 &
# VLLM_PID=$!

# wait_for_port 9071 180 "vllm-prod" || { cleanup $VLLM_PID; }

# # API 测试
# if check_port 9071; then
#     echo -n "  List models: "
#     curl -sf http://localhost:9071/v1/models | python3 -c "import json,sys; print([m['id'] for m in json.load(sys.stdin).get('data',[])]) 2>/dev/null" && pass "vllm-prod /v1/models" || fail "vllm-prod /v1/models"
    
#     if [ $# -eq 0 ] || [ "$1" != "--quick" ]; then
#         echo -n "  Chat test: "
#         curl -sf http://localhost:9071/v1/chat/completions -X POST \
#             -H 'Content-Type: application/json' \
#             -d '{"model":"Qwen3.6-27B-FP8","messages":[{"role":"user","content":"Say hello in 3 words"}],"max_tokens":20}' \
#             | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['choices'][0]['message']['content'][:50]) 2>/dev/null" \
#             && pass "vllm-prod /v1/chat/completions" || fail "vllm-prod chat failed"
#     else
#         warn "--quick mode, skipping chat test"
#     fi
# fi

# # 清理
# cleanup $VLLM_PID
# sleep 5
# echo ""

# ─── 测试 2: vllm-prod (带 YaRN) ───────────────────────────
# echo "═══ Test 2: vllm-prod (YaRN 384K) ═══"
# cd "$DEPLOY_DIR/vllm-prod"
# source .venv/bin/activate

# nohup vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
#   --host 0.0.0.0 --port 9071 \
#   --tensor-parallel-size 1 \
#   --served-model-name Qwen3.6-27B-FP8 \
#   --max-model-len 393216 \
#   --rope-scaling '{"type":"yarn","factor":1.5,"original_max_position_embeddings":262144}' \
#   --trust-remote-code \
#   --gpu-memory-utilization 0.85 \
#   --kv-cache-dtype fp8 \
#   --enable-auto-tool-choice \
#   --tool-call-parser qwen3_coder \
#   --reasoning-parser qwen3 \
#   --enable-chunked-prefill \
#   --enable-prefix-caching \
#   --max-num-seqs 8 \
#   --max-num-batched-tokens 16384 \
#   --attention-backend TRITON_ATTN \
#   --disable-custom-all-reduce \
#   --async-scheduling \
#   > "$VLLM_LOG" 2>&1 &
# VLLM_PID=$!

# wait_for_port 9071 180 "vllm-prod YaRN" || { cleanup $VLLM_PID; }

# if check_port 9071; then
#     echo -n "  List models: "
#     curl -sf http://localhost:9071/v1/models | python3 -c "import json,sys; print([m['id'] for m in json.load(sys.stdin).get('data',[])]) 2>/dev/null" && pass "vllm-prod YaRN /v1/models" || fail "vllm-prod YaRN /v1/models"
# fi

# cleanup $VLLM_PID
# sleep 5
# echo ""

# ─── 测试 3: qwopus-prod (不带 YaRN) ────────────────────────
echo "═══ Test 3: qwopus-prod (standard) ═══"
cd "$DEPLOY_DIR/qwopus-prod"
source "$DEPLOY_DIR/vllm-prod/.venv/bin/activate"

MODEL="/home/xuefeiz2/models/Qwopus3.6-27B-v2-FP8"
CHAT_TEMPLATE="$MODEL/chat_template.jinja"

nohup vllm serve "$MODEL" \
  --host 0.0.0.0 --port 9072 \
  --chat-template "$CHAT_TEMPLATE" \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 200000 \
  --trust-remote-code \
  --gpu-memory-utilization 0.85 \
  --kv-cache-dtype fp8 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 4 \
  --max-num-batched-tokens 8392 \
  --attention-backend TRITON_ATTN \
  --disable-custom-all-reduce \
  --async-scheduling \
  > "$QWOPUS_LOG" 2>&1 &
QWOPUS_PID=$!

wait_for_port 9072 180 "qwopus-prod" || { cleanup $QWOPUS_PID; }

if check_port 9072; then
    echo -n "  List models: "
    curl -sf http://localhost:9072/v1/models | python3 -c "import json,sys; print([m['id'] for m in json.load(sys.stdin).get('data',[])]) 2>/dev/null" && pass "qwopus /v1/models" || fail "qwopus /v1/models"
fi

cleanup $QWOPUS_PID
sleep 5
echo ""

# ─── 测试 4: qwopus-prod (带 YaRN) ──────────────────────────
echo "═══ Test 4: qwopus-prod (YaRN 384K) ═══"
cd "$DEPLOY_DIR/qwopus-prod"
source "$DEPLOY_DIR/vllm-prod/.venv/bin/activate"

nohup vllm serve "$MODEL" \
  --host 0.0.0.0 --port 9072 \
  --chat-template "$CHAT_TEMPLATE" \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 393216 \
  --rope-scaling '{"type":"yarn","factor":1.5,"original_max_position_embeddings":262144}' \
  --trust-remote-code \
  --gpu-memory-utilization 0.85 \
  --kv-cache-dtype fp8 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 4 \
  --max-num-batched-tokens 8392 \
  --attention-backend TRITON_ATTN \
  --disable-custom-all-reduce \
  --async-scheduling \
  > "$QWOPUS_LOG" 2>&1 &
QWOPUS_PID=$!

wait_for_port 9072 180 "qwopus-prod YaRN" || { cleanup $QWOPUS_PID; }

if check_port 9072; then
    echo -n "  List models: "
    curl -sf http://localhost:9072/v1/models | python3 -c "import json,sys; print([m['id'] for m in json.load(sys.stdin).get('data',[])]) 2>/dev/null" && pass "qwopus YaRN /v1/models" || fail "qwopus YaRN /v1/models"
fi

cleanup $QWOPUS_PID
sleep 3
echo ""

# ─── 后置: 恢复 qwen35b ────────────────────────────────────
echo "═══ Cleanup: Restart qwen35b ═══"
echo -n "  Restart qwen35b on :9070? [y/N] "
read -r ans
if [ "$ans" = "y" ]; then
    $DEPLOY_DIR/qwen35b-prod/qwen35b start 2>/dev/null && pass "qwen35b restarted"
fi

# ─── 总结 ───────────────────────────────────────────────────
echo ""
echo "═══════════════════════════════════════════════════"
echo "  测试完成: $(date '+%H:%M:%S')"
echo "  通过: $PASS  失败: $FAIL"
echo "═══════════════════════════════════════════════════"
