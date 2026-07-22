#!/usr/bin/env bash
# install-runner.sh — Install GitHub Actions self-hosted runner for deploy repo
#
# This script downloads, configures, and registers the runner as a systemd service.
# Run this when GitHub API connectivity is available.
#
# Usage:
#   bash scripts/install-runner.sh

set -euo pipefail

RUNNER_DIR="$HOME/.github-runner/deploy"
SERVICE_NAME="gh-runner-deploy"
REPO="Xuefei-Zhang/deploy"
LABEL="deploy"

log() {
    echo "[$(date -u +%H:%M:%S)] $*"
}

# ── Step 1: Create runner directory ──
mkdir -p "$RUNNER_DIR"
cd "$RUNNER_DIR"

# ── Step 2: Get OS and architecture ──
OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH="$(uname -m)"
case "$ARCH" in
    x86_64) GH_ARCH="x64" ;;
    aarch64) GH_ARCH="arm64" ;;
    *) log "Unknown arch: $ARCH"; exit 1 ;;
esac

log "OS=$OS ARCH=$GH_ARCH"

# ── Step 3: Download runner ──
log "Downloading runner..."
RUNNER_URL=$(/usr/bin/gh api repos/$REPO/actions/runners/downloads \
    --jq ".[] | select(.os==\"$OS\" and .arch==\"$GH_ARCH\") | .archive_download_url")

if [[ -z "$RUNNER_URL" ]]; then
    log "No download URL found for $OS/$GH_ARCH"
    exit 1
fi

log "Downloading from $RUNNER_URL"
curl -L -o runner.tar.gz "$RUNNER_URL"
tar xzf runner.tar.gz
rm runner.tar.gz

# ── Step 4: Get registration token ──
log "Getting registration token..."
TOKEN=$(/usr/bin/gh api repos/$REPO/actions/runners/registration-tokens --jq '.[0].token')
if [[ -z "$TOKEN" ]]; then
    log "Failed to get registration token"
    exit 1
fi

# ── Step 5: Configure runner ──
log "Configuring runner..."
./config.sh --unattended \
    --token "$TOKEN" \
    --labels "$LABEL" \
    --work "_work" \
    --name "deploy-runner"

# ── Step 6: Create systemd service ──
log "Creating systemd service..."
cat > "$HOME/.config/systemd/user/${SERVICE_NAME}.service" << EOF
[Unit]
Description=GitHub Actions Runner — Deploy
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${RUNNER_DIR}
ExecStart=${RUNNER_DIR}/Run
Restart=on-failure
RestartSec=30
StandardOutput=journal
StandardError=journal
Environment="HOME=${HOME}"

[Install]
WantedBy=default.target
EOF

# ── Step 7: Enable and start ──
log "Enabling and starting service..."
systemctl --user daemon-reload
systemctl --user enable "$SERVICE_NAME"
systemctl --user start "$SERVICE_NAME"

# ── Step 8: Verify ──
sleep 5
if systemctl --user is-active "$SERVICE_NAME" >/dev/null 2>&1; then
    log "✓ Runner service is active"
    systemctl --user status "$SERVICE_NAME" --no-pager
else
    log "✗ Runner service failed to start"
    journalctl --user -u "$SERVICE_NAME" -n 20 --no-pager
    exit 1
fi

log "Runner installation complete!"
