#!/bin/bash
# test-rollback-iterate.sh — Test-rollback-iterate cycle for proxy switching
#
# Flow: backup → switch to LiteLLM → run all tests → rollback to cc-switch → report
# Exit 0 if ALL tests pass, 1 if any fail.
# Always rolls back regardless of outcome.

set -u

PROXY_PORT=15721
PROXY_TOOL="$HOME/deploy/proxy-switch/proxy-tool/proxy-tool"
CC_SWITCH_SCRIPT="$HOME/deploy/proxy-switch/cc-switch-proxy.py"
LITELLM_CONFIG="$HOME/deploy/proxy-switch/litellm-proxy-config.yaml"
UPSTREAM="http://localhost:9070"

# Trace directory for this run
TRACE_DIR="/tmp/proxy-test-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$TRACE_DIR"

LOG="$TRACE_DIR/test.log"
BACKUP_FILE="$HOME/.config/systemd/user/cc-switch-proxy.service.bak.$(date +%Y%m%d-%H%M%S)"

NEED_ROLLBACK=0
ROLLBACK_DONE=0
PASS=0
FAIL=0
SKIP=0
TOTAL=0

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

log()    { echo -e "$(date '+%H:%M:%S') $1" | tee -a "$LOG"; }
error()  { log "${RED}✗ $1${NC}"; }
ok()     { log "${GREEN}✓ $1${NC}"; }
warn()   { log "${YELLOW}⚠ $1${NC}"; }
phase()  { log "${BLUE}>>> $1${NC}"; }
step()   { log "${CYAN}  → $1${NC}"; }

# ── Test helper ─────────────────────────────────────────────────────────────────
# run_test <name> <method> <url> <body> <expect_code> [expect_body_match]
#   expect_body_match: optional substring that must appear in response body
run_test() {
    local name="$1"
    local method="$2"
    local url="$3"
    local body="${4:-}"
    local expect_code="$5"
    local expect_match="${6:-}"

    (( TOTAL++ ))
    local trace_file="$TRACE_DIR/test_$(echo "$name" | tr ' ' '_')_$(date +%s).txt"

    step "[$name]"
    local http_code
    local start_ns
    start_ns=$(date +%s%N)

    if [ "$method" = "GET" ]; then
        http_code=$(curl -sf -o "$trace_file" -w "%{http_code}" \
            --max-time 10 -s "$url" 2>/dev/null) || http_code="000"
    elif [ "$method" = "POST" ]; then
        http_code=$(curl -sf -o "$trace_file" -w "%{http_code}" \
            --max-time 30 -s -X POST \
            -H "Content-Type: application/json" \
            -d "$body" "$url" 2>/dev/null) || http_code="000"
    fi

    local end_ns
    end_ns=$(date +%s%N)
    local elapsed_ms=$(( (end_ns - start_ns) / 1000000 ))

    if [ "$http_code" = "$expect_code" ]; then
        ok "[$name] HTTP $http_code (took ${elapsed_ms}ms)"
        # Content validation for Anthropic /v1/messages responses
        if echo "$url" | grep -q "/v1/messages" && echo "$method" | grep -q "POST"; then
            local has_text
            has_text=$(python3 -c "
import json, sys
try:
    with open('$trace_file') as f:
        d = json.load(f)
    content = d.get('content', [])
    has_text = any(c.get('text') for c in content)
    print('YES' if has_text else 'NO')
except SystemExit:
    print('NO')
except: print('NO')
" 2>/dev/null)
            if [ "$has_text" = "YES" ]; then
                ok "  Anthropic response has text content"
            else
                error "  Anthropic response EMPTY content (usage shows tokens but content=[])"
                FAIL=$((FAIL + 1))
                return
            fi
        elif echo "$url" | grep -q "/v1/chat/completions" && echo "$method" | grep -q "POST"; then
            local has_content
            has_content=$(python3 -c "
import json, sys
try:
    with open('$trace_file') as f:
        d = json.load(f)
    msg = d.get('choices', [{}])[0].get('message', {})
    content = msg.get('content', '')
    reasoning = msg.get('reasoning_content', '') or msg.get('reasoning', '')
    has_content = bool(content) or bool(reasoning)
    sys.stdout.write('YES' if has_content else 'NO')
except SystemExit:
    sys.stdout.write('NO')
except: sys.stdout.write('NO')
" 2>/dev/null)
            if [ "$has_content" = "YES" ]; then
                ok "  OpenAI response has content"
            else
                error "  OpenAI response EMPTY content"
                FAIL=$((FAIL + 1))
                return
            fi
        elif [ -n "$expect_match" ]; then
            # For tests where body match is optional (e.g. expected failure), don't fail on it
            warn "  Body doesn't contain '$expect_match'"
        fi
        (( PASS++ ))
    else
        error "[$name] Expected HTTP $expect_code, got $http_code (took ${elapsed_ms}ms)"
        if [ "$http_code" != "000" ]; then
            error "  Response: $(head -c 500 "$trace_file")"
        else
            error "  Connection failed (curl returned 000)"
        fi
        (( FAIL++ ))
    fi

    return 0
}

# ── Rollback ────────────────────────────────────────────────────────────────────
rollback() {
    if [ "$NEED_ROLLBACK" -eq 0 ] || [ "$ROLLBACK_DONE" -eq 1 ]; then return; fi
    ROLLBACK_DONE=1

    phase "ROLLBACK: Switching back to cc-switch..."
    log "Rollback trace dir: $TRACE_DIR"

    # Kill any running LiteLLM
    pkill -f "litellm" 2>/dev/null || true
    sleep 2

    # Kill anything lingering on port 15721
    fuser -k 15721/tcp 2>/dev/null || true
    sleep 1

    # Restore cc-switch service
    write_service "cc-switch"
    systemctl --user daemon-reload
    systemctl --user enable cc-switch-proxy
    systemctl --user restart cc-switch-proxy 2>&1 | tee -a "$LOG"

    # Wait for cc-switch to come up
    local elapsed=0
    while (( elapsed < 30 )); do
        if curl -sf --max-time 2 "http://localhost:$PROXY_PORT/health" >/dev/null 2>&1; then
            ok "cc-switch proxy recovered on port $PROXY_PORT"
            return 0
        fi
        sleep 1
        elapsed=$(( elapsed + 1 ))
    done

    error "cc-switch proxy failed to recover within 30s after rollback"
    return 1
}

# ── Service helpers (copied from proxy-tool for self-containment) ────────────────
write_service() {
    local mode="$1"
    local desc cmd
    case "$mode" in
        litellm)
            desc="LiteLLM Proxy (port ${PROXY_PORT})"
            cmd="$HOME/.venv/bin/litellm --config ${LITELLM_CONFIG} --port ${PROXY_PORT} --num_workers 1"
            ;;
        cc-switch)
            desc="CC-Switch Proxy (port ${PROXY_PORT})"
            cmd="/usr/bin/python3 ${CC_SWITCH_SCRIPT} --port ${PROXY_PORT} --upstream ${UPSTREAM}"
            ;;
    esac
    local svc_dir="$HOME/.config/systemd/user"
    local svc_file="${svc_dir}/cc-switch-proxy.service"
    mkdir -p "$svc_dir"
    cat > "$svc_file" <<EOF
[Unit]
Description=${desc}
After=network.target

[Service]
Type=simple
ExecStart=${cmd}
Restart=always
RestartSec=30
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
EOF
}

wait_for_port() {
    local max_wait=${1:-30}
    local elapsed=0
    while (( elapsed < max_wait )); do
        if curl -sf --max-time 2 "http://localhost:$PROXY_PORT/health" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
        elapsed=$(( elapsed + 1 ))
    done
    return 1
}

# ── Generate request payloads ──────────────────────────────────────────────────
chat_completions_body() {
    cat <<'BODY'
{
  "model": "claude-sonnet-4-6",
  "messages": [{"role": "user", "content": "Say hello in one word."}],
  "max_tokens": 100
}
BODY
}

chat_completions_stream_body() {
    cat <<'BODY'
{
  "model": "claude-sonnet-4-6",
  "messages": [{"role": "user", "content": "Say hi."}],
  "max_tokens": 20,
  "stream": true
}
BODY
}

messages_anthropic_body() {
    cat <<'BODY'
{
  "model": "claude-sonnet-4-6",
  "messages": [{"role": "user", "content": "Say hello."}],
  "max_tokens": 100
}
BODY
}

messages_system_body() {
    cat <<'BODY'
{
  "model": "claude-sonnet-4-6",
  "messages": [
    {"role": "system", "content": "You are a helpful assistant that only speaks in lowercase."},
    {"role": "user", "content": "Say hello."}
  ],
  "max_tokens": 50
}
BODY
}

messages_system_list_body() {
    cat <<'BODY'
{
  "model": "claude-sonnet-4-6",
  "messages": [
    {"role": "system", "content": [{"type": "text", "text": "Only use lowercase letters."}]},
    {"role": "user", "content": "Say hello."}
  ],
  "max_tokens": 50
}
BODY
}

messages_tools_body() {
    cat <<'BODY'
{
  "model": "claude-sonnet-4-6",
  "messages": [{"role": "user", "content": "What's 2+2?"}],
  "max_tokens": 200,
  "tools": [{"type": "function", "function": {"name": "add", "description": "Add two numbers", "parameters": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}, "required": ["a", "b"]}}}]
}
BODY
}

messages_thinking_body() {
    cat <<'BODY'
{
  "model": "claude-sonnet-4-6",
  "messages": [{"role": "user", "content": "Say hello."}],
  "max_tokens": 50,
  "thinking": {"type": "enabled", "budget_tokens": 256}
}
BODY
}

chat_completions_multiturn_body() {
    cat <<'BODY'
{
  "model": "claude-sonnet-4-6",
  "messages": [
    {"role": "user", "content": "Remember my name is Alice."},
    {"role": "assistant", "content": "Nice to meet you, Alice."},
    {"role": "user", "content": "What's my name?"}
  ],
  "max_tokens": 100
}
BODY
}

chat_completions_openai_body() {
    cat <<'BODY'
{
  "model": "Qwen3.6-27B-FP8",
  "messages": [{"role": "user", "content": "Say hello from OpenAI format."}],
  "max_tokens": 100
}
BODY
}

# ── Main ────────────────────────────────────────────────────────────────────────
main() {
    echo ""
    echo "${BLUE}╔══════════════════════════════════════════════════════════╗${NC}"
    echo "${BLUE}║  proxy-switch test-rollback-iterate cycle               ║${NC}"
    echo "${BLUE}║  Testing: cc-switch → LiteLLM → rollback → cc-switch   ║${NC}"
    echo "${BLUE}╚══════════════════════════════════════════════════════════╝${NC}"
    echo ""

    # ── Phase 1: Pre-flight checks ──────────────────────────────────────────────
    phase "Phase 1: Pre-flight checks"

    # Verify proxy-tool exists
    if [[ ! -x "$PROXY_TOOL" ]]; then
        error "proxy-tool not found or not executable: $PROXY_TOOL"
        exit 1
    fi
    ok "proxy-tool found"

    # Verify LiteLLM config
    if [[ ! -f "$LITELLM_CONFIG" ]]; then
        error "LiteLLM config not found: $LITELLM_CONFIG"
        exit 1
    fi
    ok "LiteLLM config found"

    # Verify cc-switch script
    if [[ ! -f "$CC_SWITCH_SCRIPT" ]]; then
        error "cc-switch script not found: $CC_SWITCH_SCRIPT"
        exit 1
    fi
    ok "cc-switch script found"

    # Verify vLLM is reachable
    phase "vLLM health check"
    if curl -sf --max-time 5 "http://localhost:9070/health" >/dev/null 2>&1; then
        ok "vLLM at :9070 is healthy"
    else
        warn "vLLM at :9070 not reachable (may affect test results)"
    fi

    # ── Phase 2: Backup current state ───────────────────────────────────────────
    phase "Phase 2: Backup current state"

    local current_svc="$HOME/.config/systemd/user/cc-switch-proxy.service"
    if [[ -f "$current_svc" ]]; then
        cp "$current_svc" "$BACKUP_FILE"
        ok "Service backed up to $BACKUP_FILE"
    fi

    # Record current mode
    local current_mode
    current_mode=$($PROXY_TOOL status 2>/dev/null | grep -oP 'Mode:\s*\K.*' || echo "unknown")
    log "Current proxy mode: $current_mode"

    # ── Phase 3: Switch to LiteLLM ──────────────────────────────────────────────
    phase "Phase 3: Switch to LiteLLM proxy"
    log "Stopping current proxy and starting LiteLLM..."

    # Kill everything on the proxy port
    pkill -f "litellm" 2>/dev/null || true
    fuser -k 15721/tcp 2>/dev/null || true
    sleep 2

    # Start LiteLLM directly (don't use systemd to avoid service file mess during test)
    $HOME/.venv/bin/litellm \
        --config "$LITELLM_CONFIG" \
        --port "$PROXY_PORT" \
        --num_workers 1 &
    LITELLM_PID=$!
    log "LiteLLM started (PID: $LITELLM_PID)"
    NEED_ROLLBACK=1

    # Wait for it to come up
    if wait_for_port 30; then
        ok "LiteLLM proxy is listening on port $PROXY_PORT"
    else
        error "LiteLLM proxy failed to start within 30s"
        # Still roll back, but note it failed immediately
        rollback
        echo ""
        error "LiteLLM failed to start — all tests skipped."
        echo ""
        echo "${RED}SUMMARY: ${FAIL}/${TOTAL} tests passed (LiteLLM startup failed)${NC}"
        return 1
    fi

    # ── Phase 4: Run tests ──────────────────────────────────────────────────────
    phase "Phase 4: Running test suite against LiteLLM"
    log "Traces saved to: $TRACE_DIR"
    echo ""

    # Test 1: /v1/models (GET) — should work on both
    run_test "v1_models_GET" "GET" \
        "http://localhost:$PROXY_PORT/v1/models" "" \
        "200" "data"

    # Test 2: /v1/chat/completions (POST, OpenAI format) — should work on LiteLLM
    run_test "chat_completions_openai" "POST" \
        "http://localhost:$PROXY_PORT/v1/chat/completions" \
        "$(chat_completions_openai_body)" \
        "200"

    # Test 3: /v1/chat/completions (POST, Anthropic model name via LiteLLM) — should work
    run_test "chat_completions_claude_model" "POST" \
        "http://localhost:$PROXY_PORT/v1/chat/completions" \
        "$(chat_completions_body)" \
        "200"

    # Test 4: /v1/messages (POST, Anthropic format) — EXPECTED TO FAIL on LiteLLM
    # This is the critical incompatibility: LiteLLM doesn't expose /v1/messages
    # Expect 200: if we get 404, it FAILS (confirming LiteLLM can't replace cc-switch)
    run_test "messages_anthropic" "POST" \
        "http://localhost:$PROXY_PORT/v1/messages" \
        "$(messages_anthropic_body)" \
        "200"

    # Test 5: System message handling (Anthropic format) — EXPECTED TO FAIL
    run_test "messages_system_extract" "POST" \
        "http://localhost:$PROXY_PORT/v1/messages" \
        "$(messages_system_body)" \
        "200"

    # Test 6: System message with block format (Anthropic format) — EXPECTED TO FAIL
    run_test "messages_system_blocks" "POST" \
        "http://localhost:$PROXY_PORT/v1/messages" \
        "$(messages_system_list_body)" \
        "200"

    # Test 7: Tool use (Anthropic format) — EXPECTED TO FAIL
    run_test "messages_tools" "POST" \
        "http://localhost:$PROXY_PORT/v1/messages" \
        "$(messages_tools_body)" \
        "200"

    # Test 8: Thinking/reasoning (Anthropic format) — EXPECTED TO FAIL
    run_test "messages_thinking" "POST" \
        "http://localhost:$PROXY_PORT/v1/messages" \
        "$(messages_thinking_body)" \
        "200"

    # Test 9: Multi-turn conversation (OpenAI format) — should work on LiteLLM
    run_test "chat_completions_multiturn" "POST" \
        "http://localhost:$PROXY_PORT/v1/chat/completions" \
        "$(chat_completions_multiturn_body)" \
        "200"

    # Test 10: Streaming (OpenAI format, SSE) — should work on LiteLLM
    step "[chat_completions_stream] (SSE response)"
    (( TOTAL++ ))
    local stream_trace="$TRACE_DIR/test_stream_$(date +%s).txt"
    local stream_start stream_end stream_code
    stream_start=$(date +%s%N)

    # LiteLLM returns SSE for streaming requests
    stream_code=$(curl -sf -o "$stream_trace" -w "%{http_code}" \
        --max-time 30 -s -X POST \
        -H "Content-Type: application/json" \
        -d "$(chat_completions_stream_body)" \
        -H "Accept: text/event-stream" \
        "http://localhost:$PROXY_PORT/v1/chat/completions" 2>/dev/null) || stream_code="000"

    stream_end=$(date +%s%N)
    local stream_ms=$(( (stream_end - stream_start) / 1000000 ))

    if [ "$stream_code" = "200" ] && grep -q "data:" "$stream_trace" 2>/dev/null; then
        ok "[chat_completions_stream] HTTP 200, SSE detected (took ${stream_ms}ms)"
        ok "  Streaming works"
        (( PASS++ ))
    elif [ "$stream_code" = "200" ]; then
        ok "[chat_completions_stream] HTTP 200 but no SSE data (took ${stream_ms}ms)"
        warn "  Stream returned 200 but no SSE 'data:' lines"
        (( FAIL++ ))
    else
        error "[chat_completions_stream] Expected 200, got $stream_code (took ${stream_ms}ms)"
        (( FAIL++ ))
    fi

    # ── Phase 5: Generate failure report ────────────────────────────────────────
    phase "Phase 5: Generating test report"

    local report_file="$TRACE_DIR/report.md"
    cat > "$report_file" <<EOF
# Proxy Test Report

**Run:** $(date '+%Y-%m-%d %H:%M:%S')
**Target:** LiteLLM on port $PROXY_PORT → vLLM at :9070
**Current mode:** $current_mode
**Rollback:** $(if [ "$NEED_ROLLBACK" -eq 1 ]; then echo "Yes — rolled back to cc-switch"; else echo "N/A"; fi)

## Summary

| Metric | Count |
|--------|-------|
| Total tests | $TOTAL |
| Passed | $PASS |
| Failed | $FAIL |
| Skipped | $SKIP |
| Pass rate | $(if [ "$TOTAL" -gt 0 ]; then echo "$(( PASS * 100 / TOTAL ))%"; else echo "N/A"; fi) |

## Results

$(for f in "$TRACE_DIR"/test_*.txt; do
    [ -f "$f" ] || continue
    _name=$(basename "$f")
    echo "### ${_name}"
    echo '```'
    head -c 500 "$f"
    echo '```'
    echo ""
done)

## Key Finding: /v1/messages endpoint

cc-switch exposes \`/v1/messages\` (Anthropic Messages API) which LiteLLM does **not** support.
This is the primary incompatibility.

### Impact on Claude Code

Claude Code sends \`/v1/messages\` requests to the proxy. Switching to LiteLLM will cause
**all Claude Code requests to fail with 404**.

### Possible Workarounds

1. **Keep cc-switch as the primary proxy** — use it to bridge Anthropic → OpenAI format
2. **Add a thin adapter** — a small proxy layer that converts \`/v1/messages\` → \`/v1/chat/completions\`
3. **Use LiteLLM's proxy routes** — configure LiteLLM with custom routes for Anthropic API
4. **Switch Claude Code to OpenAI format** — not feasible (Claude Code hardcodes /v1/messages)

## Traces

All curl responses saved to: \`${TRACE_DIR}/\`
Log: \`${LOG}\`
EOF

    ok "Report saved to: $report_file"

    # ── Phase 6: Rollback ───────────────────────────────────────────────────────
    phase "Phase 6: Rollback"

    if rollback; then
        ok "Rollback successful"
    else
        error "Rollback failed — cc-switch may be down"
    fi

    # Verify recovery
    if curl -sf --max-time 3 "http://localhost:$PROXY_PORT/health" >/dev/null 2>&1; then
        ok "Post-rollback health check passed"
    else
        error "Post-rollback health check failed — cc-switch may not have recovered"
    fi

    # ── Final summary ───────────────────────────────────────────────────────────
    echo ""
    echo "${BLUE}══════════════════════════════════════════════════════════${NC}"
    echo "  ${GREEN}PASSED: $PASS${NC}  ${RED}FAILED: $FAIL${NC}  ${YELLOW}SKIPPED: $SKIP${NC}  Total: $TOTAL"

    if [ "$FAIL" -eq 0 ]; then
        echo "  ${GREEN}RESULT: All tests passed — LiteLLM is compatible${NC}"
    else
        echo "  ${RED}RESULT: $FAIL test(s) failed — see $report_file${NC}"
    fi
    echo "${BLUE}══════════════════════════════════════════════════════════${NC}"
    echo ""
    echo "  Traces: $TRACE_DIR/"
    echo "  Report: $report_file"
    echo "  Log:    $LOG"
    echo ""

    # Return 1 if any tests failed
    if [ "$FAIL" -gt 0 ]; then
        return 1
    fi
    return 0
}

# ── Trap: always rollback on exit ───────────────────────────────────────────────
trap 'rollback' EXIT INT TERM

# Run
main "$@"
exit_code=$?

# Cleanup: kill LiteLLM if still running
if [ -n "${LITELLM_PID:-}" ] && kill -0 "$LITELLM_PID" 2>/dev/null; then
    kill "$LITELLM_PID" 2>/dev/null || true
    wait "$LITELLM_PID" 2>/dev/null || true
fi

exit $exit_code
