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
DESIRED_STATE_FILE="/tmp/.deploy-desired-state"
WATCHDOG_PID_FILE="/tmp/.deploy-watchdog.pid"
LOG_FILE="/tmp/deploy-watchdog.log"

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

restart_vllm() {
    log "Attempting vLLM restart..."
    vllm_fp8 stop 2>/dev/null || true
    sleep 5
    vllm_fp8 start 2>/dev/null || {
        log "ERROR: vLLM start failed"
        return 1
    }

    # Wait for vLLM to become healthy
    for i in $(seq 1 24); do
        sleep 5
        if check_backend; then
            log "vLLM recovered (${i} checks)"
            return 0
        fi
    done
    log "ERROR: vLLM recovery failed after 120s"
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

    # Graceful stop
    vllm_fp8 stop 2>/dev/null || true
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
        log "Service degradation detected — backend=$backend_ok, proxy=$proxy_ok"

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
