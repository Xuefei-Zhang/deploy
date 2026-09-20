#!/usr/bin/env bash
# start-litellm.sh — Start LiteLLM Advanced proxy with auto-detect and rollback
#
# Usage:
#   ./start-litellm.sh              # Start (detects backend automatically)
#   ./start-litellm.sh --port 15721 # Custom proxy port
#   ./start-litellm.sh --force      # Kill anything on the port first
#   ./start-litellm.sh --stop       # Stop LiteLLM, optionally restore cc-switch
#   ./start-litellm.sh --status     # Show current state
#
# Always tests health before declaring "up". Rollback on failure.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROXY_PORT=15721
LITELLM_PORT=15721
PROMETHEUS_PORT=9604
TEMPLATE="${SCRIPT_DIR}/litellm-proxy-config.template.yaml"
CONFIG="${SCRIPT_DIR}/litellm-proxy-config.yaml"
LOG="/tmp/litellm-advanced.log"
PID_FILE="/tmp/litellm-advanced.pid"
BACKUP_PID_FILE="/tmp/cc-switch-legacy.pid"
FORCE=false
STOP=false
RESTORE_CC=false
NO_CONFIG=false
# ── Colors ──
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
ok()     { echo -e "${GREEN}[✓] $1${NC}" | tee -a "$LOG"; }
error()  { echo -e "${RED}[✗] $1${NC}" | tee -a "$LOG"; }
warn()   { echo -e "${YELLOW}[!] $1${NC}" | tee -a "$LOG"; }
info()   { echo -e "${BLUE}[i] $1${NC}" | tee -a "$LOG"; }

# ── Parse args ──
while [[ $# -gt 0 ]]; do
    case "$1" in
        --port|-p)  PROXY_PORT="$2"; LITELLM_PORT="$2"; shift 2 ;;
        --force)    FORCE=true; shift ;;
        --stop)     STOP=true; shift ;;
        --restore)  RESTORE_CC=true; shift ;;
        --status|-s)
            if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
                ok "LiteLLM Advanced proxy running (PID $(cat "$PID_FILE")) on port $LITELLM_PORT"
                # Check what backend it's pointing to
                python3 -c "
import sys; sys.path.insert(0, '$SCRIPT_DIR')
from core.backend_detect import detect
info = detect(9070)
print(f'       Backend: {info.engine} model={info.model}')
"
            else
                error "LiteLLM Advanced proxy NOT running"
                if [[ -f "$BACKUP_PID_FILE" ]] && kill -0 "$(cat "$BACKUP_PID_FILE")" 2>/dev/null; then
                    ok "cc-switch legacy proxy is running (PID $(cat "$BACKUP_PID_FILE"))"
                else
                    error "No proxy layer detected"
                fi
            fi
            exit 0
            ;;
        --help|-h)
            cat <<EOF
Usage: $0 [options]

Options:
  --port <n>       Proxy port (default: 15721)
  --force          Kill anything on the port first
  --stop           Stop LiteLLM proxy
  --restore        After stop, restart cc-switch
  --no-config      Skip config regeneration (use existing config)
  --status, -s     Show current proxy state
  --help, -h       Show this help
EOF
            exit 0
            ;;
        --no-config)  NO_CONFIG=true; shift ;;
        *) error "Unknown option: $1"; exit 1 ;;
    esac
done

# ── Stop mode ──
if $STOP; then
    if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
        warn "Stopping LiteLLM Advanced proxy (PID $(cat "$PID_FILE"))..."
        kill "$(cat "$PID_FILE")" 2>/dev/null || true
        sleep 2
        # Force kill if still alive
        fuser -k "$LITELLM_PORT/tcp" 2>/dev/null || true
        rm -f "$PID_FILE"
        ok "LiteLLM proxy stopped"
    else
        info "LiteLLM proxy not running"
    fi

    if $RESTORE_CC; then
        warn "Restoring cc-switch proxy..."
        systemctl --user restart cc-switch-proxy.service 2>/dev/null || \
            python3 "$SCRIPT_DIR/cc-switch-proxy.py" --port "$PROXY_PORT" --upstream "http://localhost:9070" &
        sleep 2
        ok "cc-switch proxy restored on port $PROXY_PORT"
    fi
    exit 0
fi

# ── Pre-flight checks ──
if [[ ! -f "$CONFIG" ]]; then
    error "Config not found: $CONFIG"
    exit 1
fi

# Prefer the venv binary (has all deps, e.g. backoff); fall back to PATH.
# Bare PATH litellm resolved to a system Python missing 'backoff' → crash on start.
LITELLM_BIN=""
if [[ -x "/home/xuefeiz2/.venv/bin/litellm" ]]; then
    LITELLM_BIN="/home/xuefeiz2/.venv/bin/litellm"
elif command -v litellm &>/dev/null; then
    LITELLM_BIN="$(command -v litellm)"
else
    error "litellm CLI not found. Install with: pip install litellm"
    exit 1
fi

# ── Auto-detect backend and generate config ──
if $NO_CONFIG; then
    info "Skipping config regeneration (--no-config set)"
    BACKEND_MODEL=$(grep -m1 'model: openai/\|model: anthropic/' "$CONFIG" | sed 's/.*openai\///;s/.*anthropic\///' | sed 's/"//g')
    info "Using existing config with backend model: $BACKEND_MODEL"
else
    info "Detecting backend model on port 9070..."
    python3 "${SCRIPT_DIR}/core/generate-litellm-config.py" --template "${TEMPLATE}" --output "${CONFIG}"
    # Read back the detected model for display
    BACKEND_MODEL=$(grep -m1 'model: openai/\|model: anthropic/' "$CONFIG" | sed 's/.*openai\///;s/.*anthropic\///' | sed 's/"//g')
    info "Config generated with backend model: $BACKEND_MODEL"
fi

# ── Health check ──
wait_for_port() {
    local port=$1
    local timeout=$2
    local desc=$3
    local elapsed=0
    while [[ $elapsed -lt $timeout ]]; do
        if curl -sf --max-time 2 -H "Authorization: Bearer sk-litellm-proxy" "http://localhost:$port/health" >/dev/null 2>&1 || \
           curl -sf --max-time 2 -H "Authorization: Bearer sk-litellm-proxy" "http://localhost:$port/v1/models" >/dev/null 2>&1; then
            ok "$desc is ready (${elapsed}s)"
            return 0
        fi
        sleep 1
        elapsed=$((elapsed + 1))
    done
    error "$desc did not start within ${timeout}s"
    return 1
}

# ── Kill existing processes on the port ──
if $FORCE; then
    warn "Force mode: killing anything on port $LITELLM_PORT..."
    fuser -k "$LITELLM_PORT/tcp" 2>/dev/null || true
    fuser -k "$PROMETHEUS_PORT/tcp" 2>/dev/null || true
    sleep 2
fi

# ── Start LiteLLM ──
info "Starting LiteLLM Advanced proxy..."
info "  Port:        $LITELLM_PORT"
info "  Config:      $CONFIG"
info "  Prometheus:  $PROMETHEUS_PORT"
info "  Log:         $LOG"

# Save cc-switch PID if running for potential rollback
if [[ -f "/tmp/cc-switch-proxy.pid" ]]; then
    cp /tmp/cc-switch-proxy.pid "$BACKUP_PID_FILE"
fi

"$LITELLM_BIN" \
    --config "$CONFIG" \
    --port "$LITELLM_PORT" \
    --host 0.0.0.0 \
    --drop_params \
    2>&1 | tee -a "$LOG" &

LITELLM_PID=$!
echo "$LITELLM_PID" > "$PID_FILE"
info "LiteLLM started (PID $LITELLM_PID)"

# ── Wait for health ──
if wait_for_port "$LITELLM_PORT" 30 "LiteLLM proxy"; then
    # Verify /model/info is accessible
    MODEL_COUNT=$(curl -sf "http://localhost:$LITELLM_PORT/model/info" 2>/dev/null | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    print(len(d.get('data', [])))
except:
    print(0)
" 2>/dev/null || echo "0")

    ok "LiteLLM Advanced proxy UP — $MODEL_COUNT models registered"
    info ""
    info "Endpoints:"
    info "  /v1/models      — model list (OpenAI-compatible)"
    info "  /model/info     — model details"
    info "  /logs           — request log (Web UI)"
    info "  /dashboard      — admin dashboard"
    info "  /spend          — token/spend tracking"
    info "  /metrics        — Prometheus metrics (port $PROMETHEUS_PORT)"
    info "  /health         — health check"
    info ""
    info "Test with:"
    info "  curl -H 'Authorization: Bearer sk-litellm-proxy' \\"
    info "       http://localhost:$LITELLM_PORT/v1/chat/completions \\"
    info "       -d '{\"model\":\"claude-opus-4-8\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":10}'"
    info ""
    info "To stop: $0 --stop"
    info "To stop + restore cc-switch: $0 --stop --restore"
else
    error "LiteLLM proxy failed to start!"
    error "Check log: $LOG"

    # Auto-rollback
    warn "Triggering rollback to cc-switch..."
    kill "$LITELLM_PID" 2>/dev/null || true
    rm -f "$PID_FILE"

    if $FORCE || [[ ! -f "/tmp/cc-switch-proxy.pid" ]]; then
        systemctl --user restart cc-switch-proxy.service 2>/dev/null || \
            python3 "$SCRIPT_DIR/cc-switch-proxy.py" --port "$PROXY_PORT" --upstream "http://localhost:9070" &
        sleep 2
        if curl -sf --max-time 3 "http://localhost:$PROXY_PORT/v1/models" >/dev/null 2>&1; then
            ok "Rollback successful: cc-switch proxy is running"
        else
            error "Rollback failed — cc-switch also unavailable"
        fi
    else
        ok "Rollback: cc-switch proxy preserved"
    fi
    exit 1
fi
