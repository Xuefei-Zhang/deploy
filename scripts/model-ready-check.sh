#!/usr/bin/env bash
# model-ready-check.sh — Check if local LLM inference stack is ready for Agent work
#
# Checks port 9070 (vLLM backend) and port 15721 (LiteLLM proxy).
# Automatic recovery is handled by watchdog.sh.
#
# Exit codes:
#   0 — both ports healthy
#   1 — stack not ready or invalid invocation
#
# Usage:
#   bash scripts/model-ready-check.sh
#   bash scripts/model-ready-check.sh --check-only # Backward-compatible alias

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")"/.. && pwd)"
BACKEND_PORT=9070
PROXY_PORT=15721

while [[ $# -gt 0 ]]; do
    case "$1" in
        --check-only) shift ;;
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

log "Model stack not ready"
exit 1
