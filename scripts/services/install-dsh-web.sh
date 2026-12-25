#!/usr/bin/env bash
# install-dsh-web.sh — install, start, and manage the DeepSeek Harness Web UI
# as a systemd user service on the Tailscale interface.
#
# Usage:
#   install-dsh-web.sh install   # install the unit, enable at boot, start it
#   install-dsh-web.sh status    # show unit state, bound port, token URL
#   install-dsh-web.sh stop      # stop the service
#   install-dsh-web.sh remove    # disable, stop, and remove the unit
#
# The Web UI binds to the machine's Tailscale IP on the first free port from
# 3080 and prints a token-bearing URL to its boot log. Use `status` to print
# that URL and the tailnet address to reach it from.

set -uo pipefail

SERVICES_DIR="$(cd "$(dirname "$0")" && pwd)"
UNIT_NAME="dsh-web.service"
SYSTEMD_USER_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/systemd/user"
USER_DIR="$HOME/.config/systemd/user"
BOOT_LOG="/home/xuefeiz2/deploy/logs/dsh-web/boot.log"

mkdir -p "$(dirname "$BOOT_LOG")"

unit_dir() {
    if [ -n "${SYSTEMD_USER_DIR:-}" ] && [ -d "$SYSTEMD_USER_DIR" ]; then
        echo "$SYSTEMD_USER_DIR"
    else
        echo "$USER_DIR"
    fi
}

print_token_url() {
    # The Web process re-mints its token on every start, so the live URL only
    # lives in the boot log. Pull the last one.
    grep -oE 'http://[^/]+:[0-9]+/\?token=[A-Za-z0-9-]+' "$BOOT_LOG" 2>/dev/null | tail -1
}

case "${1:-install}" in
install)
    chmod +x "$SERVICES_DIR/dsh-web-boot.sh"
    dest="$(unit_dir)/$UNIT_NAME"
    install -m 644 "$SERVICES_DIR/$UNIT_NAME" "$dest"
    systemctl --user daemon-reload
    systemctl --user enable "$UNIT_NAME"
    systemctl --user restart "$UNIT_NAME"
    echo "Installed and started $UNIT_NAME."
    echo "Run: install-dsh-web.sh status  for the URL and Tailscale address."
    ;;
status)
    systemctl --user status "$UNIT_NAME" --no-pager 2>&1 | sed -n '1,8p'
    echo
    IP="$(tailscale ip -4 2>/dev/null || echo '?')"
    echo "Tailnet address: http://$IP:<port>"
    echo "Token URL (last minted): $(print_token_url || echo '<not yet up — run install>')"
    ;;
stop)
    systemctl --user stop "$UNIT_NAME"
    echo "Stopped."
    ;;
remove)
    systemctl --user disable "$UNIT_NAME" 2>/dev/null || true
    systemctl --user stop "$UNIT_NAME" 2>/dev/null || true
    rm -f "$(unit_dir)/$UNIT_NAME"
    systemctl --user daemon-reload
    echo "Removed $UNIT_NAME."
    ;;
*)
    echo "usage: $0 [install|status|stop|remove]" >&2
    exit 2
    ;;
esac
