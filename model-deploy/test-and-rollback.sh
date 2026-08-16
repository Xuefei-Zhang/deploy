#!/usr/bin/env bash
# test-and-rollback.sh — Test new model with automatic rollback
#
# Usage:
#   timeout 300 bash model-deploy/test-and-rollback.sh <new-profile> <restore-profile>
#
# The script should be run under `timeout` for the overall time limit.
# On EXIT/INT/TERM, it rolls back to the restore profile.
#
# Example (5 minute timeout):
#   timeout 300 bash ~/deploy/model-deploy/test-and-rollback.sh qwen38-prod vllm-prod

set -u

NEW_PROFILE="${1:-}"
RESTORE_PROFILE="${2:-}"

if [ -z "$NEW_PROFILE" ] || [ -z "$RESTORE_PROFILE" ]; then
    echo "Usage: $0 <new-profile> <restore-profile>"
    echo "Example: timeout 300 bash $0 qwen38-prod vllm-prod"
    exit 1
fi

VLLM_PORT=9070
PROXY_PORT=15721
PROXY_AUTH="Bearer sk-litellm-proxy"

ROLLBACK_DONE=0
TEST_PASS=0
TEST_FAIL=0
TEST_TOTAL=0

# Source LiteLLM registration
source ~/deploy/deploy-lib/litellm-register.sh

# ── Colors ──
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

log()    { echo -e "$(date '+%H:%M:%S') $1"; }
error()  { log "${RED}✗ $1${NC}"; }
ok()     { log "${GREEN}✓ $1${NC}"; }
warn()   { log "${YELLOW}⚠ $1${NC}"; }
phase()  { log "${BLUE}>>> $1${NC}"; }
step()   { log "${CYAN}  → $1${NC}"; }

# ── Helpers ──
get_config_value() {
    python3 -c "
import yaml, sys
with open('$HOME/deploy/model-deploy/config.yaml') as f:
    cfg = yaml.safe_load(f)
profile = cfg.get('profiles',{}).get('${1}',{})
val = profile.get('${2}','')
if val: print(val)
" 2>/dev/null
}

# ── Rollback ──
rollback() {
    if [ "$ROLLBACK_DONE" -eq 1 ]; then return; fi
    ROLLBACK_DONE=1

    phase "ROLLBACK: Restoring ${RESTORE_PROFILE}..."

    # Kill all vLLM processes
    pkill -f "vllm serve" 2>/dev/null || true
    sleep 3

    # Force kill survivors on port
    fuser -k -9 "${VLLM_PORT}/tcp" 2>/dev/null || true
    sleep 2

    # Kill proxy
    kill_proxy_on_port 2>/dev/null || true

    # Stop new profile service
    systemctl --user stop vllm-qwen38 2>/dev/null || true

    # Get restore script path
    local restore_script
    restore_script=$(get_config_value "$RESTORE_PROFILE" "start_script")
    if [ -z "$restore_script" ]; then
        error "No start_script found for ${RESTORE_PROFILE}"
        return 1
    fi
    restore_script=$(echo "$restore_script" | sed 's|~|$HOME|')

    # Start restore profile
    step "Starting ${RESTORE_PROFILE} via $(basename "$restore_script")..."
    if [ -f "$restore_script" ]; then
        bash "$restore_script" start 2>&1 || {
            error "Restore script failed, trying systemd..."
            local sd_svc
            sd_svc=$(get_config_value "$RESTORE_PROFILE" "systemd_service")
            systemctl --user start "$sd_svc" 2>&1 || true
        }

        # Wait for restore
        local restore_wait=0
        while [ "$restore_wait" -lt 180 ]; do
            if curl -sf "http://localhost:${VLLM_PORT}/v1/models" >/dev/null 2>&1; then
                ok "Restore profile ${RESTORE_PROFILE} is back on port ${VLLM_PORT}"
                # Re-register LiteLLM
                register_litellm "$VLLM_PORT" true 2>&1 || warn "LiteLLM re-registration had issues"
                return 0
            fi
            sleep 2
            restore_wait=$((restore_wait + 2))
        done
        error "Restore profile failed to come up within 180s"
        return 1
    else
        error "Restore script not found: $restore_script"
        return 1
    fi
}

# ── Trap: always rollback on exit ──
trap 'rollback' EXIT INT TERM

# ── Test helpers ──
run_test() {
    local name="$1"
    shift
    TEST_TOTAL=$((TEST_TOTAL + 1))

    step "[Test $TEST_TOTAL] $name"
    if "$@" >/dev/null 2>&1; then
        ok "[$name] PASSED"
        TEST_PASS=$((TEST_PASS + 1))
    else
        error "[$name] FAILED"
        TEST_FAIL=$((TEST_FAIL + 1))
    fi
}

# ── Tests ──
test_backend_models() {
    local resp
    resp=$(curl -sf --max-time 5 "http://localhost:${VLLM_PORT}/v1/models") || return 1
    echo "$resp" | python3 -c "import sys,json; data=json.load(sys.stdin); assert len(data.get('data',[]))>0"
}

test_backend_metrics() {
    local resp
    resp=$(curl -sf --max-time 5 "http://localhost:${VLLM_PORT}/metrics") || return 1
    echo "$resp" | grep -q "vllm:"
}

test_proxy_health() {
    local resp
    resp=$(curl -sf --max-time 5 -H "Authorization: ${PROXY_AUTH}" "http://localhost:${PROXY_PORT}/health") || return 1
    echo "$resp" | python3 -c "import sys,json; json.load(sys.stdin)"
}

test_proxy_models() {
    local resp
    resp=$(curl -sf --max-time 5 -H "Authorization: ${PROXY_AUTH}" "http://localhost:${PROXY_PORT}/v1/models") || return 1
    echo "$resp" | python3 -c "import sys,json; data=json.load(sys.stdin); assert len(data.get('data',[]))>0"
}

test_basic_inference() {
    local resp
    resp=$(curl -sf --max-time 60 \
        -H "Authorization: ${PROXY_AUTH}" \
        -H "Content-Type: application/json" \
        -d '{
            "model": "Qwen3.6-27B-FP8",
            "messages": [{"role": "user", "content": "Say hi in one word."}],
            "max_tokens": 10
        }' \
        "http://localhost:${PROXY_PORT}/v1/chat/completions") || return 1
    echo "$resp" | python3 -c "
import sys, json
data = json.load(sys.stdin)
content = data.get('choices',[{}])[0].get('message',{}).get('content','')
sys.exit(0 if content.strip() else 1)
"
}

test_streaming() {
    local resp
    resp=$(curl -sf --max-time 30 \
        -H "Authorization: ${PROXY_AUTH}" \
        -H "Content-Type: application/json" \
        -H "Accept: text/event-stream" \
        -d '{
            "model": "Qwen3.6-27B-FP8",
            "messages": [{"role": "user", "content": "Count 1 to 3."}],
            "max_tokens": 30,
            "stream": true
        }' \
        "http://localhost:${PROXY_PORT}/v1/chat/completions") || return 1
    echo "$resp" | grep -q "data:"
}

test_tool_calling() {
    local resp
    resp=$(curl -sf --max-time 60 \
        -H "Authorization: ${PROXY_AUTH}" \
        -H "Content-Type: application/json" \
        -d '{
            "model": "Qwen3.6-27B-FP8",
            "messages": [{"role": "user", "content": "What is 2+3?"}],
            "max_tokens": 200,
            "tools": [{"type": "function", "function": {"name": "add", "description": "Add two numbers", "parameters": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}, "required": ["a","b"]}}}]
        }' \
        "http://localhost:${PROXY_PORT}/v1/chat/completions") || return 1
    echo "$resp" | python3 -c "import sys,json; json.load(sys.stdin)"
}

test_anthropic_format() {
    local resp
    resp=$(curl -sf --max-time 60 \
        -H "Authorization: ${PROXY_AUTH}" \
        -H "Content-Type: application/json" \
        -d '{
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "Say hi."}],
            "max_tokens": 10
        }' \
        "http://localhost:${PROXY_PORT}/v1/messages") || return 1
    echo "$resp" | python3 -c "
import sys, json
data = json.load(sys.stdin)
content = data.get('content', [])
has_text = any(c.get('text') for c in content)
sys.exit(0 if has_text else 1)
"
}

# ── Main ──
main() {
    echo ""
    echo "${BLUE}╔══════════════════════════════════════════════════════════╗${NC}"
    echo "${BLUE}║  Test & Rollback: ${NEW_PROFILE} → ${RESTORE_PROFILE}${NC}"
    echo "${BLUE}╚══════════════════════════════════════════════════════════╝${NC}"
    echo ""

    # ── Phase 1: Deploy new profile ──
    phase "Phase 1: Deploying ${NEW_PROFILE}"

    # Stop other running profiles
    for profile in vllm-prod qwopus qwen35b; do
        [ "$profile" = "$NEW_PROFILE" ] && continue
        local pid
        pid=$(pgrep -f "vllm serve.*${profile}\|llama-server.*${profile}" 2>/dev/null) || true
        if [ -n "$pid" ]; then
            step "Stopping ${profile}"
            local sd_svc
            sd_svc=$(get_config_value "$profile" "systemd_service")
            systemctl --user stop "$sd_svc" 2>/dev/null || true
            sleep 2
        fi
    done

    # Kill any lingering vLLM on port
    pkill -f "vllm serve" 2>/dev/null || true
    sleep 2
    fuser -k "${VLLM_PORT}/tcp" 2>/dev/null || true
    sleep 1

    # Kill proxy
    kill_proxy_on_port 2>/dev/null || true

    # Start new profile
    local new_script
    new_script=$(get_config_value "$NEW_PROFILE" "start_script")
    new_script=$(echo "$new_script" | sed 's|~|$HOME|')

    step "Starting ${NEW_PROFILE}..."
    if [ -f "$new_script" ]; then
        bash "$new_script" start 2>&1
    else
        error "Start script not found: $new_script"
        exit 1
    fi

    ok "Deploy complete"
    echo ""

    # ── Phase 2: Run tests ──
    phase "Phase 2: Running basic tests"

    run_test "Backend /v1/models" test_backend_models
    run_test "Backend /metrics" test_backend_metrics
    run_test "Proxy /health" test_proxy_health
    run_test "Proxy /v1/models" test_proxy_models
    run_test "Basic inference" test_basic_inference
    run_test "SSE streaming" test_streaming
    run_test "Tool calling" test_tool_calling
    run_test "Anthropic format" test_anthropic_format

    # ── Phase 3: Results ──
    echo ""
    echo "${BLUE}══════════════════════════════════════════════════════════${NC}"
    echo "  ${GREEN}PASSED: $TEST_PASS${NC}  ${RED}FAILED: $TEST_FAIL${NC}  Total: $TEST_TOTAL"

    if [ "$TEST_FAIL" -eq 0 ]; then
        echo "  ${GREEN}RESULT: All tests passed — ${NEW_PROFILE} is running${NC}"
        echo "  ${YELLOW}NOTE: Disabling auto-rollback on success${NC}"
        # Disable rollback trap on success
        trap - EXIT INT TERM
        ROLLBACK_DONE=1
    else
        echo "  ${RED}RESULT: $TEST_FAIL test(s) failed — rolling back to ${RESTORE_PROFILE}${NC}"
        exit 1  # Triggers rollback via trap
    fi
    echo "${BLUE}══════════════════════════════════════════════════════════${NC}"
    echo ""
}

main "$@"
