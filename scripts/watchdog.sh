#!/usr/bin/env bash
# watchdog.sh — Service watchdog for deploy topology
#
# Monitors vLLM (port 9070) and LiteLLM proxy (port 15721).
# Auto-recovers unexpected outages. Respects user-initiated stops.
#
# Usage:
#   bash scripts/watchdog.sh              # Run in foreground
#   bash scripts/watchdog.sh --daemon     # Run as daemon (background)
#   bash scripts/watchdog.sh --check      # One-shot health check
#   bash scripts/watchdog.sh --reset-all  # Reset full stack (vLLM → proxy)
#   bash scripts/watchdog.sh --offload    # Offload current model
#
# Exit codes:
#   0 — all healthy
#   1 — one or more unhealthy (check-only mode)
#   2 — internal error

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")"/.. && pwd)"
cd "$REPO_ROOT"

BACKEND_PORT=9070
PROXY_PORT=15721
CHECK_INTERVAL=30
MAX_RESTARTS=3
RESTART_DELAY=30
# 加载预算（秒）：从模型单元进入 active 起算，这么久之内 9070 不响应一律当作
# 「还在加载」，只等待、不 stop+start。
#
# 2026-12-08 起取代旧的 BOOT_GRACE（420s，按 /proc/uptime 算）。旧判据的致命点：
# 它量的是「开机多久」，而该量的是「这个单元加载多久」。2026-12-06 开机实测
# 856s 才 ready，而宽限在 T+420s 就到期 —— T+479s 判死并 stop+start，白读 197s
# 权重（见 docs/deploy-lifecycle.md §3.1）。
# 预算是安全阀而不是宽限期：卡死的单元超过它仍会被回收。
# 实测冷启 856s，给 2x 余量。
MODEL_LOAD_BUDGET=1800
DESIRED_STATE_FILE="/tmp/.deploy-desired-state"
CURRENT_MODEL_FILE="/tmp/.deploy-current-model"
WATCHDOG_PID_FILE="/tmp/.deploy-watchdog.pid"
LOG_FILE="/tmp/deploy-watchdog.log"
# 开机加载窗口的观测记录。boot-load-profile.py 只在「有新的 ready 标记」时才
# 真正解析日志，否则走快速路径静默退出，所以每 30 s 调一次几乎不花钱。
BOOT_PROFILE_LOG="/tmp/deploy-boot-profile.log"
BOOT_PROFILE_PID=""
BOOT_PROFILE_PID_MODEL=""
# FALLBACK list of model CLIs the watchdog may restore. The authoritative
# list is YAML-derived at runtime (deploylib.models.known_cli_names); this
# array is only consulted when that import fails. The currently-running
# model is self-learned from the live backend (detect_current_model) and
# recorded in CURRENT_MODEL_FILE. Hardcoding-only here caused the
# 2026-10-15 incident (sglang_coder390_mixed unknown -> silent restore of
# the boot default over a live coder390 load).
KNOWN_MODELS=(vllm_fp8 qwen38 qwen38_fp8 sglang_qwen38 sglang_qwen38_fp8 qwopus qwen35b sglang_coder390_mixed sglang_coder390_1m sglang_qwen4_nvfp4 sglang_qwen38_nvfp4 qwen25-14b-1m qwen35-9b freetoken basalt_qwen4_nvfp4)

# Parse arguments
MODE="run"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --daemon) MODE="daemon"; shift ;;
        --check) MODE="check"; shift ;;
        --reset-all) MODE="reset-all"; shift ;;
        --offload) MODE="offload"; shift ;;
        *) echo "Unknown option: $1"; exit 1 ;;
    esac
done

log() {
    local msg="[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"
    echo "$msg" >> "$LOG_FILE"
    if [[ "$MODE" == "run" || "$MODE" == "check" ]]; then
        echo "$msg"
    fi
}

# ── Desired State Management ──

get_desired_state() {
    if [[ -f "$DESIRED_STATE_FILE" ]]; then
        cat "$DESIRED_STATE_FILE"
    else
        echo "running"  # Default: assume running
    fi
}

set_desired_state() {
    echo "$1" > "$DESIRED_STATE_FILE"
    log "Desired state set to: $1"
}

get_desired_model() {
    # Which model CLI to restore. Defaults to the boot-default model when the
    # recorded file is missing or holds an unknown name.
    if [[ -f "$CURRENT_MODEL_FILE" ]]; then
        local m known k
        m=$(cat "$CURRENT_MODEL_FILE" 2>/dev/null || true)
        # Validate against the YAML-derived CLI list (single source of truth:
        # deploylib.models.known_cli_names). The hardcoded array below is only
        # a fallback for environments where the import fails — it caused the
        # 2026-10-15 incident by missing sglang_coder390_mixed, silently
        # restoring the boot-default model over a live coder390 deployment.
        known=$(python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/deploy-lib')
try:
    from deploylib.models import known_cli_names
    print(' '.join(known_cli_names()))
except Exception:
    print('')
" 2>/dev/null || true)
        if [[ -n "$known" ]]; then
            for k in $known; do
                if [[ "$m" == "$k" ]]; then
                    echo "$m"
                    return 0
                fi
            done
        else
            for k in "${KNOWN_MODELS[@]}"; do
                if [[ "$m" == "$k" ]]; then
                    echo "$m"
                    return 0
                fi
            done
        fi
    fi
    # No valid runtime selection. Follow the systemd boot unit, including
    # after /tmp is cleared and before the first successful health check.
    local boot_cli
    boot_cli=$(PYTHONPATH="$REPO_ROOT/deploy-lib" python3 -c '
from deploylib.models import boot_default_profile, is_chain, load_models
models = load_models()
profile = models.get(boot_default_profile(models))
if profile and is_chain(profile):
    print(profile["service"]["cli_name"])
' 2>/dev/null || true)
    echo "${boot_cli:-basalt_qwen4_nvfp4}"
}

# ── Current-Model Detection (self-learning) ──

detect_current_model() {
    # Identify which model CLI owns the live backend on port 9070.
    # Strategy: match the serving process cmdline against each profile's
    # engine-anchored pgrep_pattern from the YAMLs (single source of truth,
    # longest pattern wins — deploylib.models.detect_cli_name).
    #
    # 2026-10-15: the previous /v1/models "root"-field fallback misread the
    # SERVED NAME (every profile serves the fixed alias Qwen3.6-27B-FP8), so
    # Coder390 was recorded as vllm_fp8 — the watchdog would have resurrected
    # a different model on the next outage. The cmdline carries the real path;
    # matching it needs no /proc/*/fd access (works under ProtectSystem).
    # 同机会同时跑聊天链路和 RAG 嵌入 sidecar（9075，kind: embedding）。
    # 只取 head -1 会随机认到 sidecar，而 sidecar 不是可切换链路 ——
    # detect_cli_name 会跳过这类 profile，所以这里逐个试，取第一个认得出的。
    local cmdlines out
    cmdlines=$(pgrep -af 'sglang serve|vllm serve|llama-server|ft serve|basalt --serve --model' 2>/dev/null | head -5 || true)
    [[ -z "$cmdlines" ]] && return 1
    out=$(python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/deploy-lib')
from deploylib.models import detect_cli_name
for line in sys.stdin:
    name = detect_cli_name(line.strip())
    if name:
        print(name)
        break
" <<< "$cmdlines" 2>/dev/null) || return 1
    [[ -z "$out" ]] && return 1
    echo "$out"
}

record_current_model() {
    # Refresh the recorded model while the backend is healthy, so the watchdog
    # always restores whatever was actually running (last-healthy-wins).
    # 2026-08-27: 文件缺失时也必须写入 —— 旧逻辑只在"与当前记录不同"时写,
    # 但文件缺失时 get_desired_model 返回默认值, 若默认值恰好等于在跑模型,
    # 文件永远写不进去, 重启后 watchdog 只能靠硬编码默认值恢复。
    local m
    if m=$(detect_current_model); then
        if [[ ! -f "$CURRENT_MODEL_FILE" ]] || [[ "$(get_desired_model)" != "$m" ]]; then
            echo "$m" > "$CURRENT_MODEL_FILE"
            log "Current model recorded: $m"
        fi
    fi
}

# ── Boot-window observation ────────────────────────────────────────────────
#
# 每次开机都往 reports/boot-load/load-profile.jsonl 记一条「这一轮启动各阶段
# 花了多久」。这条链路以前是断的，有两个独立的原因：
#
#   1. boot-load-profile.py 的 serve.log 路径写死成旧的 coder390 profile，
#      开机默认换成 sglang-qwen4-nvfp4 之后就一直在profile一份陈年日志；
#   2. SGLang 新版给自己的日志行加了 " PID12345" 前缀，而解析器的正则要求
#      时间戳后面紧跟 "] "，于是所有带 PID 的行全被跳过 —— 窗口能认出来，
#      但 6 个中间阶段全是空的。
#
# 两个都已经修在 scripts/boot-load-profile.py 里（profile 感知 + PID 容忍）。
# 这里负责在每次加载真正完成（引擎打出 "fired up"）之后把它记下来。

current_profile_id() {
    # CLI 名 → profile id（profile 的 YAML 里 service.cli_name 是权威）
    local cli="$1"
    python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/deploy-lib')
from deploylib.models import load_models
for pid, prof in load_models().items():
    if (prof.get('service') or {}).get('cli_name') == '$cli':
        print(pid)
        break
" 2>/dev/null
}

record_boot_profile() {
    # 记录当前链路的这一轮加载窗口。幂等：profiler 自己判断「有没有新记录」，
    # 没有就静默退出；所以这里可以每轮巡检都调。
    local cli pid
    cli=$(detect_current_model) || return 0
    [[ -n "$cli" ]] || return 0

    if [[ "$cli" != "$BOOT_PROFILE_PID_MODEL" ]]; then
        BOOT_PROFILE_PID_MODEL="$cli"
        BOOT_PROFILE_PID=$(current_profile_id "$cli")
    fi
    [[ -n "$BOOT_PROFILE_PID" ]] || return 0

    python3 "${REPO_ROOT}/scripts/boot-load-profile.py" --quiet \
        --profile "$BOOT_PROFILE_PID" >>"$BOOT_PROFILE_LOG" 2>&1 || true
}

# ── Health Checks ──

check_backend() {
    python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/proxy-switch')
from core.health_check import check_backend
r = check_backend($BACKEND_PORT)
sys.exit(0 if r.healthy else 1)
" 2>/dev/null
}

check_proxy() {
    python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/proxy-switch')
from core.health_check import check_proxy_health
r = check_proxy_health($PROXY_PORT)
sys.exit(0 if r.get('healthy', False) else 1)
" 2>/dev/null
}

# ── Recovery Actions ──

# 「这个模型单元还在加载吗」——决定要不要 stop+start。
#
# 判据为什么是「单元 ActiveState + ActiveEnterTimestamp」而不是别的：
#   2026-10-15: 漏掉 sglang-coder390-mixed 时，coder390 冷加载（首次 JIT 编译
#     FP4 kernel >5min）期间 watchdog 认为「无模型在加载」，把开机默认模型拉
#     起来抢 9070，两个加载进程互相 OOM。
#   2026-11-02: 从只查 "activating" 改成 "active|activating"。Type=simple 在
#     start.sh fork 出来那一刻就标 active，根本不等权重加载完（27B 实测 3min11s），
#     旧判据永远漏掉。查「9070 端口通不通」也不行——sglang 先加载后绑端口，加载
#     那几分钟端口是空的。所以唯一可靠的判据是「单元进程活着」，不是「端口已打开」。
#   2026-12-08: 时间判据从「系统 uptime < BOOT_GRACE」改成「该单元进 active 距今
#     多久」。开机多久与加载多久无关：2026-12-06 开机 856s 才 ready，而旧宽限在
#     T+420s 就到期，T+479s 判死并 stop+start，白读 197s 权重。
#     （docs/deploy-lifecycle.md §3.1、§2.1）
#
# 返回，括号里的字符串进日志：
#   0 = 有单元还活着且在预算内        → 只等，不动手
#   1 = 没有任何模型单元活着          → 该动手
#   2 = 有单元活着但已超加载预算      → 按卡死处理，回收它
model_unit_loading() {
    local unit st enter_us now_us elapsed want="" elapsed_out="" rc=1
    now_us=$(awk '{printf "%d", $1 * 1000000}' /proc/uptime)
    [[ "$now_us" =~ ^[0-9]+$ ]] || return 1

    for unit in vllm-fp8 vllm-qwen38 vllm-qwen38-fp8 vllm-qwopus vllm-qwen35b \
                sglang-fp8 sglang-qwen38 sglang-qwen38-fp8 sglang-qwen38-nvfp4 \
                sglang-coder390-mixed sglang-coder390-1m sglang-qwen4-nvfp4 basalt-qwen4-nvfp4; do
        st=$(systemctl --user show -p ActiveState --value "$unit.service" 2>/dev/null || true)
        [[ "$st" == "active" || "$st" == "activating" ]] || continue
        enter_us=$(systemctl --user show -p ActiveEnterTimestampMonotonic \
                    --value "$unit.service" 2>/dev/null || true)
        [[ "$enter_us" =~ ^[0-9]+$ ]] || continue
        # 0 = 还没进过 active（刚 start）。不认它，本轮先放过。
        [[ "$enter_us" -gt 0 ]] || continue
        elapsed=$(( (now_us - enter_us) / 1000000 ))
        # 取「最年轻」的那个单元：同机可能有 sidecar 在跑（9075），它不是链路。
        if [[ -z "$want" || "$elapsed" -lt "$elapsed_out" ]]; then
            want="$unit"; elapsed_out="$elapsed"
        fi
    done

    [[ -n "$want" ]] || return 1
    if [[ "$elapsed_out" -lt "$MODEL_LOAD_BUDGET" ]]; then
        echo "$want ${elapsed_out}s (budget ${MODEL_LOAD_BUDGET}s)"
        return 0
    fi
    echo "$want ${elapsed_out}s (budget ${MODEL_LOAD_BUDGET}s, over)"
    return 2
}

restart_vllm() {
    local model probe gate_rc=0
    model=$(get_desired_model)
    # 单元还活着且没超加载预算 → 只等待，不 stop+start（这是 2026-12-06 那 197s 的直接来源）
    probe=$(model_unit_loading) || gate_rc=$?
    if [[ $gate_rc -eq 0 ]]; then
        log "Model unit still loading — waiting instead of restart ($probe)"
        return 0
    fi
    if [[ $gate_rc -eq 2 ]]; then
        log "Model unit over load budget — recycling ($probe)"
        # 物证：把那个「还在加载但被判定超预算」的窗口记成 abort。
        # 下次看 --all 时它带 (aborted)，一眼能区分「真卡死」和「看走眼」。
        python3 "${REPO_ROOT}/scripts/boot-load-profile.py" --record-abort \
            >/dev/null 2>&1 || true
    fi
    log "Attempting vLLM restart (model=$model)..."
    # CLI stop 会把 desired-state 写成 "stopped"（CLI 的契约）。
    # 恢复路径必须显式改回 "running"，否则 start 失败后 watchdog 会
    # 一直 "skipping recovery" 自我毒害（2026-08-27 13:12 日志实锤）。
    set_desired_state "running"
    "$model" stop 2>/dev/null || true
    set_desired_state "running"
    sleep 5
    "$model" start 2>/dev/null || {
        set_desired_state "running"
        log "ERROR: vLLM start failed (model=$model)"
        return 1
    }

    # Wait for the backend to become healthy.
    # 2026-10-15: 24×5s=120s was tuned for the old ~30B vLLM profile and is
    # shorter than a real cold start of the current default (Coder390 NVFP4:
    # 3 min measured — load_weight ~61s, scheduler/memory-profile ~131s).
    # 2026-12-08: 84×5s=420s was *still* shorter than the measured 856s cold
    # start, so a normal load was reported as "recovery failed". The wait now
    # follows MODEL_LOAD_BUDGET — one constant for "how long a model may load".
    local max_checks=$(( MODEL_LOAD_BUDGET / 5 ))
    for i in $(seq 1 "$max_checks"); do
        sleep 5
        if check_backend; then
            log "Backend recovered (${i} checks)"
            return 0
        fi
    done
    log "ERROR: Backend recovery failed after ${MODEL_LOAD_BUDGET}s"
    return 1
}

restart_proxy() {
    log "Attempting LiteLLM proxy restart..."
    # Regenerate config from current backend model
    python3 "$REPO_ROOT/proxy-switch/core/generate-litellm-config.py" \
        --port "$BACKEND_PORT" \
        --template "$REPO_ROOT/proxy-switch/litellm-proxy-config.template.yaml" \
        --output "$REPO_ROOT/proxy-switch/litellm-proxy-config.yaml" \
        --timeout 10 2>&1

    # Use systemctl to restart — lets systemd be the single process manager
    systemctl --user restart cc-switch-proxy.service 2>/dev/null || {
        log "ERROR: LiteLLM start failed (systemctl restart)"
        return 1
    }

    # Wait for proxy to become healthy
    for i in $(seq 1 12); do
        sleep 5
        if check_proxy; then
            log "Proxy recovered (${i} checks)"
            return 0
        fi
    done
    log "ERROR: Proxy recovery failed after 60s"
    return 1
}

reset_all() {
    log "Resetting full stack..."
    set_desired_state "running"

    # Phase 1: Restart vLLM
    if ! restart_vllm; then
        log "FATAL: vLLM restart failed — aborting"
        return 1
    fi

    # Phase 2: Restart proxy (vllm_fp8 start calls register_litellm, but verify independently)
    if ! check_proxy; then
        if ! restart_proxy; then
            log "FATAL: Proxy restart failed"
            return 1
        fi
    fi

    log "Full stack reset complete"
    return 0
}

offload_model() {
    log "Offloading model..."
    set_desired_state "offloaded"

    # Graceful stop (offload whichever model is currently desired)
    "$(get_desired_model)" stop 2>/dev/null || true
    sleep 5

    # Verify GPU memory released
    local gpu_mem_before gpu_mem_after
    gpu_mem_before=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>/dev/null | head -1 || echo "0")
    gpu_mem_after=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>/dev/null | head -1 || echo "0")

    log "GPU memory: ${gpu_mem_before}MB → ${gpu_mem_after}MB"

    # Clear port
    fuser -k "$BACKEND_PORT"/tcp 2>/dev/null || true

    # Stop proxy too (no point keeping it alive without backend)
    fuser -k "$PROXY_PORT"/tcp 2>/dev/null || true

    log "Model offloaded successfully"
    return 0
}

# ── Watchdog Loop ──

run_watchdog() {
    log "Watchdog started (PID $$, interval ${CHECK_INTERVAL}s)"

    # Write PID file
    echo $$ > "$WATCHDOG_PID_FILE"

    # Trap signals for clean shutdown
    trap 'log "Watchdog shutting down"; rm -f "$WATCHDOG_PID_FILE"; exit 0' SIGTERM SIGINT

    local restart_count=0

    while true; do
        local backend_ok=false
        local proxy_ok=false

        if check_backend; then
            backend_ok=true
            # Learn which model is actually running (updates only on change)
            record_current_model
            # …and keep the boot-window measurement alive (idempotent, cheap)
            record_boot_profile
        fi

        if check_proxy; then
            proxy_ok=true
        fi

        if $backend_ok && $proxy_ok; then
            restart_count=0  # Reset counter on success
            sleep "$CHECK_INTERVAL"
            continue
        fi

        local desired_state
        desired_state=$(get_desired_state)

        # Respect user-initiated stops
        if [[ "$desired_state" == "stopped" || "$desired_state" == "offloaded" ]]; then
            log "Service down but desired state is '$desired_state' — skipping recovery"
            sleep "$CHECK_INTERVAL"
            continue
        fi

        # Attempt recovery
        log "Service degradation detected — backend=$backend_ok, proxy=$proxy_ok, model=$(get_desired_model)"

        if ! $backend_ok; then
            if [[ $restart_count -ge $MAX_RESTARTS ]]; then
                log "Max restarts ($MAX_RESTARTS) reached — escalating"
                cat >> "$REPO_ROOT/.loop/escalations.md" << EOF

## $(date -u +%Y-%m-%dT%H:%M:%SZ)
- **类型**: vLLM 自动恢复失败
- **详情**: 连续 $MAX_RESTARTS 次重启失败
- **处理**: 需要人工介入
- **GPU 内存**: $(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>/dev/null | head -1 || echo "unknown")MB
EOF
                sleep 300  # Wait 5 minutes before retrying
                restart_count=0
                continue
            fi

            if ! restart_vllm; then
                restart_count=$((restart_count + 1))
                sleep "$RESTART_DELAY"
                continue
            fi
        fi

        if ! $proxy_ok; then
            if ! restart_proxy; then
                restart_count=$((restart_count + 1))
                sleep "$RESTART_DELAY"
                continue
            fi
        fi

        restart_count=0  # Reset on success
        sleep "$CHECK_INTERVAL"
    done
}

# ── Mode Dispatch ──

case "$MODE" in
    run)
        run_watchdog
        ;;
    daemon)
        nohup bash "$0" --run >> "$LOG_FILE" 2>&1 &
        echo $$ > "$WATCHDOG_PID_FILE"
        log "Watchdog daemon started (PID $!)"
        ;;
    check)
        local_backend=false
        local_proxy=false

        if check_backend; then
            local_backend=true
            echo "✓ vLLM (port $BACKEND_PORT): healthy"
        else
            echo "✗ vLLM (port $BACKEND_PORT): unhealthy"
        fi

        if check_proxy; then
            local_proxy=true
            echo "✓ LiteLLM (port $PROXY_PORT): healthy"
        else
            echo "✗ LiteLLM (port $PROXY_PORT): unhealthy"
        fi

        echo "  Desired state: $(get_desired_state)"

        if $local_backend && $local_proxy; then
            exit 0
        else
            exit 1
        fi
        ;;
    reset-all)
        if reset_all; then
            echo "✓ Full stack reset complete"
            exit 0
        else
            echo "✗ Full stack reset failed — check $LOG_FILE"
            exit 1
        fi
        ;;
    offload)
        if offload_model; then
            echo "✓ Model offloaded"
            exit 0
        else
            echo "✗ Model offload failed — check $LOG_FILE"
            exit 1
        fi
        ;;
esac
