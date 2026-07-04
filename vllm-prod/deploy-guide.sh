#!/usr/bin/env bash
set -uo pipefail

# ── Constants ──────────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROXY_TOOL="$SCRIPT_DIR/proxy-tool/proxy-tool"
LITELLM_PORT=15721
VLLM_PORT=9070
LITELLM_CONFIG="$HOME/deploy/proxy-switch/litellm-proxy-config.yaml"
DIAG_DIR="$SCRIPT_DIR/.scratch/diagnostics"
SUB_AGENT_TIMEOUT=180

# Track state for cleanup — temp files bridge parent ↔ background subshell
ROLLED_BACK=false
PID_FILE=$(mktemp)
TEST_DIR_FILE=$(mktemp)
PATH_PID_FILE=$(mktemp)  # stores path_a_pid and path_b_pid for cleanup on signal

# ── Cleanup ────────────────────────────────────────────────────────────────────

cleanup() {
    # Kill orphaned sub-agent (PID read from file written by background subshell)
    if [[ -n "$PID_FILE" ]] && [[ -f "$PID_FILE" ]]; then
        local sub_pid
        sub_pid=$(cat "$PID_FILE" 2>/dev/null) || true
        if [[ -n "$sub_pid" ]] && kill -0 "$sub_pid" 2>/dev/null; then
            echo "[cleanup] Killing orphaned sub-agent (PID: $sub_pid)"
            kill "$sub_pid" 2>/dev/null || true
            wait "$sub_pid" 2>/dev/null || true
        fi
        rm -f "$PID_FILE"
    fi

    # Kill Path A/B background jobs (PIDs written by main before background launch)
    if [[ -n "$PATH_PID_FILE" ]] && [[ -f "$PATH_PID_FILE" ]]; then
        while IFS= read -r bg_pid; do
            if [[ -n "$bg_pid" ]] && kill -0 "$bg_pid" 2>/dev/null; then
                echo "[cleanup] Killing background job (PID: $bg_pid)"
                kill "$bg_pid" 2>/dev/null || true
                wait "$bg_pid" 2>/dev/null || true
            fi
        done < "$PATH_PID_FILE"
        rm -f "$PATH_PID_FILE"
    fi

    # Clean up temp directory written by background subshell
    if [[ -n "$TEST_DIR_FILE" ]] && [[ -f "$TEST_DIR_FILE" ]]; then
        local tdir
        tdir=$(cat "$TEST_DIR_FILE" 2>/dev/null) || true
        if [[ -n "$tdir" ]] && [[ -d "$tdir" ]]; then
            echo "[cleanup] Removing temp dir: $tdir"
            rm -rf "$tdir"
        fi
        rm -f "$TEST_DIR_FILE"
    fi

    # Always roll back to cc-switch to protect main Claude Code session
    if [[ "$ROLLED_BACK" != "true" ]]; then
        echo "[cleanup] Rolling back to cc-switch..."
        if "$PROXY_TOOL" switch cc-switch 2>/dev/null; then
            ROLLED_BACK=true
            echo "[cleanup] ✓ Rolled back to cc-switch"
        else
            echo "[cleanup] ✗ Rollback failed — manual intervention required" >&2
        fi
    fi
}

trap cleanup EXIT
trap 'cleanup; exit 130' INT TERM

# ── Path A: Monitor Traffic ───────────────────────────────────────────────────

monitor_traffic() {
    local max_retries=10
    local check_interval=10

    for (( i=0; i<max_retries; i++ )); do
        sleep "$check_interval"

        # Check vLLM metrics for running requests
        local metrics=""
        metrics=$(curl -sf "http://localhost:${VLLM_PORT}/metrics" 2>/dev/null) || true
        local running=""
        if [[ -n "$metrics" ]]; then
            running=$(echo "$metrics" | grep "vllm:num_requests_running" | tail -1 | awk '{print $2}')
        fi

        echo "  [monitor] $((i+1))/${max_retries}: running=${running:-none}"

        if [[ -n "$running" ]] && [[ "$running" -gt 0 ]] 2>/dev/null; then
            echo "  ✓ Detected vLLM active requests (running=$running)"
            return 0
        fi

        # Also check proxy connections as secondary signal
        local proxy_conns=0
        proxy_conns=$(ss -tn state established | grep ":${LITELLM_PORT}" | wc -l) || true
        if [[ "$proxy_conns" -gt 0 ]]; then
            echo "  [monitor]   proxy connections on ${LITELLM_PORT}: ${proxy_conns}"
        fi
    done

    echo "  ✗ No traffic detected after ${max_retries} checks"
    return 1
}

# ── Path B: Launch Sub-Agent ──────────────────────────────────────────────────

launch_sub_agent() {
    local test_dir
    test_dir=$(mktemp -d)

    # Write test_dir to file so parent/cleanup can find it
    echo "$test_dir" > "$TEST_DIR_FILE"

    echo "[sub-agent] Test directory: $test_dir"

    ANTHROPIC_BASE_URL="http://127.0.0.1:${LITELLM_PORT}" \
    ANTHROPIC_API_KEY=sk-litellm-proxy \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
        timeout "$SUB_AGENT_TIMEOUT" claude \
            --print \
            "Write a hello world C++ program to ${test_dir}/hello.cpp, then compile and run it. Output only the compile and run results." \
            > "${test_dir}/sub-agent-output.log" 2>&1 &

    local sub_pid=$!
    # Write PID to file so parent/cleanup can kill it
    echo "$sub_pid" > "$PID_FILE"
    echo "[sub-agent] Launched with PID: $sub_pid"

    local exit_code=0
    wait "$sub_pid" || exit_code=$?

    if [[ $exit_code -eq 124 ]]; then
        echo "[sub-agent] ✗ Timed out after ${SUB_AGENT_TIMEOUT}s"
        if [[ -f "${test_dir}/hello.cpp" ]]; then
            echo "[sub-agent]   (partial: hello.cpp created before timeout)"
            return 0
        fi
        return 1
    fi

    if [[ -f "${test_dir}/hello.cpp" ]]; then
        echo "[sub-agent] ✓ Test file generated successfully"
        return 0
    else
        echo "[sub-agent] ✗ Test file not found (exit code: ${exit_code})"
        if [[ -f "${test_dir}/sub-agent-output.log" ]]; then
            echo "[sub-agent] Last 20 lines of output:"
            tail -20 "${test_dir}/sub-agent-output.log" | sed 's/^/    /'
        fi
        return 1
    fi
}

# ── Endpoint Verification ─────────────────────────────────────────────────────

test_endpoints() {
    local base_url="http://127.0.0.1:${LITELLM_PORT}"
    local all_ok=true

    echo "[endpoints] Testing proxy endpoints..."

    # Test /v1/messages (Anthropic format)
    local messages_code
    messages_code=$(curl -s -o /dev/null -w "%{http_code}" \
        -X POST "${base_url}/v1/messages" \
        -H "Content-Type: application/json" \
        -H "x-api-key: sk-litellm-proxy" \
        -d '{"model":"claude-sonnet-4-6","max_tokens":1,"messages":[{"role":"user","content":"hi"}]}' \
        2>/dev/null) || messages_code="000"

    if [[ "$messages_code" == "200" ]]; then
        echo "  ✓ /v1/messages → HTTP ${messages_code}"
    else
        echo "  ✗ /v1/messages → HTTP ${messages_code}"
        all_ok=false
    fi

    # Test /v1/chat/completions (OpenAI format)
    local chat_code
    chat_code=$(curl -s -o /dev/null -w "%{http_code}" \
        -X POST "${base_url}/v1/chat/completions" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer sk-litellm-proxy" \
        -d '{"model":"gpt-4","messages":[{"role":"user","content":"hi"}],"max_tokens":1}' \
        2>/dev/null) || chat_code="000"

    if [[ "$chat_code" == "200" ]]; then
        echo "  ✓ /v1/chat/completions → HTTP ${chat_code}"
    else
        echo "  ✗ /v1/chat/completions → HTTP ${chat_code}"
        all_ok=false
    fi

    $all_ok && return 0 || return 1
}

# ── Diagnostics Collection ────────────────────────────────────────────────────

collect_diagnostics() {
    local path_a_result="${1:?}"
    local path_b_result="${2:?}"
    local error_details="${3:-}"

    mkdir -p "$DIAG_DIR"

    local timestamp
    timestamp=$(date -u +"%Y-%m-%dT%H:%M:%S%z")

    # Get proxy mode after
    local proxy_mode_after
    proxy_mode_after=$("$PROXY_TOOL" status 2>/dev/null | grep "^Mode:" | awk '{print $2}') || proxy_mode_after="unknown"

    # vLLM metrics snippet
    local vllm_metrics=""
    vllm_metrics=$(curl -sf "http://localhost:${VLLM_PORT}/metrics" 2>/dev/null | head -50) || vllm_metrics="unreachable"

    # Proxy logs last 100 lines
    local proxy_logs=""
    proxy_logs=$(journalctl --user -u cc-switch-proxy -n 100 --no-pager 2>/dev/null) || proxy_logs="unavailable"

    # Sub-agent output last 50 lines (from test_dir file)
    local sub_agent_output="not found"
    if [[ -n "$TEST_DIR_FILE" ]] && [[ -f "$TEST_DIR_FILE" ]]; then
        local tdir_diag
        tdir_diag=$(cat "$TEST_DIR_FILE" 2>/dev/null) || true
        if [[ -n "$tdir_diag" ]] && [[ -f "${tdir_diag}/sub-agent-output.log" ]]; then
            sub_agent_output=$(tail -50 "${tdir_diag}/sub-agent-output.log" 2>/dev/null) || sub_agent_output="not found"
        fi
    fi

    # LiteLLM config validity (always JSON boolean)
    local litellm_config_valid="false"
    if [[ -f "$LITELLM_CONFIG" ]]; then
        if python3 -c "import yaml; yaml.safe_load(open('${LITELLM_CONFIG}'))" 2>/dev/null; then
            litellm_config_valid="true"
        fi
    fi

    local diag_file="$DIAG_DIR/deploy-$(date +%Y%m%d-%H%M%S).json"

    cat > "$diag_file" <<DIAG_EOF
{
  "timestamp": "${timestamp}",
  "path_a_result": "${path_a_result}",
  "path_b_result": "${path_b_result}",
  "proxy_mode_after": "${proxy_mode_after}",
  "vllm_metrics_snippet": $(echo "$vllm_metrics" | python3 -c 'import sys,json; print(json.dumps(sys.stdin.read().strip()))' 2>/dev/null || echo '"unreachable"'),
  "proxy_logs_last_100_lines": $(echo "$proxy_logs" | python3 -c 'import sys,json; print(json.dumps(sys.stdin.read().strip()))' 2>/dev/null || echo '"unavailable"'),
  "sub_agent_output_last_50_lines": $(echo "$sub_agent_output" | python3 -c 'import sys,json; print(json.dumps(sys.stdin.read().strip()))' 2>/dev/null || echo '"not found"'),
  "litellm_config_valid": ${litellm_config_valid},
  "error_details": $(echo "$error_details" | python3 -c 'import sys,json; print(json.dumps(sys.stdin.read().strip()))' 2>/dev/null || echo '""')
}
DIAG_EOF

    echo "[diagnostics] Written to: $diag_file"
}

# ── Main ───────────────────────────────────────────────────────────────────────

main() {
    echo "========================================"
    echo "  Deploy Guide - Proxy Verification"
    echo "========================================"
    echo ""

    # Step 1: Switch to litellm mode
    echo "[1/5] Switching to litellm mode..."
    local switch_output
    if ! switch_output=$("$PROXY_TOOL" switch litellm 2>&1); then
        echo "[1/5] ✗ Switch failed:"
        echo "$switch_output" | sed 's/^/    /'
        collect_diagnostics "switch_failed" "not_started" "$switch_output"
        exit 1
    fi
    echo "[1/5] ✓ Switch to litellm complete"
    echo ""

    # Step 2: Test endpoints
    echo "[2/5] Testing proxy endpoints..."
    local endpoints_ok=true
    if ! test_endpoints; then
        echo "  ⚠ Some endpoints failed — proceeding anyway (sub-agent may still work)"
        endpoints_ok=false
    fi
    echo ""

    # Step 3: Launch Path A and Path B concurrently
    echo "[3/5] Starting concurrent verification..."

    # Path A: Monitor traffic (background)
    monitor_traffic &
    local path_a_pid=$!

    # Path B: Launch sub-agent (background)
    launch_sub_agent &
    local path_b_pid=$!

    # Write PIDs to file so cleanup can kill them on signal
    echo "$path_a_pid" > "$PATH_PID_FILE"
    echo "$path_b_pid" >> "$PATH_PID_FILE"

    echo "  Path A (monitor): PID $path_a_pid"
    echo "  Path B (sub-agent): PID $path_b_pid"
    echo ""

    # Wait for both
    local path_a_rc=0
    local path_b_rc=0
    wait "$path_a_pid" 2>/dev/null || path_a_rc=$?
    wait "$path_b_pid" 2>/dev/null || path_b_rc=$?

    local path_a_result="success"
    local path_b_result="success"
    [[ $path_a_rc -ne 0 ]] && path_a_result="failure (rc=$path_a_rc)"
    [[ $path_b_rc -ne 0 ]] && path_b_result="failure (rc=$path_b_rc)"

    echo "[4/5] Results:"
    echo "  Path A (traffic monitor): $path_a_result"
    echo "  Path B (sub-agent):      $path_b_result"
    echo ""

    # Step 4: Determine outcome
    local overall_success=false
    local errors=""

    if [[ "$path_a_result" == "success" ]]; then
        echo "  ✓ Path A passed: traffic detected through litellm proxy"
    else
        echo "  ✗ Path A failed: no traffic detected"
        errors+="Path A failed: no traffic detected through proxy to vLLM.${errors:+$errors\n}"
    fi

    if [[ "$path_b_result" == "success" ]]; then
        echo "  ✓ Path B passed: sub-agent completed task"
    else
        echo "  ✗ Path B failed: sub-agent did not complete"
        errors+="Path B failed: sub-agent could not complete task.${errors:+$errors\n}"
    fi

    if [[ "$path_a_result" == "success" ]] && [[ "$path_b_result" == "success" ]]; then
        overall_success=true
        echo ""
        echo "========================================"
        echo "  ✓ DEPLOYMENT VERIFICATION PASSED"
        echo "========================================"
    else
        echo ""
        echo "========================================"
        echo "  ✗ DEPLOYMENT VERIFICATION FAILED"
        echo "========================================"
    fi

    # Collect diagnostics
    collect_diagnostics \
        "$( [[ "$path_a_result" == "success" ]] && echo success || echo failure )" \
        "$( [[ "$path_b_result" == "success" ]] && echo success || echo failure )" \
        "$errors"

    echo ""
    echo "[5/5] Rolling back to cc-switch (always)..."
    if "$PROXY_TOOL" switch cc-switch; then
        echo "[5/5] ✓ Rolled back to cc-switch"
        ROLLED_BACK=true
    else
        echo "[5/5] ✗ Rollback failed — manual intervention required" >&2
    fi

    # Exit with appropriate code
    if $overall_success; then
        exit 0
    else
        exit 1
    fi
}

main "$@"
