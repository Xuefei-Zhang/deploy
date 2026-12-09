#!/usr/bin/env bash
# model-ready-check.sh — Check if local LLM inference stack is ready for Agent work
#
# Checks port 9070 (vLLM backend) and port 15721 (LiteLLM proxy).
# If either is down, attempts a two-phase auto-restore.
#
# Exit codes:
#   0 — both ports healthy (or restored successfully)
#   1 — restore failed (caller should escalate)
#
# Usage:
#   bash scripts/model-ready-check.sh              # Full check + auto-restore
#   bash scripts/model-ready-check.sh --check-only # Only check, no restore

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")"/.. && pwd)"
BACKEND_PORT=9070
PROXY_PORT=15721
# 9070 开机默认模型 (单占用者)。换默认模型时只需改这里。
# 2026-08-27: vllm_fp8 -> qwen38_fp8 -> 2026-10-15: sglang_coder390_mixed
# 2026-12-09: sglang_coder390_mixed -> sglang_qwen4_nvfp4 (Qwen4-35B-A3B-NVFP4 +
# DFlash2 成为开机默认, 对外 served name 仍为 Qwen3.6-27B-FP8)
DEFAULT_MODEL_CLI="${DEFAULT_MODEL_CLI:-sglang_qwen4_nvfp4}"
CHECK_ONLY=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --check-only) CHECK_ONLY=true; shift ;;
        *) echo "Unknown option: $1"; exit 1 ;;
    esac
done

log() {
    echo "[$(date -u +%H:%M:%S)] $*"
}

# ── Health checks (reuse existing health_check.py) ──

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

# ── Phase 0: Quick check ──

log "Checking model readiness..."

backend_ok=false
proxy_ok=false

if check_backend; then
    log "Backend (port $BACKEND_PORT): healthy"
    backend_ok=true
else
    log "Backend (port $BACKEND_PORT): unhealthy"
fi

if check_proxy; then
    log "Proxy (port $PROXY_PORT): healthy"
    proxy_ok=true
else
    log "Proxy (port $PROXY_PORT): unhealthy"
fi

if $backend_ok && $proxy_ok; then
    log "Model stack ready"
    exit 0
fi

# ── Restore ──

if $CHECK_ONLY; then
    log "Check-only mode — not attempting restore"
    exit 1
fi

log "Model stack not ready — attempting two-phase restore..."

# Phase 1: Offload + restart vLLM (this also triggers register_litellm for proxy)
log "Phase 1: Restarting $DEFAULT_MODEL_CLI..."
"$DEFAULT_MODEL_CLI" stop 2>/dev/null || true
sleep 5
"$DEFAULT_MODEL_CLI" start 2>/dev/null || true

# Wait for vLLM to become healthy (up to 120s)
log "Waiting for vLLM on port $BACKEND_PORT (max 120s)..."
for i in $(seq 1 24); do
    sleep 5
    if check_backend; then
        log "Backend recovered (${i} checks)"
        backend_ok=true
        break
    fi
    if [[ $i -eq 24 ]]; then
        log "Backend restore failed after 120s"
        exit 1
    fi
done

# Phase 2: Verify proxy independently
# Note: $DEFAULT_MODEL_CLI start calls register_litellm but it's non-fatal, so proxy may still be down
log "Phase 2: Verifying proxy on port $PROXY_PORT..."
for i in $(seq 1 12); do
    sleep 5
    if check_proxy; then
        log "Proxy recovered (${i} checks)"
        proxy_ok=true
        break
    fi
    if [[ $i -lt 12 ]]; then
        continue
    fi
done

if $proxy_ok; then
    log "Model stack fully restored"
    exit 0
fi

# Proxy still down — force restart LiteLLM
log "Proxy not recovered — force restarting LiteLLM..."
bash "$REPO_ROOT/proxy-switch/start-litellm.sh" --force --no-config 2>/dev/null || true

for i in $(seq 1 12); do
    sleep 5
    if check_proxy; then
        log "Proxy recovered after force restart (${i} checks)"
        exit 0
    fi
done

log "Proxy restore failed after 60s — escalating"
exit 1
