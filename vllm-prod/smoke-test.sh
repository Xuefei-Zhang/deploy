#!/bin/bash
set -euo pipefail
# Smoke test: verify both cc-switch and litellm proxy modes respond

PROXY_TOOL="$HOME/deploy/proxy-switch/proxy-tool/proxy-tool"
PORT=15721
failures=0

for mode in cc-switch litellm; do
    echo "=== Testing $mode mode ==="
    "$PROXY_TOOL" switch "$mode" || { echo "✗ $mode: switch failed"; failures=$((failures + 1)); continue; }
    sleep 2
    response=$(curl -sf --max-time 30 http://localhost:${PORT}/v1/messages \
      -H "Content-Type: application/json" \
      -H "x-api-key: sk-litellm-proxy" \
      -d '{"model":"claude-sonnet-4-6","messages":[{"role":"user","content":"say ok"}],"stream":false}') || {
      echo "✗ $mode: curl failed"
      failures=$((failures + 1))
      continue
    }
    if echo "$response" | python3 -c "import sys,json; json.load(sys.stdin)" 2>/dev/null; then
      echo "✓ $mode mode: OK (valid JSON response)"
    else
      echo "✗ $mode mode: invalid response"
      echo "$response" | head -5
      failures=$((failures + 1))
    fi
done

echo ""
if [[ $failures -eq 0 ]]; then
    echo "All tests passed."
else
    echo "$failures test(s) failed."
    exit 1
fi
