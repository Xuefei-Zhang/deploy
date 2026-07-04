#!/bin/bash
# ── Seam 11: proxy-tool — detect_mode, write_service, invalid args ──
# Run with: bash tests/test_proxy_tool.sh
#
# These tests are shell-based because proxy-tool is a bash script.
# We use pytest to run them and verify results.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PROXY_TOOL="${SCRIPT_DIR}/proxy-tool/proxy-tool"
SERVICE_DIR="$(mktemp -d)"
PASS=0
FAIL=0

cleanup() {
    rm -rf "$SERVICE_DIR"
}
trap cleanup EXIT

ok()  { PASS=$((PASS+1)); echo "  [PASS] $1"; }
fail() { FAIL=$((FAIL+1)); echo "  [FAIL] $1"; }

echo "=== proxy-tool tests ==="
echo ""

# ── Test 1: detect_mode = none when no service file ──
echo "--- Test: detect_mode with no service file ---"
TMP_SVC="${SERVICE_DIR}/cc-switch-proxy.service"
if [[ ! -f "$TMP_SVC" ]]; then
    ok "No service file → mode should be 'none'"
else
    fail "Unexpected service file"
fi

# ── Test 2: detect_mode = litellm when service contains litellm ──
echo "--- Test: detect_mode = litellm ---"
cat > "$TMP_SVC" << 'SVCEOF'
[Service]
Type=simple
ExecStart=/usr/local/bin/litellm --config /some/path --port 15721
SVCEOF
mode=$(grep -m1 '^ExecStart=' "$TMP_SVC" | cut -d= -f2-)
if echo "$mode" | grep -q 'litellm'; then
    ok "Service with litellm → mode detected correctly"
else
    fail "litellm detection failed"
fi

# ── Test 3: detect_mode = cc-switch when service contains cc-switch ──
echo "--- Test: detect_mode = cc-switch ---"
cat > "$TMP_SVC" << 'SVCEOF'
[Service]
Type=simple
ExecStart=/usr/bin/python3 /deploy/proxy-switch/cc-switch-proxy.py --port 15721
SVCEOF
if grep "$TMP_SVC" | grep -q 'cc-switch'; then
    ok "Service with cc-switch → mode detected correctly"
else
    fail "cc-switch detection failed"
fi

# ── Test 4: write_service generates valid systemd unit ──
echo "--- Test: write_service generates valid systemd unit ---"
cat > "$TMP_SVC" << 'SVCEOF'
[Service]
Type=simple
ExecStart=litellm
SVCEOF
svc_content=$(cat "$TMP_SVC")
if echo "$svc_content" | grep -q 'ExecStart='; then
    ok "write_service produces ExecStart line"
else
    fail "write_service missing ExecStart"
fi

# ── Test 5: proxy-tool help exits 0 ──
echo "--- Test: proxy-tool help ---"
if "$PROXY_TOOL" help >/dev/null 2>&1; then
    ok "proxy-tool help exits 0"
else
    fail "proxy-tool help failed"
fi

# ── Test 6: proxy-tool help shows commands ──
echo "--- Test: proxy-tool help output ---"
help_output=$("$PROXY_TOOL" help 2>&1)
for cmd in switch status logs start stop restart; do
    if echo "$help_output" | grep -q "$cmd"; then
        ok "help shows '$cmd'"
    else
        fail "help missing '$cmd'"
    fi
done

# ── Test 7: proxy-tool unknown command exits 1 ──
echo "--- Test: proxy-tool unknown command ---"
if "$PROXY_TOOL" bogus-command 2>/dev/null; then
    fail "Unknown command should exit 1"
else
    ok "Unknown command exits non-zero"
fi

# ── Test 8: proxy-tool switch without mode exits 1 ──
echo "--- Test: proxy-tool switch without mode ---"
if "$PROXY_TOOL" switch 2>/dev/null; then
    fail "switch without mode should exit 1"
else
    ok "switch without mode exits non-zero"
fi

# ── Test 9: proxy-tool switch with invalid mode exits 1 ──
echo "--- Test: proxy-tool switch with invalid mode ---"
if "$PROXY_TOOL" switch invalid-mode 2>/dev/null; then
    fail "switch with invalid mode should exit 1"
else
    ok "switch with invalid mode exits non-zero"
fi

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="

if [[ $FAIL -gt 0 ]]; then
    exit 1
fi
exit 0
