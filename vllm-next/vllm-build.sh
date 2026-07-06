#!/usr/bin/env bash
# vllm-build.sh — vLLM 增量编译入口
#
# 模式 (argv $1):
#   (空)        → daemon 模式 (循环跑 Step 2~8,所有 step 之间依次走)
#   step-N      → 前台跑 Step N 一次,成功即 exit
#   from-N      → 前台跑 Step N..8,出错即 exit
#   help / -h   → 打印帮助
#
# 状态文件: ~/.local/state/vllm-build/next_step  (单调递增; "DONE" = 全部完成)
# 日志:     ~/.local/state/vllm-build/build.log
#
# 本脚本默认会跑在 systemd --user 下 (Type=simple), 也可手动前台调试。
# 网络错误自动指数退避 (cp 用 300s 上限,前台用 60s 上限);
# 非网络错误一律 exit, 交给 systemd Restart=on-failure 或前台用户。
#
set -u

# ─── Constants ──────────────────────────────────────────────
HOME_DIR="${HOME:-/home/xuefeiz2}"
SRC_DIR="${VLLM_SRC_DIR:-$HOME_DIR/3rd/llm_inference/vllm}"
VENV_DIR="${VLLM_VENV_DIR:-$HOME_DIR/deploy/vllm-next/.venv}"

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
step_cmake_config() {
    log "Step 2/8: cmake --preset release (TRITON_KERNELS_SRC_DIR=local)"
    cd "$SRC_DIR" || fatal "src dir missing: $SRC_DIR"

    # Auto-detect MLIR_DIR (needed by triton_kernels) if package installed
    # Sort by version descending to prefer newer MLIR (triton_kernels v3.5.1 needs MLIR 20)
    mlir_cfg=$(find /usr /usr/local -name MLIRConfig.cmake -type f 2>/dev/null | sort -V -r | head -1)
    if [ -n "$mlir_cfg" ]; then
        export MLIR_DIR="$(dirname "$mlir_cfg")"
        log "  MLIR_DIR=$MLIR_DIR (auto-detected)"
    else
        log "  MLIR not found — cmake will error if triton_kernels needs it"
    fi

    # No rm needed: cmake --preset release detects changes and reconfigures automatically.

    TRITON_KERNELS_SRC_DIR="$SRC_DIR/.deps/triton_kernels-src" \
    TORCH_CUDA_ARCH_LIST="12.0" \
    CMAKE_BUILD_PARALLEL_LEVEL=2 \
    cmake --preset release -DVLLM_ATTENTION_BACKEND=FLASHINFER \
        >> "$LOG_FILE" 2>&1
}

step_build_target() {
    local target=$1
    local desc=$2
    log "Step $desc: cmake --build cmake-build-release --target $target -j2 (MAX_JOBS=2)"
    cd "$SRC_DIR" || fatal "src dir missing"
    MAX_JOBS=2 cmake --build cmake-build-release --target "$target" -j2 \
        >> "$LOG_FILE" 2>&1
}

step_3() { step_build_target _C_stable_libtorch "3/8 (build _C_stable_libtorch)"; }
step_4() { step_build_target _moe_C_stable_libtorch "4/8 (build _moe_C_stable_libtorch)"; }
step_5() { step_build_target _deep_gemm_C       "5/8 (build _deep_gemm_C)"; }
step_6() { step_build_target cumem_allocator    "6/8 (build cumem_allocator)"; }

step_7() {
    log "Step 7/8: cmake --build cmake-build-release --target install -j2"
    cd "$SRC_DIR" || fatal "src dir missing"
    MAX_JOBS=2 cmake --build cmake-build-release --target install -j2 \
        >> "$LOG_FILE" 2>&1
}

step_8() {
    log "Step 8/8: pip install -e . --no-build-isolation (into $VENV_DIR)"
    cd "$SRC_DIR" || fatal "src dir missing"
    local PYTHON
    if [ -x "$VENV_DIR/bin/python" ]; then
        PYTHON="$VENV_DIR/bin/python"
    else
        log "WARN: venv missing at $VENV_DIR; falling back to system python"
        PYTHON=python3
    fi
    VLLM_USE_PRECOMPILED=1 "$PYTHON" -m pip install -e . --no-build-isolation \
        >> "$LOG_FILE" 2>&1
}

# Step name → function name
declare -A STEP_FN=(
    [2]=step_cmake_config
    [3]=step_3
    [4]=step_4
    [5]=step_5
    [6]=step_6
    [7]=step_7
    [8]=step_8
)

run_step() {
    # $1 = step number to run.
    # Sets next_step = N+1 on success, exits with non-zero on failure.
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
            if [ "$next" -gt 8 ]; then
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

# ─── Pre-flight (all modes) ────────────────────────────────
[ -d "$SRC_DIR" ] || fatal "vLLM source dir not found: $SRC_DIR (set VLLM_SRC_DIR to override)"
if [ ! -x "$VENV_DIR/bin/python" ]; then
    log "WARN: $VENV_DIR/bin/python missing — Step 8 will fall back to system python"
fi

MODE="${1:-daemon}"

# ─── MODE: single step (foreground) ──────────────────────────
if [[ "$MODE" =~ ^step-([2-8])$ ]]; then
    n="${BASH_REMATCH[1]}"
    RETRY_BASE=2
    RETRY_CAP=60            # short cap for foreground
    run_step "$n"
    rc=$?
    if [ "$rc" -eq 0 ]; then
        log "Foreground step-$n completed. Next: vllm-build-step $((n+1))  (or vllm-build-start)"
    fi
    exit "$rc"
fi

# ─── MODE: from step N onwards (foreground) ──────────────────
if [[ "$MODE" =~ ^from-([2-8])$ ]]; then
    n="${BASH_REMATCH[1]}"
    log "Foreground mode: running step ${n} → 8"
    RETRY_BASE=2
    RETRY_CAP=120
    while [ "$n" -le 8 ]; do
        run_step "$n" || exit $?
        n=$((n+1))
    done
    log "Foreground from-$MODE complete. All 8 steps done."
    exit 0
fi

# ─── MODE: help ─────────────────────────────────────────────
if [ "$MODE" = "help" ] || [ "$MODE" = "-h" ] || [ "$MODE" = "--help" ]; then
    cat <<EOF
Usage: vllm-build.sh [mode]

Modes:
  (no arg)        daemon:  loop steps 2→8 forever (used by systemd)
  step-N          foreground: run only step N (N in 2..8). Exit when done.
  from-N          foreground: run step N..8 sequentially. Exit at first hard failure.
  help            show this message

State: $STATE_FILE
Log:   $LOG_FILE
EOF
    exit 0
fi

# ─── MODE: daemon (loop forever) ─────────────────────────────
if [ "$MODE" != "daemon" ]; then
    log "ERROR: unknown mode '$MODE' — valid: daemon step-N from-N help"
    exit 1
fi

RETRY_BASE=5
RETRY_CAP=300

current="$(cat "$STATE_FILE" 2>/dev/null || echo 2)"

if [ "$current" = "DONE" ]; then
    log "STATE: DONE — daemon has nothing to do"
    exit 0
fi

if ! [[ "$current" =~ ^[0-9]+$ ]] || [ "$current" -lt 2 ] || [ "$current" -gt 8 ]; then
    log "WARN: state=$current — resetting to 2"
    current=2
    set_next_step 2
fi

log "Daemon mode: starting from next_step = $current"

while [ "$current" -le 8 ]; do
    run_step "$current" || exit $?  # non-zero → systemd Restart=on-failure
    current=$(cat "$STATE_FILE")
    [ "$current" = "DONE" ] && { log "All steps done"; exit 0; }
done
