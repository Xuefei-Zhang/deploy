#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════
# crash-capture-gdb.sh — 用 GDB 兜底跑 NVFP4 Step 6
#
# 当 MarlinNvFp4 kernel 在 C++ 层 abort/segfault 时，
# GDB 会在信号发生的第一时间抓住 backtrace。
#
# 输出:
#   /tmp/nvfp4-step-test/step-6-gdb-bt.txt   — 完整 backtrace
#   /tmp/nvfp4-step-test/cuda-crash-dump/     — CUDA crash dump (如生成)
# ═══════════════════════════════════════════════════════════════

set -eu
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

TEST_DIR="/tmp/nvfp4-step-test"
mkdir -p "$TEST_DIR"

# ─── 1. 启用 core dump ────────────────────────────────────
ulimit -c unlimited 2>/dev/null || true

# ─── 2. 设置 CUDA crash dump ──────────────────────────────
export CUDA_COREDUMP=1
export CUDA_ENABLE_COREDUMP=1
export CUDA_COREDUMP_FILE="/tmp/nvfp4-step-test/cuda-coredump.%p"
export CUDA_COREDUMP_LEVEL=3         # 最详细
export VLLM_USE_PRECOMPILED_FUSED_MOE=1

# ─── 3. CUDA_LAUNCH_BLOCKING ── 将 CUDA kernel 改为同步启动 ─────
#     把 hang 转化为可读的 crash/error，而不是无限等待
export CUDA_LAUNCH_BLOCKING=1

# ─── 4. 确保 venv 激活 ────────────────────────────────────
source "$SCRIPT_DIR/.venv/bin/activate"

# ─── 5. 清掉 faulthandler 旧日志 ──────────────────────────
rm -f /tmp/nvfp4-faulthandler-crash.log

# ─── 6. 用 GDB 运行 Step 6（带 timeout 保护）───────────────
# GDB batch 模式:
#   - 程序 crash (SIGSEGV/SIGABRT/SIGILL/SIGFPE) → GDB 自动停 → 执行 bt
#   - SIGALRM/SIGUSR1/SIGUSR2 不干扰 (Python 内部使用)
#   - 程序正常退出 → GDB 直接 quit, 不需要 bt
#   - timeout 60: 如果进程挂起超过 60 秒，强制终止并打印已收集的信息

PYTHON_BIN=$(which python3)
OUTFILE="$TEST_DIR/step-6-gdb-bt.txt"

echo "" | tee -a "$OUTFILE"
echo "══════════════════════════════════════════════════" | tee -a "$OUTFILE"
echo "  NVFP4 Step 6 — GDB crash capture (w/ timeout 60)" | tee -a "$OUTFILE"
echo "  Time: $(date -Iseconds)" | tee -a "$OUTFILE"
echo "══════════════════════════════════════════════════" | tee -a "$OUTFILE"
echo "" | tee -a "$OUTFILE"

# timeout 包装: 60 秒后自动 kill, 即使进程 hang 也能获得部分信息
# GDB 在 -batch 模式下被 SIGTERM 后会打印当前线程状态(如果有)
timeout 60 gdb -batch -return-child-result \
    -ex "set pagination off" \
    -ex "set print thread-events on" \
    -ex "set print frame-arguments all" \
    -ex "handle SIGALRM pass nostop noprint" \
    -ex "handle SIGUSR1 pass nostop noprint" \
    -ex "handle SIGUSR2 pass nostop noprint" \
    -ex "handle SIGSEGV stop print" \
    -ex "handle SIGABRT stop print" \
    -ex "handle SIGILL stop print" \
    -ex "handle SIGFPE stop print" \
    -ex "handle SIGBUS stop print" \
    -ex "handle SIGTERM stop print" \
    -ex "run" \
    -ex "echo \\n\\n══════════ CRASH CAPTURED ══════════\\n" \
    -ex "echo \\n--- Signal info ---\\n" \
    -ex "info signals" \
    -ex "echo \\n--- Backtrace (current thread) ---\\n" \
    -ex "bt full" \
    -ex "echo \\n--- Backtrace (all threads) ---\\n" \
    -ex "thread apply all bt full" \
    -ex "echo \\n--- Register dump ---\\n" \
    -ex "info registers" \
    -ex "echo \\n--- CUDA state (if any) ---\\n" \
    -ex "echo (CUDA debug info not available through GDB)\\n" \
    -ex "echo \\n══════════ END CRASH REPORT ══════════\\n" \
    -ex "quit" \
    --args "$PYTHON_BIN" nvfp4-step-test.py --step 6 --to 6 \
    2>&1 | tee "$OUTFILE"

EXIT_CODE=$?

echo "" | tee -a "$OUTFILE"
echo "GDB exit code: $EXIT_CODE (124 = timeout 60s hit)" | tee -a "$OUTFILE"

# ─── 7. 检查 faulthandler 日志 ────────────────────────────
if [ -f /tmp/nvfp4-faulthandler-crash.log ] && [ -s /tmp/nvfp4-faulthandler-crash.log ]; then
    echo "" >> "$OUTFILE"
    echo "=== faulthandler output ===" >> "$OUTFILE"
    cat /tmp/nvfp4-faulthandler-crash.log >> "$OUTFILE"
fi

# ─── 8. 收集 CUDA crash dump ─────────────────────────────
CUDADUMP_DIR="$TEST_DIR/cuda-crash-dump"
mkdir -p "$CUDADUMP_DIR"
for f in /tmp/nvfp4-step-test/cuda-coredump.*; do
    if [ -f "$f" ]; then
        mv "$f" "$CUDADUMP_DIR/"
        echo "CUDA core dump saved: $CUDADUMP_DIR/$(basename $f)" | tee -a "$OUTFILE"
    fi
done

# ─── 9. 汇总 ──────────────────────────────────────────────
# 如果 timeout 触发 (exit 124), 还尝试获取最后的 CUDA 状态
echo "" | tee -a "$OUTFILE"
if [ $EXIT_CODE -eq 124 ]; then
    echo "⚠  进程被 timeout 终止 (60s hang 保护)" | tee -a "$OUTFILE"
    echo "  当时 GPU 状态:" | tee -a "$OUTFILE"
    nvidia-smi --query-gpu=index,name,memory.used,memory.total,utilization.gpu --format=csv -i 0 2>/dev/null \
        | tee -a "$OUTFILE" || true
fi
echo "" | tee -a "$OUTFILE"
echo "" | tee -a "$OUTFILE"
echo "══════════════════════════════════════════════════" | tee -a "$OUTFILE"
if [ $EXIT_CODE -eq 0 ]; then
    echo "  ✅ Step 6 completed successfully!" | tee -a "$OUTFILE"
else
    echo "  ❌ Step 6 CRASHED (exit code: $EXIT_CODE)" | tee -a "$OUTFILE"
    echo "  Backtrace saved: $OUTFILE" | tee -a "$OUTFILE"
fi
echo "══════════════════════════════════════════════════" | tee -a "$OUTFILE"

exit $EXIT_CODE
