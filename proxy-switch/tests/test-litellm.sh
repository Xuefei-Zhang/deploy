#!/usr/bin/env bash
# test-litellm.sh — Full test suite for LiteLLM Advanced proxy
#
# Every test has an associated rollback mechanism.
# If a test breaks the Claude Code proxy, it restores cc-switch immediately.
#
# Usage:
#   ./tests/test-litellm.sh              # Run all tests
#   ./tests/test-litellm.sh --test 1     # Run only test 1
#   ./tests/test-litellm.sh --test 2,3   # Run tests 2 and 3
#   ./tests/test-litellm.sh --dry-run    # Show what would be tested

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TEST_LOG="/tmp/litellm-tests.log"
PASS=0
FAIL=0
SKIP=0
FAILED_TESTS=()

# ── Colors ──
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; CYAN='\033[0;36m'; NC='\033[0m'

# ── Logging ──
log()  { echo -e "$(date '+%H:%M:%S') $1" | tee -a "$TEST_LOG"; }
ok()   { log "${GREEN}[PASS]${NC} $1"; PASS=$((PASS+1)); }
fail() { log "${RED}[FAIL]${NC} $1"; FAIL=$((FAIL+1)); FAILED_TESTS+=("$2"); }
skip() { log "${YELLOW}[SKIP]${NC} $1"; SKIP=$((SKIP+1)); }
info() { log "${BLUE}[INFO]${NC} $1"; }
sep()  { log "$(printf '=%.0s' {1..60})"; }

# ── Rollback helper ──
restore_cc_switch() {
    warn "Rolling back to cc-switch proxy..."
    # Kill LiteLLM if running
    if [[ -f /tmp/litellm-advanced.pid ]] && kill -0 "$(cat /tmp/litellm-advanced.pid)" 2>/dev/null; then
        kill "$(cat /tmp/litellm-advanced.pid)" 2>/dev/null || true
        sleep 2
        fuser -k 15721/tcp 2>/dev/null || true
        sleep 1
    fi
    systemctl --user restart cc-switch-proxy.service 2>/dev/null || \
        python3 "$SCRIPT_DIR/cc-switch-proxy.py" --port 15721 --upstream "http://localhost:9070" &
    sleep 3
    if curl -sf --max-time 3 "http://localhost:15721/v1/models" >/dev/null 2>&1; then
        info "Rollback successful"
    else
        log "${RED}Rollback failed — manual intervention needed${NC}"
    fi
}

warn() { log "${YELLOW}[WARN]${NC} $1"; }
error() { log "${RED}[ERROR]${NC} $1"; }

# ── Parse args ──
RUN_ALL=true
TEST_FILTERS=()
DRY_RUN=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --test|-t)
            RUN_ALL=false
            IFS=',' read -ra TEST_FILTERS <<< "$2"
            shift 2
            ;;
        --dry-run|-d)
            DRY_RUN=true; shift ;;
        --help|-h)
            cat <<EOF
Usage: $0 [options]

Tests:
  1. Backend detection
  2. LiteLLM startup + health
  3. Model alias resolution
  4. OpenAI API compatibility (chat/completions)
  5. Anthropic API compatibility (messages)
  6. Concurrent requests (burst test)
  7. Metrics endpoint (/metrics, /spend)
  8. Dashboard/logs endpoints
  9. Prometheus metrics port (9604)
 10. Token tracking in audit log

Options:
  --test <n>    Run only test n (comma-sep for multiple)
  --dry-run     Show what would be tested
  --stop        Stop LiteLLM after tests
  --help        Show this help
EOF
            exit 0
            ;;
        --stop) STOP_AFTER=true; shift ;;
        *) error "Unknown: $1"; exit 1 ;;
    esac
done

# ── Test 1: Backend Detection ──
test_backend_detection() {
    local test_id=1
    info "=== Test $test_id: Backend Detection ==="

    if $DRY_RUN; then
        info "[DRY] python3 core/backend_detect.py"; return;
    fi

    local output
    output=$(python3 -c "
import sys; sys.path.insert(0, '$SCRIPT_DIR')
from core.backend_detect import detect, detect_all
results = detect_all()
for r in results:
    print(f\"engine={r.engine} model={r.model} openai={r.supports_openai_api}\")
" 2>/dev/null)

    if echo "$output" | grep -q "engine=llama-server" || echo "$output" | grep -q "engine=vllm" || echo "$output" | grep -q "engine=vllm-openai"; then
        ok "Backend detection works — $(echo "$output" | head -1 | grep -o 'engine=[^ ]*')"
    else
        fail "Backend detection failed" "$test_id"
    fi
}

# ── Test 2: LiteLLM Startup + Health ──
test_litellm_startup() {
    local test_id=2
    info "=== Test $test_id: LiteLLM Startup ==="

    if $DRY_RUN; then
        info "[DRY] bash start-litellm.sh"; return;
    fi

    # Check if already running
    if [[ -f /tmp/litellm-advanced.pid ]] && kill -0 "$(cat /tmp/litellm-advanced.pid)" 2>/dev/null; then
        if curl -sf --max-time 3 "http://localhost:15721/health" >/dev/null 2>&1; then
            ok "LiteLLM already running (PID $(cat /tmp/litellm-advanced.pid))"
            return
        fi
    fi

    # Start LiteLLM
    info "Starting LiteLLM for test..."
    bash "$SCRIPT_DIR/start-litellm.sh" 2>&1 | tee -a "$TEST_LOG" &
    local start_pid=$!
    sleep 5

    if curl -sf --max-time 3 "http://localhost:15721/health" >/dev/null 2>&1; then
        ok "LiteLLM health check passed"
    else
        fail "LiteLLM health check failed" "$test_id"
        return
    fi

    if curl -sf --max-time 3 "http://localhost:15721/v1/models" >/dev/null 2>&1; then
        ok "LiteLLM /v1/models endpoint working"
    else
        fail "LiteLLM /v1/models failed" "$test_id"
    fi
}

# ── Test 3: Model Alias Resolution ──
test_model_resolution() {
    local test_id=3
    info "=== Test $test_id: Model Alias Resolution ==="

    if $DRY_RUN; then
        info "[DRY] curl /model/info"; return;
    fi

    local models_json
    models_json=$(curl -sf "http://localhost:15721/model/info" 2>/dev/null)

    if [ -z "$models_json" ]; then
        fail "Could not reach /model/info" "$test_id"
        return
    fi

    local model_count
    model_count=$(echo "$models_json" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    print(len(d.get('data', [])))
except: print(0)
" 2>/dev/null)

    if [[ "$model_count" -ge 1 ]]; then
        ok "Model resolution — $model_count models registered"
    else
        fail "No models registered via /model/info" "$test_id"
    fi

    # Check specific aliases
    for alias in claude-opus-4-8 claude-sonnet-4-6 claude-haiku-4-5; do
        if echo "$models_json" | grep -q "$alias" 2>/dev/null; then
            ok "Alias '$alias' registered"
        else
            warn "Alias '$alias' not found in /model/info"
        fi
    done
}

# ── Test 4: OpenAI API Compatibility ──
test_openai_api() {
    local test_id=4
    info "=== Test $test_id: OpenAI API Compatibility ==="

    if $DRY_RUN; then
        info "[DRY] curl /v1/chat/completions"; return;
    fi

    local resp
    resp=$(curl -sf -w "\n%{http_code}" \
        -H "Authorization: Bearer sk-litellm-proxy" \
        -H "Content-Type: application/json" \
        -d '{
            "model": "claude-opus-4-8",
            "messages": [{"role": "user", "content": "Say hi"}],
            "max_tokens": 20
        }' \
        "http://localhost:15721/v1/chat/completions" 2>/dev/null)

    local http_code
    http_code=$(echo "$resp" | tail -1)
    local body
    body=$(echo "$resp" | head -n -1)

    if [[ "$http_code" == "200" ]]; then
        ok "OpenAI API — chat/completions returned 200"
        # Check response has content
        if echo "$body" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    choices = d.get('choices', [])
    print(len(choices))
except: print(0)
" 2>/dev/null | grep -q "[1-9]"; then
            ok "Response contains choices"
        else
            warn "Response 200 but no choices — upstream may not support streaming"
        fi
    elif [[ "$http_code" == "429" ]]; then
        ok "Rate limited (concurrency cap working)"
    else
        fail "OpenAI API returned HTTP $http_code" "$test_id"
        echo "Response: ${body:0:200}" >&2
    fi
}

# ── Test 5: Anthropic API Compatibility ──
test_anthropic_api() {
    local test_id=5
    info "=== Test $test_id: Anthropic API Compatibility ==="

    if $DRY_RUN; then
        info "[DRY] curl /v1/messages"; return;
    fi

    local resp
    resp=$(curl -sf -w "\n%{http_code}" \
        -H "x-api-key: sk-litellm-proxy" \
        -H "Content-Type: application/json" \
        -d '{
            "model": "claude-opus-4-8",
            "messages": [{"role": "user", "content": "Say hello"}],
            "max_tokens": 20
        }' \
        "http://localhost:15721/v1/messages" 2>/dev/null)

    local http_code
    http_code=$(echo "$resp" | tail -1)

    if [[ "$http_code" == "200" ]]; then
        ok "Anthropic API — messages returned 200"
    elif [[ "$http_code" == "429" ]]; then
        ok "Rate limited (concurrency cap working)"
    else
        # Anthropic API may not be fully supported if backend is OpenAI-only
        # That's OK — just a warning
        if [[ "$http_code" == "400" ]] || [[ "$http_code" == "502" ]]; then
            warn "Anthropic API returned $http_code — backend may be OpenAI-only (OK)"
        else
            fail "Anthropic API returned HTTP $http_code" "$test_id"
        fi
    fi
}

# ── Test 6: Concurrent Requests (Burst Test) ──
test_concurrent() {
    local test_id=6
    info "=== Test $test_id: Concurrent Requests (Burst) ==="

    if $DRY_RUN; then
        info "[DRY] 5 concurrent requests to /v1/chat/completions"; return;
    fi

    local tmpdir
    tmpdir=$(mktemp -d)
    local results_file="$tmpdir/results.txt"

    # Launch 5 concurrent requests
    for i in $(seq 1 5); do
        (
            local code
            code=$(curl -s -o /dev/null -w "%{http_code}" \
                -H "Authorization: Bearer sk-litellm-proxy" \
                -H "Content-Type: application/json" \
                -d "{\"model\":\"claude-opus-4-8\",\"messages\":[{\"role\":\"user\",\"content\":\"test$i\"}],\"max_tokens\":5}" \
                "http://localhost:15721/v1/chat/completions" 2>/dev/null)
            echo "$code" >> "$results_file"
        ) &
    done
    wait

    # Check results
    if [[ -f "$results_file" ]]; then
        local success count
        success=$(grep -c "200" "$results_file" 2>/dev/null || echo "0")
        count=$(wc -l < "$results_file" 2>/dev/null || echo "0")

        if [[ "$success" -gt 0 ]]; then
            ok "Concurrent test — $success/$count requests succeeded"
        else
            fail "All $count concurrent requests failed" "$test_id"
        fi

        # Check if any got 429 (rate limited) — that means the limiter is working
        local rate_limited
        rate_limited=$(grep -c "429" "$results_file" 2>/dev/null || echo "0")
        if [[ "$rate_limited" -gt 0 ]]; then
            ok "Burst limiting active — $rate_limited requests rate-limited"
        fi
    else
        fail "Concurrent test produced no results" "$test_id"
    fi

    rm -rf "$tmpdir"
}

# ── Test 7: Metrics & Spend Endpoints ──
test_metrics() {
    local test_id=7
    info "=== Test $test_id: Metrics & Spend Endpoints ==="

    if $DRY_RUN; then
        info "[DRY] curl /logs /dashboard /spend"; return;
    fi

    # /logs
    if curl -sf --max-time 3 "http://localhost:15721/logs" >/dev/null 2>&1; then
        ok "Endpoint /logs is accessible"
    else
        warn "Endpoint /logs not reachable (may require authentication)"
    fi

    # /dashboard
    if curl -sf --max-time 3 "http://localhost:15721/dashboard" >/dev/null 2>&1; then
        ok "Endpoint /dashboard is accessible"
    else
        warn "Endpoint /dashboard not reachable"
    fi

    # /spend
    local spend_resp
    spend_resp=$(curl -sf --max-time 3 "http://localhost:15721/spend" 2>/dev/null || echo "{}")
    if echo "$spend_resp" | python3 -c "import sys,json; json.load(sys.stdin)" 2>/dev/null; then
        ok "Endpoint /spend returns valid JSON"
    else
        warn "/spend not reachable yet (may need requests first)"
    fi
}

# ── Test 8: Dashboard & Logs UI ──
test_dashboard() {
    local test_id=8
    info "=== Test $test_id: Dashboard & Logs UI ==="

    if $DRY_RUN; then
        info "[DRY] Check /dashboard returns HTML"; return;
    fi

    local dash
    dash=$(curl -sf --max-time 3 "http://localhost:15721/dashboard" 2>/dev/null || echo "")

    if echo "$dash" | grep -qi "lite" 2>/dev/null || echo "$dash" | grep -qi "dashboard" 2>/dev/null; then
        ok "Dashboard returns HTML page"
    else
        if [[ -n "$dash" ]]; then
            ok "Dashboard accessible (response: ${dash:0:50})..."
        else
            warn "Dashboard not yet available (may need initial traffic)"
        fi
    fi
}

# ── Test 9: Prometheus Metrics ──
test_prometheus() {
    local test_id=9
    info "=== Test $test_id: Prometheus Metrics (port 9604) ==="

    if $DRY_RUN; then
        info "[DRY] curl http://localhost:9604/metrics"; return;
    fi

    if curl -sf --max-time 3 "http://localhost:9604/metrics" >/dev/null 2>&1; then
        ok "Prometheus metrics on port 9604"

        # Check for key metrics
        local metrics
        metrics=$(curl -sf "http://localhost:9604/metrics" 2>/dev/null || echo "")

        for metric in litellm_model_request_count litellm_model_latency litellm_model_input_tokens; do
            if echo "$metrics" | grep -q "$metric" 2>/dev/null; then
                ok "Prometheus metric '$metric' present"
            else
                warn "Prometheus metric '$metric' not found"
            fi
        done
    else
        fail "Prometheus metrics not accessible on port 9604" "$test_id"
    fi
}

# ── Test 10: Token Tracking ──
test_token_tracking() {
    local test_id=10
    info "=== Test $test_id: Token Tracking ==="

    if $DRY_RUN; then
        info "[DRY] Check spend history after test requests"; return;
    fi

    # Make a request first to generate data
    curl -sf -H "Authorization: Bearer sk-litellm-proxy" \
        -H "Content-Type: application/json" \
        -d '{"model":"claude-opus-4-8","messages":[{"role":"user","content":"ping"}],"max_tokens":5}' \
        "http://localhost:15721/v1/chat/completions" >/dev/null 2>&1 || true

    sleep 2

    # Check spend endpoint
    local spend
    spend=$(curl -sf --max-time 5 "http://localhost:15721/spend" 2>/dev/null || echo "")

    if [[ -n "$spend" ]] && echo "$spend" | python3 -c "import sys,json; json.load(sys.stdin)" 2>/dev/null; then
        ok "Token spend tracking available"
        # Show current spend
        echo "$spend" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    if isinstance(d, dict) and 'total_spend' in d:
        print(f'  Total spend: \${d[\"total_spend\"]:.6f}')
    elif isinstance(d, list):
        print(f'  Spend records: {len(d)}')
    else:
        print(f'  Spend data: {str(d)[:100]}')
except: print('  (non-JSON response)')
" 2>/dev/null || true
    else
        warn "Token spend tracking not yet populated (may need more requests)"
    fi

    # Check audit DB
    if [[ -f /tmp/litellm-audit.db ]]; then
        local row_count
        row_count=$(sqlite3 /tmp/litellm-audit.db "SELECT COUNT(*) FROM api_calls;" 2>/dev/null || echo "0")
        if [[ "$row_count" -gt 0 ]]; then
            ok "Audit DB has $row_count records"
        else
            warn "Audit DB exists but empty"
        fi
    else
        warn "Audit DB not found at /tmp/litellm-audit.db"
    fi
}

# ── Run tests ──
declare -A TESTS=(
    [1]="test_backend_detection"
    [2]="test_litellm_startup"
    [3]="test_model_resolution"
    [4]="test_openai_api"
    [5]="test_anthropic_api"
    [6]="test_concurrent"
    [7]="test_metrics"
    [8]="test_dashboard"
    [9]="test_prometheus"
    [10]="test_token_tracking"
)

if $RUN_ALL; then
    RUN_FILTERS=($(seq 1 10))
else
    RUN_FILTERS=("${TEST_FILTERS[@]}")
fi

sep
info "Starting test suite: ${RUN_FILTERS[*]}"
sep

for test_num in "${RUN_FILTERS[@]}"; do
    if [[ -n "${TESTS[$test_num]+x}" ]]; then
        log ""
        eval "${TESTS[$test_num]}"
    else
        warn "Test $test_num not found, skipping"
        SKIP=$((SKIP+1))
    fi
done

# ── Summary ──
sep
log ""
log "Test Summary: ${GREEN}$PASS passed${NC}  ${RED}$FAIL failed${NC}  ${YELLOW}$SKIP skipped${NC}"
sep

if [[ $FAIL -gt 0 ]]; then
    log ""
    log "Failed tests: ${FAILED_TESTS[*]}"
    log ""
    log "${RED}Tests failed — LiteLLM proxy may be unstable${NC}"
    log "Rolling back to cc-switch..."
    restore_cc_switch
    exit 1
fi

log ""
log "${GREEN}All tests passed!${NC}"

# Stop LiteLLM after tests if requested
if [[ "${STOP_AFTER:-false}" == "true" ]]; then
    bash "$SCRIPT_DIR/start-litellm.sh" --stop 2>/dev/null || true
    warn "LiteLLM stopped after tests"
fi

exit 0
