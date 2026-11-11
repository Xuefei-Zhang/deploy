#!/usr/bin/env bash
# dsh-web-boot.sh — launch the DeepSeek Harness Web UI on the Tailscale interface.
#
# Auto-deploys the Web profile:
#   - binds the listener to the machine's Tailscale IP (so it is reachable on
#     the tailnet at <ip>:<port>),
#   - routes the default Agent at the local LiteLLM proxy (15721) via the
#     overlay, so no external AI_GATEWAY_API_KEY is needed,
#   - prints the token-bearing URL the browser must open.
#
# Run by the systemd user unit dsh-web.service (install with install-dsh-web.sh).
# Safe to invoke directly for a one-shot manual run too.

set -uo pipefail

REPO="/home/xuefeiz2/3rd/deepseek-harness"
NODE="/home/xuefeiz2/.nvm/versions/node/v24.15.0/bin/node"
OVERLAY="/home/xuefeiz2/.dsh/profiles/web/e2e-local-proxy.patch.yml"
KEY="sk-litellm-proxy"
LOG="${1:-/tmp/dsh-web-boot.log}"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

# dsh web rejects wildcard binds (RCE exposure), so the launcher must bind
# one concrete address. Wait for the tailnet interface to report its IPv4,
# then fail loudly if it never does rather than silently going off-line.
HOST=""
for _ in $(seq 1 30); do
  HOST="$(tailscale ip -4 2>/dev/null || true)"
  [ -n "$HOST" ] && break
  sleep 1
done
if [ -z "$HOST" ]; then
  log "FATAL: no Tailscale IPv4 after 30s; tailscaled not up?"; exit 1
fi

# Pick a free port starting from the requested default (3080), stepping up.
PORT="${DSH_WEB_PORT:-3080}"
pick_port() {
  local candidate="$1" i=0
  while (( i < 50 )); do
    if ! ss -tln 2>/dev/null | awk '{print $4}' | grep -q ":[0-9]*$candidate$"; then
      echo "$candidate"; return 0
    fi
    candidate=$((candidate + 1)); i=$((i + 1))
  done
  return 1
}
PORT="$(pick_port "$PORT")" || { log "FATAL: no free port in range"; exit 1; }

cd "$REPO" || { log "FATAL: repo missing at $REPO"; exit 1; }
log "dsh web boot: host=$HOST port=$PORT (reachable on tailnet at ${HOST}:$PORT)"

env DSH_TELEMETRY_DISABLED=1 DSH_LITELLM_KEY="$KEY" \
  "$NODE" --import tsx/esm apps/cli/src/bin.ts \
  --patch "$OVERLAY" --profile web --no-open --host "$HOST" --port "$PORT" \
  --public-url "https://xuefeiz2-server.taila6b22e.ts.net:8443/" \
  --trusted-host xuefeiz2-server.taila6b22e.ts.net 2>&1 | tee -a "$LOG"
