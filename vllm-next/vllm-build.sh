#!/usr/bin/env bash
# vllm-build.sh — vLLM 增量编译入口
#
# 基于 2026-07-06 成功编译经验重构。
#
# 模式 (argv $1):
#   (空)        → daemon 模式 (循环跑 Step 2~6, 所有 step 之间依次走)
#   step-N      → 前台跑 Step N 一次,成功即 exit
#   from-N      → 前台跑 Step N..6,出错即 exit
#   rebuild      → 重置状态到 Step 2, 重新完整编译
#   verify       → 验证编译产物是否可用
#   help / -h   → 打印帮助
#
# 状态文件: ~/.local/state/vllm-build/next_step  (单调递增; "DONE" = 全部完成)
# 日志:     ~/.local/state/vllm-build/build.log
#
# 本脚本默认会跑在 systemd --user 下 (Type=simple), 也可手动前台调试。
# 网络错误自动指数退避 (daemon 用 300s 上限,前台用 60s 上限);
# 非网络错误一律 exit, 交给 systemd Restart=on-failure 或前台用户。
#
# 核心原则:
#   1. NEVER rm -rf cmake-build-release/ (删除 2.7GB 依赖)
#   2. 增量编译直接用 cmake --build, 不需要重新 cmake configure
#   3. triton_kernels 是纯 Python 包, 不需要编译 C++ MLIR
#
set -u

# ─── Constants ──────────────────────────────────────────────
HOME_DIR="${HOME:-/home/xuefeiz2}"
SRC_DIR="${VLLM_SRC_DIR:-$HOME_DIR/3rd/llm_inference/vllm}"
VENV_DIR="${VLLM_VENV_DIR:-$HOME_DIR/deploy/vllm-next/.venv}"
BUILD_DIR="$SRC_DIR/cmake-build-release"

STATE_DIR="${XDG_STATE_HOME:-$HOME_DIR/.local/state}/vllm-build"
STATE_FILE="$STATE_DIR/next_step"
LOG_FILE="$STATE_DIR/build.log"

mkdir -p "$STATE_DIR"
[ ! -f "$LOG_FILE" ] && : > "$LOG_FILE"

# ─── Helpers ────────────────────────────────────────────────
log()    { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_FILE"; }
fatal()  { log "FATAL: $*"; exit 1; }

is_network_error() {
    tail -n 80 "$LOG_FILE" 2>/dev/null \
        | grep -iE 'gnutls_handshake|TLS connection was non-properly terminated|FetchContent.*Failed|Connection timed out|unable to access|Could not resolve host|fatal: unable to access|Network is unreachable' \
        >/dev/null 2>&1
}

set_next_step() {
    echo "$1" > "$STATE_FILE"
    log "STATE: next_step = $1"
}

# ─── Step implementations ──────────────────────────────────
# Step 2: CMake configure (only needed on first build or CMakeLists changes)
step_cmake_config() {
    log "Step 2/5: cmake --preset release"
    cd "$SRC_DIR" || fatal "src dir missing: $SRC_DIR"

    # Auto-detect MLIR_DIR
    mlir_cfg=$(find /usr /usr/local -name MLIRConfig.cmake -type f 2>/dev/null | sort -V -r | head -1)
    if [ -n "$mlir_cfg" ]; then
        export MLIR_DIR="$(dirname "$mlir_cfg")"
        log "  MLIR_DIR=$MLIR_DIR (auto-detected)"
    else
        log "  MLIR not found — cmake will error if needed"
    fi

    TRITON_KERNELS_SRC_DIR="$SRC_DIR/.deps/triton_kernels-src" \
    TORCH_CUDA_ARCH_LIST="12.0" \
    CMAKE_BUILD_PARALLEL_LEVEL=2 \
    cmake --preset release -DVLLM_ATTENTION_BACKEND=FLASHINFER \
        >> "$LOG_FILE" 2>&1
}

# Step 3: Full build — compile ALL targets and install
# This is the main workhorse. Uses -j2 to avoid OOM (30GB RAM, flash-attn is ~8GB peak).
step_build_all() {
    log "Step 3/5: cmake --build --target install -j2 (ALL targets)"
    cd "$SRC_DIR" || fatal "src dir missing"
    [ -d "$BUILD_DIR" ] || fatal "build dir missing: $BUILD_DIR (run Step 2 first)"

    MAX_JOBS=2 cmake --build "$BUILD_DIR" --target install -j2 \
        >> "$LOG_FILE" 2>&1
}

# Step 4: Install Python runtime dependencies
step_pip_deps() {
    log "Step 4/5: Install Python runtime dependencies"
    cd "$SRC_DIR" || fatal "src dir missing"
    local PYTHON
    if [ -x "$VENV_DIR/bin/python" ]; then
        PYTHON="$VENV_DIR/bin/python"
    else
        log "WARN: venv missing at $VENV_DIR; falling back to system python"
        PYTHON=python3
    fi

    # common.txt has the bulk of deps
    "$PYTHON" -m pip install -r requirements/common.txt \
        >> "$LOG_FILE" 2>&1 || true

    # cuda.txt has CUDA-specific deps (install without deps to avoid conflicts)
    "$PYTHON" -m pip install -r requirements/cuda.txt --no-deps \
        >> "$LOG_FILE" 2>&1 || true
}

# Step 5: Ensure .pth file is set up and verify
step_pth_and_verify() {
    log "Step 5/5: Setup .pth and verify"

    # Create .pth file if not exists
    local pth_dir="$VENV_DIR/lib/python3.12/site-packages"
    local pth_file="$pth_dir/vllm.pth"
    mkdir -p "$pth_dir"
    if [ ! -f "$pth_file" ]; then
        echo "$SRC_DIR" > "$pth_file"
        log "  Created $pth_file -> $SRC_DIR"
    else
        log "  .pth file already exists: $pth_file"
    fi

    # Verify
    local PYTHON="$VENV_DIR/bin/python"
    if [ ! -x "$PYTHON" ]; then
        PYTHON=python3
    fi
    "$PYTHON" -c "import vllm; print('vllm version:', vllm.__version__)" 2>&1 \
        | tee -a "$LOG_FILE"
}

# Step name → function name
declare -A STEP_FN=(
    [2]=step_cmake_config
    [3]=step_build_all
    [4]=step_pip_deps
    [5]=step_pth_and_verify
)

run_step() {
    local n=$1
    local fn="${STEP_FN[$n]:-}"
    if [ -z "$fn" ]; then
        fatal "no step function defined for step $n"
    fi

    log "─────────────────────────────────────"
    log "▶ Run step $n/${#STEP_FN[@]} (foreground)"
    log "─────────────────────────────────────"

    retry_wait="$RETRY_BASE"
    cap="$RETRY_CAP"
    attempt=1

    while true; do
        if "$fn"; then
            local next=$((n+1))
            if [ "$next" -gt 5 ]; then
                set_next_step DONE
                log "✓ All steps done — state = DONE"
                return 0
            fi
            set_next_step "$next"
            return 0
        fi

        if is_network_error; then
            log "  Network error detected. Retry in ${retry_wait}s (attempt $attempt)"
            sleep "$retry_wait"
            retry_wait=$(( retry_wait * 2 ))
            [ "$retry_wait" -gt "$cap" ] && retry_wait="$cap"
            attempt=$((attempt + 1))
        else
            log "✗ Step $n FAILED with non-network error"
            log "  Inspect: tail -n 200 $LOG_FILE"
            return 2
        fi
    done
}

# ─── Verify command ─────────────────────────────────────────
do_verify() {
    local PYTHON="$VENV_DIR/bin/python"
    [ ! -x "$PYTHON" ] && PYTHON=python3

    echo "=== vLLM Build Verification ==="
    echo ""

    # Check .so files
    echo ".so files in vLLM source:"
    find "$SRC_DIR/vllm" -name "*.abi3.so" -o -name "*cpython*.so" 2>/dev/null | while read -r f; do
        size=$(stat -c%s "$f" 2>/dev/null || echo "?")
        echo "  $(basename "$f") ($size bytes)"
    done

    echo ""
    echo "Python imports:"
    "$PYTHON" -c "
import vllm
print(f'  vllm: {vllm.__version__}')
try:
    from vllm import _C_stable_libtorch
    print('  _C_stable_libtorch: OK')
except ImportError as e:
    print(f'  _C_stable_libtorch: FAIL ({e})')
try:
    import torch
    print(f'  torch: {torch.__version__}')
except ImportError as e:
    print(f'  torch: FAIL ({e})')
"
    echo ""
    echo "Build dir: $BUILD_DIR"
    [ -d "$BUILD_DIR" ] && echo "  Status: exists" || echo "  Status: MISSING"
}

# ─── Pre-flight (all modes) ────────────────────────────────
[ -d "$SRC_DIR" ] || fatal "vLLM source dir not found: $SRC_DIR (set VLLM_SRC_DIR to override)"
if [ ! -x "$VENV_DIR/bin/python" ]; then
    log "WARN: $VENV_DIR/bin/python missing — will fall back to system python"
fi

MODE="${1:-daemon}"

# ─── MODE: verify ───────────────────────────────────────────
if [ "$MODE" = "verify" ]; then
    do_verify
    exit 0
fi

# ─── MODE: rebuild ──────────────────────────────────────────
if [ "$MODE" = "rebuild" ]; then
    log "Full rebuild: resetting state to Step 2"
    set_next_step 2
    log "State reset. Run 'vllm-build-start' or 'vllm-build-from 2' to begin."
    exit 0
fi

# ─── MODE: single step (foreground) ──────────────────────────
if [[ "$MODE" =~ ^step-([2-5])$ ]]; then
    n="${BASH_REMATCH[1]}"
    RETRY_BASE=2
    RETRY_CAP=60
    run_step "$n"
    rc=$?
    if [ "$rc" -eq 0 ]; then
        log "Foreground step-$n completed. Next: vllm-build-step $((n+1))  (or vllm-build-start)"
    fi
    exit "$rc"
fi

# ─── MODE: from step N onwards (foreground) ──────────────────
if [[ "$MODE" =~ ^from-([2-5])$ ]]; then
    n="${BASH_REMATCH[1]}"
    log "Foreground mode: running step ${n} → 5"
    RETRY_BASE=2
    RETRY_CAP=120
    while [ "$n" -le 5 ]; do
        run_step "$n" || exit $?
        n=$((n+1))
    done
    log "Foreground from-$MODE complete. All 5 steps done."
    exit 0
fi

# ─── MODE: help ─────────────────────────────────────────────
if [ "$MODE" = "help" ] || [ "$MODE" = "-h" ] || [ "$MODE" = "--help" ]; then
    cat <<EOF
Usage: vllm-build.sh [mode]

Modes:
  (no arg)        daemon:  loop steps 2→5 (used by systemd)
  step-N          foreground: run only step N (N in 2..5)
  from-N          foreground: run step N..5 sequentially
  rebuild         reset state to Step 2 (full rebuild)
  verify          verify build artifacts and imports
  help            show this message

Steps:
  2  cmake --preset release (configure)
  3  cmake --build --target install -j2 (compile ALL targets)
  4  pip install -r requirements/ (Python deps)
  5  .pth setup + verify

Incremental build (after modifying .cu files):
  cd ~/3rd/llm_inference/vllm
  cmake --build cmake-build-release --target install -j2

State: $STATE_FILE
Log:   $LOG_FILE
EOF
    exit 0
fi

# ─── MODE: daemon (loop forever) ─────────────────────────────
if [ "$MODE" != "daemon" ]; then
    log "ERROR: unknown mode '$MODE' — valid: daemon step-N from-N rebuild verify help"
    exit 1
fi

RETRY_BASE=5
RETRY_CAP=300

current="$(cat "$STATE_FILE" 2>/dev/null || echo 2)"

if [ "$current" = "DONE" ]; then
    log "STATE: DONE — daemon has nothing to do"
    exit 0
fi

if ! [[ "$current" =~ ^[0-9]+$ ]] || [ "$current" -lt 2 ] || [ "$current" -gt 5 ]; then
    log "WARN: state=$current — resetting to 2"
    current=2
    set_next_step 2
fi

log "Daemon mode: starting from next_step = $current"

while [ "$current" -le 5 ]; do
    run_step "$current" || exit $?
    current=$(cat "$STATE_FILE")
    [ "$current" = "DONE" ] && { log "All steps done"; exit 0; }
done
