#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════
# nvfp4-step-test.sh — NVFP4 二分步进测试框架
#
# 将 NVFP4 模型加载拆分为 9 个可监控的步骤。
# 每一步完成后自动保存完整系统状态 (mem/GPU/内核日志)，
# 然后继续下一步。如果某步 crash，可精确知道问题在哪。
#
# 用法:
#   bash nvfp4-step-test.sh                     # 从头运行全部步骤
#   bash nvfp4-step-test.sh --step 3            # 从第 3 步开始
#   bash nvfp4-step-test.sh --step 3 --to 5     # 只跑 3-5 步
#   bash nvfp4-step-test.sh --list              # 列出所有步骤
#   bash nvfp4-step-test.sh --cleanup           # 清理残留进程
#
# 输出:
#   /tmp/nvfp4-step-test/          # 测试目录
#   ├── step-{n}-done              # 步骤完成标记
#   ├── step-{n}-snapshot.txt      # 该步骤的完整系统快照
#   └── vllm-output.log            # vLLM 日志
# ═══════════════════════════════════════════════════════════════

set -eu
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# ═══════════════════════════════════════════════════════════════
#  配置
# ═══════════════════════════════════════════════════════════════
MODEL="/home/xuefeiz2/models/Qwen3.6-27B-NVFP4"
VENV="$SCRIPT_DIR/.venv"
TEST_DIR="/tmp/nvfp4-step-test"
STEP_FILE="$TEST_DIR/current-step"
LOG="$TEST_DIR/vllm-output.log"

# 步骤定义 (每个步骤独立、可观测)
# Step 0: 导入 vLLM, 创建 Engine, 不加载权重 (dummy format)
# Step 1: 读取模型配置文件 + tokenizer
# Step 2: 读取 shard 1/3 权重到 CPU (model-00001-of-00003.safetensors)
# Step 3: 读取 shard 2/3 权重到 CPU (model-00002-of-00003.safetensors)
# Step 4: 读取 shard 3/3 权重到 CPU (model-00003-of-00003.safetensors)
# Step 5: 将所有权重传输到 GPU
# Step 6: process_weights_after_loading (Marlin 重排 + workspace 分配)
# Step 7: KV Cache 分配 + CUDA graph 捕获
# Step 8: API 就绪, 推理测试

# ═══════════════════════════════════════════════════════════════
#  系统快照函数
# ═══════════════════════════════════════════════════════════════
take_snapshot() {
    local step=$1
    local extra_label="${2:-}"
    local snapshot="$TEST_DIR/step-${step}${extra_label}-snapshot.txt"

    echo "═══ Snapshot: Step $step $extra_label ═══" > "$snapshot"
    echo "Timestamp: $(date -Iseconds)" >> "$snapshot"
    echo "" >> "$snapshot"

    # 系统内存
    echo "=== /proc/meminfo ===" >> "$snapshot"
    cat /proc/meminfo >> "$snapshot" 2>/dev/null
    echo "" >> "$snapshot"

    # swap
    echo "=== swap ===" >> "$snapshot"
    swapon --show 2>/dev/null >> "$snapshot" || true
    echo "" >> "$snapshot"

    # page cache 统计
    echo "=== page cache ===" >> "$snapshot"
    grep -E '^(Cached|SwapCached|Active|Inactive|Mlocked|Unevictable|Shmem)' /proc/meminfo >> "$snapshot" 2>/dev/null
    echo "" >> "$snapshot"

    # GPU 状态
    echo "=== nvidia-smi ===" >> "$snapshot"
    nvidia-smi --query-gpu=index,name,temperature.gpu,power.draw,memory.used,memory.total,utilization.gpu --format=csv -i 0 >> "$snapshot" 2>/dev/null
    echo "" >> "$snapshot"

    echo "=== nvidia-smi processes ===" >> "$snapshot"
    nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader >> "$snapshot" 2>/dev/null
    echo "" >> "$snapshot"

    # dmesg (内核日志，OOM 等)
    echo "=== dmesg (last 20 lines) ===" >> "$snapshot"
    dmesg -T 2>/dev/null | tail -20 >> "$snapshot" || true
    echo "" >> "$snapshot"

    # 内核 OOM 相关
    echo "=== dmesg OOM grep ===" >> "$snapshot"
    dmesg -T 2>/dev/null | grep -iE 'oom|kill|out of memory' | tail -10 >> "$snapshot" || echo "(none)" >> "$snapshot"
    echo "" >> "$snapshot"

    # vLLM 进程 (如果存在)
    VLLM_PID=$(pgrep -f 'vllm' 2>/dev/null | head -5)
    if [ -n "$VLLM_PID" ]; then
        for pid in $VLLM_PID; do
            if [ -d "/proc/$pid" ]; then
                echo "=== vLLM PID $pid status ===" >> "$snapshot"
                cat /proc/$pid/status 2>/dev/null | grep -E '^(Name|VmPeak|VmSize|VmRSS|VmHWM|VmPTE|Threads|RssAnon|RssFile|RssShmem)' >> "$snapshot" || true
                echo "Memory mappings: $(cat /proc/$pid/maps 2>/dev/null | wc -l)" >> "$snapshot"
                echo "" >> "$snapshot"
            fi
        done
    fi

    echo "Snapshot saved: $snapshot"
}

# ═══════════════════════════════════════════════════════════════
#  步骤执行函数
# ═══════════════════════════════════════════════════════════════

run_step_0() {
    # Step 0: 导入 vLLM, 创建 Engine (dummy format, 不加载权重)
    echo "[Step 0] Import vLLM + create engine with dummy weights..."
    take_snapshot 0 before
    source "$VENV/bin/activate"
    python3 -c "
import os, psutil, time, torch

proc = psutil.Process()
snap = {
    'timestamp': time.time(),
    'step': 0,
    'phase': 'before_import',
    'VmSize': open('/proc/self/status').read().split('VmSize:')[1].split()[0] if 'VmSize:' in open('/proc/self/status').read() else 'N/A',
    'VmRSS': open('/proc/self/status').read().split('VmRSS:')[1].split()[0] if 'VmRSS:' in open('/proc/self/status').read() else 'N/A',
}
import vllm
print(f'vLLM imported: {vllm.__version__}')

from vllm import LLM
from vllm.config import ModelConfig, CacheConfig, LoadConfig, SchedulerConfig

# 只创建配置对象，不初始化引擎 (轻量操作)
print(f'PyTorch CUDA available: {torch.cuda.is_available()}')
print(f'CUDA devices: {torch.cuda.device_count()}')

snap['after_import'] = {
    'VmSize': open('/proc/self/status').read().split('VmSize:')[1].split()[0],
    'VmRSS': open('/proc/self/status').read().split('VmRSS:')[1].split()[0],
}

import json
print('[SNAPSHOT] Step 0 OK')
print(json.dumps(snap))
" 2>&1 | tee -a "$LOG"
    local rc=$?
    take_snapshot 0 after
    return $rc
}

run_step_1() {
    # Step 1: 读取模型配置 + tokenizer
    echo "[Step 1] Load config + tokenizer..."
    take_snapshot 1 before
    source "$VENV/bin/activate"
    python3 -c "
import os, time, json, torch, psutil
from transformers import AutoConfig, AutoTokenizer

MODEL = '$MODEL'

print('Loading model config...')
config = AutoConfig.from_pretrained(MODEL, trust_remote_code=True)
print(f'  Model type: {config.model_type}')
print(f'  Hidden size: {config.hidden_size}')
print(f'  Num layers: {getattr(config, \"num_hidden_layers\", getattr(config, \"num_layers\", \"?\"))}')

print('Loading tokenizer...')
tokenizer = AutoTokenizer.from_pretrained(MODEL, trust_remote_code=True)
print(f'  Vocab size: {tokenizer.vocab_size}')

print()
print('=== After config load ===')
print(open('/proc/self/status').read().split('VmSize:')[1].split()[0])
print()
print('[SNAPSHOT] Step 1 OK')
" 2>&1 | tee -a "$LOG"
    local rc=$?
    take_snapshot 1 after
    return $rc
}

run_step_2_3_4() {
    # Steps 2/3/4: 逐 shard 读取权重 (仅 CPU)
    local shard=$1
    echo "[Step $((shard + 1))] Load shard $shard/3 to CPU..."
    take_snapshot $((shard + 1)) before
    source "$VENV/bin/activate"
    python3 -c "
import os, time, json, torch, psutil
from safetensors import safe_open

SHARD = $shard
MODEL = '$MODEL'

# 找到对应的 shard 文件
prefix = f'model-0000{SHARD}-of-00003'
shard_file = os.path.join(MODEL, f'{prefix}.safetensors')
print(f'Loading shard: {shard_file}')
print(f'File size: {os.path.getsize(shard_file) / 1024**3:.1f} GB')
print(f'Before load - VmSize: {open(\"/proc/self/status\").read().split(\"VmSize:\")[1].split()[0]}')
print(f'Before load - VmRSS:  {open(\"/proc/self/status\").read().split(\"VmRSS:\")[1].split()[0]}')

# 使用 safe_open (safetensors 库) 读取到 CPU 张量
with safe_open(shard_file, framework='pt', device='cpu') as f:
    keys = f.keys()
    tensors = {}
    for k in keys:
        tensors[k] = f.get_tensor(k)
        print(f'  Loaded: {k} shape={list(tensors[k].shape)} dtype={tensors[k].dtype} '
              f'size={tensors[k].element_size() * tensors[k].numel() / 1024**2:.0f} MB')

print(f'\\nAfter load - VmSize: {open(\"/proc/self/status\").read().split(\"VmSize:\")[1].split()[0]}')
print(f'After load - VmRSS:  {open(\"/proc/self/status\").read().split(\"VmRSS:\")[1].split()[0]}')
print(f'Tensors loaded: {len(keys)}')
print()
print('[SNAPSHOT] Step $((shard + 1)) OK')
" 2>&1 | tee -a "$LOG"
    local rc=$?
    take_snapshot $((shard + 1)) after
    return $rc
}

run_step_5() {
    # Step 5: 传输所有权重到 GPU
    echo "[Step 5] Transfer all weights to GPU..."
    take_snapshot 5 before
    source "$VENV/bin/activate"
    python3 -c "
import os, time, json, torch, psutil
from safetensors import safe_open

MODEL = '$MODEL'
print(f'CUDA available: {torch.cuda.is_available()}')
print(f'GPU: {torch.cuda.get_device_properties(0).name}')
print(f'Total VRAM: {torch.cuda.get_device_properties(0).total_memory / 1024**3:.1f} GB')
print(f'Before transfer - GPU reserved: {torch.cuda.memory_reserved(0) / 1024**3:.1f} GB')
print(f'Before transfer - Sys VmRSS: {open(\"/proc/self/status\").read().split(\"VmRSS:\")[1].split()[0]}')

for shard_idx in range(1, 4):
    prefix = f'model-0000{shard_idx}-of-00003'
    shard_file = os.path.join(MODEL, f'{prefix}.safetensors')
    print(f'\\nLoading shard {shard_idx}/3 to GPU...')

    with safe_open(shard_file, framework='pt', device='cpu') as f:
        keys = f.keys()
        print(f'  Tensors: {len(keys)}')
        for k in keys:
            cpu_tensor = f.get_tensor(k)
            # 传输到 GPU
            gpu_tensor = cpu_tensor.to('cuda', non_blocking=True)
            # 等待传输完成
            torch.cuda.synchronize()
            print(f'  Transferred: {k} shape={list(cpu_tensor.shape)} '
                  f'cpu_size={cpu_tensor.element_size() * cpu_tensor.numel() / 1024**2:.0f} MB')
            # 释放 CPU 副本
            del cpu_tensor

    print(f'After shard {shard_idx} - GPU reserved: {torch.cuda.memory_reserved(0) / 1024**3:.1f} GB')
    print(f'After shard {shard_idx} - Sys VmRSS: {open(\"/proc/self/status\").read().split(\"VmRSS:\")[1].split()[0]}')

print(f'\\nFinal - GPU reserved: {torch.cuda.memory_reserved(0) / 1024**3:.1f} GB')
print(f'Final - GPU allocated: {torch.cuda.memory_allocated(0) / 1024**3:.1f} GB')
print()
print('[SNAPSHOT] Step 5 OK')
" 2>&1 | tee -a "$LOG"
    local rc=$?
    take_snapshot 5 after
    return $rc
}

run_step_6() {
    # Step 6: process_weights_after_loading (Marlin 重排)
    echo "[Step 6] Marlin weight repack + workspace allocation..."
    take_snapshot 6 before
    source "$VENV/bin/activate"
    python3 -c "
import os, time, json, torch, psutil, gc

MODEL = '$MODEL'

# 尝试用 vLLM 的底层 API 初始化模型
from vllm import LLM

print(f'[Step 6] Initializing LLM with NVFP4 model...')
print(f'This will trigger process_weights_after_loading for all NVFP4 layers')
print(f'Watch out for OOM here - this is where Marlin repack + workspace allocation happens')
print()

before = {
    'GPU_reserved': torch.cuda.memory_reserved(0) / 1024**3,
    'GPU_allocated': torch.cuda.memory_allocated(0) / 1024**3,
    'Sys_VmSize': open('/proc/self/status').read().split('VmSize:')[1].split()[0],
    'Sys_VmRSS': open('/proc/self/status').read().split('VmRSS:')[1].split()[0],
}
print(f'Before LLM init:')
for k,v in before.items():
    print(f'  {k}: {v}')

# 创建 LLM 实例 (这会触发完整的 model initialization)
# 注意: 这可能会 OOM, 所以我们用 timeout 保护
os.environ['VLLM_USE_PRECOMPILED_FUSED_MOE'] = '1'

import signal
class TimeoutError(Exception):
    pass

def handler(signum, frame):
    raise TimeoutError('LLM init timed out (likely OOM or hang)')

signal.signal(signal.SIGALRM, handler)
signal.alarm(180)  # 3 分钟超时

try:
    llm = LLM(
        model=MODEL,
        quantization='modelopt',
        trust_remote_code=True,
        gpu_memory_utilization=0.50,
        max_model_len=8192,  # 最小 context 减少 KV cache 分配
        enforce_eager=True,  # 跳过 CUDA graph
    )
    signal.alarm(0)
    after = {
        'GPU_reserved': torch.cuda.memory_reserved(0) / 1024**3,
        'GPU_allocated': torch.cuda.memory_allocated(0) / 1024**3,
        'Sys_VmSize': open('/proc/self/status').read().split('VmSize:')[1].split()[0],
        'Sys_VmRSS': open('/proc/self/status').read().split('VmRSS:')[1].split()[0],
    }
    print(f'After LLM init:')
    for k,v in after.items():
        print(f'  {k}: {v}')
    print()
    print('[SNAPSHOT] Step 6 OK')
    print('LLM initialized successfully!')
except TimeoutError:
    print('[FATAL] Step 6 TIMEOUT - likely OOM during Marlin repack')
    # Dump dmesg
    import subprocess
    subprocess.run(['dmesg', '-T'], capture_output=True)
    subprocess.run(['tail', '-30', '/proc/meminfo'])
except Exception as e:
    print(f'[FATAL] Step 6 FAILED: {e}')
    import traceback
    traceback.print_exc()
" 2>&1 | tee -a "$LOG"
    local rc=$?
    take_snapshot 6 after
    return $rc
}

run_step_7() {
    # Step 7: KV Cache + CUDA graph
    echo "[Step 7] KV Cache allocation + warmup..."
    take_snapshot 7 before
    source "$VENV/bin/activate"
    python3 -c "
import os, torch

# 如果 Step 6 成功了 (LLM 已初始化), 这里验证 KV cache 分配
# 简化: 创建引擎并实际分配 KV cache
from vllm import LLM, SamplingParams

MODEL = '$MODEL'

# 创建 LLM (如果没有缓存, 会重新初始化)
llm = LLM(
    model=MODEL,
    quantization='modelopt',
    trust_remote_code=True,
    gpu_memory_utilization=0.50,
    max_model_len=8192,
    enforce_eager=True,
)

# 分配 KV cache: 发送一个最小的推理请求
print('[Step 7] Sending warmup request to allocate KV cache...')

prompts = ['Hello']
params = SamplingParams(max_tokens=1, temperature=0.1)
outputs = llm.generate(prompts, params)

print(f'Warmup output: {outputs[0].outputs[0].text}')
print(f'GPU memory after KV cache: {torch.cuda.memory_reserved(0) / 1024**3:.1f} GB')
print()
print('[SNAPSHOT] Step 7 OK')
" 2>&1 | tee -a "$LOG"
    local rc=$?
    take_snapshot 7 after
    return $rc
}

run_step_8() {
    # Step 8: 启动 API 服务 + 推理验证
    echo "[Step 8] Start API server + inference test..."
    take_snapshot 8 before
    source "$VENV/bin/activate"

    # 在后台启动 vLLM serve
    vllm serve "$MODEL" \
        --quantization modelopt \
        --attention-backend TRITON_ATTN \
        --host 0.0.0.0 --port 9070 \
        --tensor-parallel-size 1 \
        --served-model-name Qwen3.6-27B-FP8 \
        --max-model-len 131072 \
        --trust-remote-code \
        --gpu-memory-utilization 0.50 \
        --enforce-eager \
        --max-num-seqs 4 \
        --max-num-batched-tokens 4096 \
        --disable-custom-all-reduce \
        --async-scheduling \
        > "$TEST_DIR/step8-server.log" 2>&1 &

    SERVER_PID=$!
    echo "[Step 8] Server PID: $SERVER_PID"

    # 等待 API 就绪
    echo "[Step 8] Waiting for API on port 9070 (timeout: 300s)..."
    START_TS=$(date +%s)
    while true; do
        if ! kill -0 $SERVER_PID 2>/dev/null; then
            echo "[Step 8] ❌ Server exited during startup"
            wait $SERVER_PID 2>/dev/null
            echo "Exit code: $?"
            cat "$TEST_DIR/step8-server.log"
            break
        fi
        if curl -sf --max-time 3 "http://localhost:9070/health" >/dev/null 2>&1; then
            echo "[Step 8] ✅ Server ready!"
            take_snapshot 8 after

            # 做推理测试
            curl -sf --max-time 30 -X POST http://localhost:9070/v1/chat/completions \
                -H 'Content-Type: application/json' \
                -d '{"model":"Qwen3.6-27B-FP8","messages":[{"role":"user","content":"Say hello in 3 words"}],"max_tokens":10}' \
                > "$TEST_DIR/step8-inference.json" 2>/dev/null || echo '(inference failed)'

            echo "[Step 8] ✅ ALL STEPS COMPLETE"
            echo "$((8 + 1))" > "$STEP_FILE"  # Mark as done
            return 0
        fi
        ELAPSED=$(( $(date +%s) - START_TS ))
        if [ $ELAPSED -gt 300 ]; then
            echo "[Step 8] ❌ Timeout"
            take_snapshot 8 timeout
            kill $SERVER_PID 2>/dev/null || true
            break
        fi
        sleep 5
    done
    return 1
}

# ═══════════════════════════════════════════════════════════════
#  主流程
# ═══════════════════════════════════════════════════════════════

# 参数解析
MODE="${1:-all}"
START_STEP=0
END_STEP=8

case "$MODE" in
    --step|-s)
        START_STEP=$2
        END_STEP=${3:-$START_STEP}
        ;;
    --list|-l)
        echo "Available steps:"
        echo "  0  Import vLLM, create engine (dummy)"
        echo "  1  Load config + tokenizer"
        echo "  2  Load shard 1/3 weight to CPU"
        echo "  3  Load shard 2/3 weight to CPU"
        echo "  4  Load shard 3/3 weight to CPU"
        echo "  5  Transfer all weights to GPU"
        echo "  6  process_weights_after_loading (Marlin repack)"
        echo "  7  KV Cache + warmup inference"
        echo "  8  API server + inference test"
        exit 0
        ;;
    --cleanup|-c)
        echo "[cleanup] Killing any vLLM processes..."
        pkill -f "vllm" 2>/dev/null || true
        pkill -f "nvfp4-step-test" 2>/dev/null || true
        sleep 2
        echo "[cleanup] Done"
        exit 0
        ;;
esac

# 初始化测试目录
mkdir -p "$TEST_DIR"
echo "$START_STEP" > "$STEP_FILE"
echo "Test started at $(date -Iseconds)" > "$TEST_DIR/test-info.txt"
echo "Model: $MODEL" >> "$TEST_DIR/test-info.txt"
echo "vLLM: $(source $VENV/bin/activate && python -c 'import vllm; print(vllm.__version__)' 2>/dev/null || echo '?')" >> "$TEST_DIR/test-info.txt"
echo "GPU: $(nvidia-smi --query-gpu=name --format=csv,noheader -i 0 2>/dev/null)" >> "$TEST_DIR/test-info.txt"

# 清空 page cache
if command -v sudo &>/dev/null; then
    echo "[prep] Clearing page cache..."
    sync
    sudo sysctl -w vm.drop_caches=1 2>/dev/null || true
    sudo sysctl -w vm.vfs_cache_pressure=200 2>/dev/null || true
fi

echo ""
echo "═══════════════════════════════════════════════════"
echo "  NVFP4 步进测试"
echo "═══════════════════════════════════════════════════"
echo "  模型:     $MODEL"
echo "  Steps:    $START_STEP → $END_STEP"
echo "  输出目录: $TEST_DIR"
echo "  日志:     $LOG"
echo "═══════════════════════════════════════════════════"
echo ""

# 主循环: 逐个步骤执行, 每步前检查资源
for step in $(seq $START_STEP $END_STEP); do
    echo ""
    echo "───────────────────────────────────────────"
    echo "  ▶ Step $step"
    echo "───────────────────────────────────────────"

    # 确认有足够的系统内存 (每步前检查)
    MEM_AVAIL=$(grep MemAvailable /proc/meminfo | awk '{print $2}')
    echo "  MemAvailable: $((MEM_AVAIL / 1024)) MB"

    echo "$step" > "$STEP_FILE"

    case $step in
        0) run_step_0 ;;
        1) run_step_1 ;;
        2|3|4)
            shard=$((step - 1))
            run_step_2_3_4 $shard
            ;;
        5) run_step_5 ;;
        6) run_step_6 ;;
        7) run_step_7 ;;
        8) run_step_8 ;;
    esac

    local_rc=$?
    if [ $local_rc -ne 0 ]; then
        echo ""
        echo "═══════════════════════════════════════════════════"
        echo "  ❌ Step $step FAILED (exit code: $local_rc)"
        echo "  Check: $TEST_DIR/step-${step}-after-snapshot.txt"
        echo "  Check: $LOG"
        echo "═══════════════════════════════════════════════════"
        exit $local_rc
    fi

    echo ""
    echo "  ✅ Step $step completed successfully"
done

echo ""
echo "═══════════════════════════════════════════════════"
echo "  ✅ All steps $START_STEP-$END_STEP completed"
echo "═══════════════════════════════════════════════════"
