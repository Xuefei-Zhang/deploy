#!/usr/bin/env bash
# install-runner.sh — Install GitHub Actions self-hosted runner as boot daemon
#
# Installs the runner at ~/.github-runner/deploy/ and registers it as a
# systemd --user service that auto-starts on boot (linger must be enabled).
#
# Usage:
#   bash scripts/install-runner.sh --token ABC123   # From Web UI
#   bash scripts/install-runner.sh                  # Auto via gh API
#   bash scripts/install-runner.sh --status         # Check runner status
#
# After install, the runner:
#   - Starts automatically on boot (systemd --user with linger)
#   - Restarts on failure (30s delay, max 3 attempts in 30min)
#   - Shows up in GitHub: Settings → Actions → Runners

set -euo pipefail

RUNNER_DIR="$HOME/.github-runner/deploy"
SERVICE_NAME="gh-runner-deploy"
SERVICE_FILE="$HOME/.config/systemd/user/${SERVICE_NAME}.service"
REPO="Xuefei-Zhang/deploy"
LABEL="deploy"
RUNNER_NAME="deploy-runner"
WORK_DIR="_work"

log() {
    echo "[$(date -u +%H:%M:%S)] $*"
}

TOKEN=""

# ── Parse args ──
while [[ $# -gt 0 ]]; do
    case "$1" in
        --token) TOKEN="$2"; shift 2 ;;
        --status|-s)
            echo "=== Runner Status ==="
            if systemctl --user is-active "$SERVICE_NAME" &>/dev/null; then
                echo "  systemd : active"
                systemctl --user status "$SERVICE_NAME" --no-pager | head -10
            else
                echo "  systemd : inactive"
            fi
            if [[ -f "$RUNNER_DIR/.runner" ]]; then
                echo "  config  : configured"
                cat "$RUNNER_DIR/.runner"
            else
                echo "  config  : NOT configured"
            fi
            if [[ -x "$RUNNER_DIR/run.sh" ]]; then
                echo "  binary  : present ($($RUNNER_DIR/run.sh --version 2>/dev/null || echo 'version unknown'))"
            else
                echo "  binary  : missing"
            fi
            exit 0
            ;;
        --help|-h)
            echo "Usage: $0 [--token TOKEN] [--status]"
            echo ""
            echo "  --token TOKEN  Registration token from GitHub Web UI"
            echo "                 Go to: Settings → Actions → Runners → New runner"
            echo "  --status       Check current runner installation status"
            exit 0
            ;;
        *) log "Unknown option: $1"; exit 1 ;;
    esac
done

# ── Step 0: Pre-flight checks ──

# Linger must be enabled for user systemd services to start on boot
LINGER=$(loginctl show-user "$USER" 2>/dev/null | grep -i "Linger=" || echo "unknown")
if echo "$LINGER" | grep -qi "no"; then
    log "Linger is DISABLED — enabling for user $USER..."
    sudo loginctl enable-linger "$USER"
    log "Linger enabled. User services will now start on boot."
elif echo "$LINGER" | grep -qi "yes"; then
    log "Linger is enabled (good — services will start on boot)"
fi

mkdir -p "$RUNNER_DIR"
cd "$RUNNER_DIR"

# ── Step 1: OS/Arch detection ──
OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH="$(uname -m)"
case "$ARCH" in
    x86_64)  GH_ARCH="x64" ;;
    aarch64) GH_ARCH="arm64" ;;
    *)       log "Unknown arch: $ARCH"; exit 1 ;;
esac
log "OS=$OS ARCH=$GH_ARCH"

# ── Step 2: Download runner (skip if already present) ──
if [[ ! -x "$RUNNER_DIR/run.sh" ]]; then
    log "Downloading runner..."
    if [[ -n "$TOKEN" ]]; then
        # Token provided manually — download via direct URL
        RUNNER_URL="https://github.com/actions/runner/releases/download/v2.336.0/actions-runner-${OS}-${GH_ARCH}-2.336.0.tar.gz"
    else
        # Auto-detect via gh API
        RUNNER_URL=$(/usr/bin/gh api repos/$REPO/actions/runners/downloads \
            --jq ".[] | select(.os==\"$OS\" and .architecture==\"$GH_ARCH\") | .download_url" 2>/dev/null) || true
        if [[ -z "$RUNNER_URL" ]]; then
            log "gh API failed, using fallback URL..."
            RUNNER_URL="https://github.com/actions/runner/releases/download/v2.336.0/actions-runner-${OS}-${GH_ARCH}-2.336.0.tar.gz"
        fi
    fi
    log "Downloading from $RUNNER_URL"
    curl -L -o runner.tar.gz "$RUNNER_URL"
    tar xzf runner.tar.gz
    rm runner.tar.gz
    log "Runner binary extracted"
else
    log "Runner binary already present, skipping download"
fi

# ── Step 3: Get registration token ──
if [[ -z "$TOKEN" ]]; then
    log "Fetching registration token from GitHub API..."
    TOKEN=$(/usr/bin/gh api -X POST repos/$REPO/actions/runners/registration-token --jq '.token' 2>/dev/null) || true
    if [[ -z "$TOKEN" ]]; then
        log "ERROR: Could not get token via API."
        log "Get a token from: https://github.com/Xuefei-Zhang/deploy/settings/actions/runners/new"
        log "Then re-run: bash $0 --token YOUR_TOKEN"
        exit 1
    fi
else
    log "Using token from command line"
fi

# ── Step 4: Configure runner ──
# Remove old config if re-registering
if [[ -f "$RUNNER_DIR/.runner" ]]; then
    log "Removing previous runner configuration..."
    ./config.sh remove --token "$TOKEN" 2>/dev/null || true
fi

log "Configuring runner..."
./config.sh --unattended \
    --url "https://github.com/${REPO}" \
    --token "$TOKEN" \
    --labels "$LABEL" \
    --work "$WORK_DIR" \
    --name "$RUNNER_NAME" \
    --replace

# Verify .runner was created
if [[ ! -f "$RUNNER_DIR/.runner" ]]; then
    log "ERROR: .runner config was not created — config.sh failed silently"
    exit 1
fi
log "Runner configured: $(cat "$RUNNER_DIR/.runner" | head -3)"

# ── Step 5: Create systemd service ──
# This service:
#   - Starts on boot (via --user + linger)
#   - Waits for network (network-online.target)
#   - Auto-restarts on failure (max 3 attempts per 30min)
#   - Logs to journal
#   - Runs as current user
log "Creating systemd service..."
mkdir -p "$(dirname "$SERVICE_FILE")"
cat > "$SERVICE_FILE" << EOF
# GitHub Actions Self-Hosted Runner — Deploy
# Installed by install-runner.sh on $(date -u +%Y-%m-%d)
# Auto-starts on boot via systemd --user + loginctl enable-linger

[Unit]
Description=GitHub Actions Runner — ${REPO} (${RUNNER_NAME})
Documentation=https://docs.github.com/en/actions/hosting-your-own-runners
After=network-online.target nss-lookup.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${RUNNER_DIR}
ExecStart=${RUNNER_DIR}/run.sh
Restart=on-failure
RestartSec=30
StartLimitIntervalSec=1800
StartLimitBurst=3
StandardOutput=journal
StandardError=journal
Environment=HOME=${HOME}
Environment=USER=${USER}
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

[Install]
WantedBy=default.target
EOF
log "Service file created: $SERVICE_FILE"

# ── Step 6: Enable and start ──
log "Enabling and starting service..."
systemctl --user daemon-reload
systemctl --user enable "$SERVICE_NAME"
systemctl --user start "$SERVICE_NAME"

# ── Step 7: Verify ──
sleep 5
if systemctl --user is-active "$SERVICE_NAME" &>/dev/null; then
    log "✓ Runner service is ACTIVE"
    systemctl --user status "$SERVICE_NAME" --no-pager | head -12
else
    log "✗ Runner service failed to start — checking logs..."
    journalctl --user -u "$SERVICE_NAME" -n 30 --no-pager
    exit 1
fi

# ── Step 8: Verify GitHub connectivity ──
log "Verifying runner connects to GitHub..."
for i in $(seq 1 6); do
    sleep 10
    GH_STATUS=$(curl -sf "https://api.github.com/repos/${REPO}/actions/runners" \
        -H "Authorization: token $(gh auth token 2>/dev/null || echo '')" 2>/dev/null | \
        python3 -c "
import sys, json
try:
    data = json.load(sys.stdin)
    runners = data.get('runners', data.get('data', [])) if isinstance(data, dict) else []
    for r in runners:
        if r.get('name') == '${RUNNER_NAME}' and r.get('status') == 'online':
            print('ONLINE')
            sys.exit(0)
    print('PENDING')
except: print('PENDING')
" 2>/dev/null) || GH_STATUS="PENDING"

    if [[ "$GH_STATUS" == "ONLINE" ]]; then
        log "✓ Runner is ONLINE in GitHub"
        break
    fi
    if [[ $i -eq 6 ]]; then
        log "  Runner service started, but not yet visible on GitHub"
        log "  Check: https://github.com/${REPO}/settings/actions/runners"
    fi
done

log ""
log "============================================================"
log "  Runner installation complete!"
log "  Directory: ${RUNNER_DIR}"
log "  Service:   ${SERVICE_NAME} (systemd --user)"
log "  Auto-start: Enabled — starts on every boot"
log "  Labels:    ${LABEL}"
log "  Check:     https://github.com/${REPO}/settings/actions/runners"
log "============================================================"
log ""
log "  Test with a manual workflow dispatch:"
log "  https://github.com/${REPO}/actions/workflows/daily-triage.yml"
