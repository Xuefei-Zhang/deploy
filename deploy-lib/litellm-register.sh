#!/usr/bin/env bash
# litellm-register.sh — Register current backend model with LiteLLM proxy
#
# After deploying a model, call register_litellm to:
# 1. Generate LiteLLM config from backend /v1/models
# 2. Start or gracefully restart LiteLLM
# 3. Verify /v1/models returns the correct model name
#
# Usage:
#   source deploy-lib/litellm-register.sh
#   register_litellm <port> [restart]
#
# Arguments:
#   port      Backend port (default: 9070)
#   restart   "true" to restart LiteLLM if config changed, "false" to only
#             start LiteLLM if not already running (default: true)
#
# Exit codes:
#   0 — success (or non-fatal warning)
#   1 — failure (fatal)

DEPLOY_DIR="$(cd "$HOME/deploy" && pwd)"
PROXY_DIR="${DEPLOY_DIR}/proxy-switch"
GENERATE_SCRIPT="${PROXY_DIR}/core/generate-litellm-config.py"
TEMPLATE="${PROXY_DIR}/litellm-proxy-config.template.yaml"
CONFIG="${PROXY_DIR}/litellm-proxy-config.yaml"
LITELLM_PID_FILE="/tmp/litellm-advanced.pid"
LITELLM_PORT=15721
ROUTING_CHECK="${DEPLOY_DIR}/deploy-lib/verify_routing_check.py"

kill_proxy_on_port() {
    # Kill ANY process on the proxy port, not just the one in the PID file.
    # Processes can be started from different sessions/venvs (systemd, manual, etc.)
    local pids
    pids=$(fuser "${LITELLM_PORT}/tcp" 2>/dev/null) || true
    for pid in $pids; do
        kill "$pid" 2>/dev/null || true
    done
    sleep 2
    # Force kill survivors
    pids=$(fuser "${LITELLM_PORT}/tcp" 2>/dev/null) || true
    for pid in $pids; do
        kill -9 "$pid" 2>/dev/null || true
    done
    sleep 1

    # Also clean up PID file
    if [[ -f "$LITELLM_PID_FILE" ]]; then
        local file_pid
        file_pid=$(cat "$LITELLM_PID_FILE" 2>/dev/null) || true
        [[ -n "$file_pid" ]] && kill "$file_pid" 2>/dev/null || true
    fi
}
start_litellm() {
    # Use the systemd service as the single process manager. This ensures the
    # correct venv (~/.venv, which has the 'backoff' dependency) and PYTHONPATH
    # are used. Spawning a bare `litellm` from PATH resolves to a wrapper in a
    # different venv that is missing dependencies and exits immediately.
    systemctl --user restart cc-switch-proxy.service

    local wait_count=0
    while ! curl -sf -H "Authorization: Bearer sk-litellm-proxy" \
            "http://localhost:${LITELLM_PORT}/health" >/dev/null 2>&1; do
        if [[ $wait_count -ge 30 ]]; then
            echo "  ERROR: LiteLLM failed to start within 30s"
            echo "  systemctl --user status cc-switch-proxy"
            return 1
        fi
        sleep 1
        wait_count=$((wait_count + 1))
    done

    return 0
}

verify_routing() {
    local backend_port="${1:-9070}"
    local test_model

    test_model=$(curl -sf "http://localhost:${backend_port}/v1/models" 2>/dev/null | \
        python3 -c "import sys,json; data=json.load(sys.stdin); print(data.get('data',[{}])[0].get('id',''))" 2>/dev/null) || true

    if [[ -z "$test_model" ]]; then
        echo "  WARNING: Could not detect backend model for routing test"
        return 0
    fi

    local response
    response=$(curl -sf -m 30 \
        -H "Authorization: Bearer sk-litellm-proxy" \
        -H "Content-Type: application/json" \
        -d "{
            \"model\": \"${test_model}\",
            \"messages\": [{\"role\": \"user\", \"content\": \"hi\"}],
            \"max_tokens\": 64
        }" \
        "http://localhost:${LITELLM_PORT}/v1/chat/completions" 2>/dev/null) || true

    if [[ -z "$response" ]]; then
        echo "  ERROR: Routing test failed — proxy returned empty response"
        return 1
    fi

    # 判定外置到 verify_routing_check.py（可单测）。旧版只看 message.content，
    # 而推理模型的 token 会先全落在 reasoning_content 上 ⇒ 假阴性（2026-10-20）。
    local result
    result=$(printf '%s' "$response" | EXPECTED_MODEL="$test_model" \
        python3 "$ROUTING_CHECK" 2>/dev/null) || result="PARSE_FAIL"

    if [[ "$result" == "OK" ]]; then
        echo "  Routing test passed (model: $test_model)"
        return 0
    elif [[ "$result" == MISMATCH* ]]; then
        echo "  ERROR: Routing points at the WRONG model — ${result#MISMATCH }"
        echo "  Requested: $test_model | Backend: localhost:${backend_port}"
        grep -E 'model_name|model:|api_base' "$CONFIG" 2>/dev/null | head -10
        return 1
    else
        echo "  WARNING: Routing test failed — $result"
        echo "  Model: $test_model | Backend: localhost:${backend_port}"
        grep -E 'model_name|model:|api_base' "$CONFIG" 2>/dev/null | head -10
        return 1
    fi
}

register_litellm() {
    local backend_port="${1:-9070}"
    local restart="${2:-true}"

    if [[ ! -f "$GENERATE_SCRIPT" || ! -f "$TEMPLATE" ]]; then
        echo "  ERROR: LiteLLM registration files missing"
        return 1
    fi

    python3 "$GENERATE_SCRIPT" \
        --port "$backend_port" \
        --template "$TEMPLATE" \
        --output "$CONFIG" \
        --timeout 10 2>&1

    if [[ $? -ne 0 ]]; then
        echo "  ERROR: generate-litellm-config.py failed"
        return 1
    fi

    # Detect if anything is on the proxy port (not just PID file, which is unreliable)
    local pids_on_port
    pids_on_port=$(fuser "${LITELLM_PORT}/tcp" 2>/dev/null) || true
    local is_proxy_running="false"
    [[ -n "$pids_on_port" ]] && is_proxy_running="true"

    # Check if config actually changed
    local config_changed="true"
    if [[ "$is_proxy_running" == "true" ]] && [[ -f "${CONFIG}.bak" ]]; then
        if diff -q "$CONFIG" "${CONFIG}.bak" >/dev/null 2>&1; then
            config_changed="false"
        fi
    fi

    if [[ "$is_proxy_running" == "true" ]] && [[ "$config_changed" == "false" ]]; then
        echo "  LiteLLM already registered (config unchanged)"
        verify_routing "$backend_port" || { echo "  Routing broken, forcing restart..."; config_changed="true"; }
        [[ "$config_changed" == "false" ]] && return 0
    fi

    [[ -f "$CONFIG" ]] && cp "$CONFIG" "${CONFIG}.bak"

    if [[ "$is_proxy_running" == "true" ]] && [[ "$restart" == "true" ]]; then
        kill_proxy_on_port
    fi

    start_litellm || return 1

    local models_response
    models_response=$(curl -sf "http://localhost:${LITELLM_PORT}/v1/models" 2>/dev/null) || true
    if [[ -n "$models_response" ]]; then
        local registered_models
        registered_models=$(echo "$models_response" | python3 -c "import sys,json; data=json.load(sys.stdin); print(' '.join(m['id'] for m in data.get('data',[])))" 2>/dev/null) || true
        if [[ -n "$registered_models" ]]; then
            echo "  Registered models: $registered_models"
        fi
    fi

    verify_routing "$backend_port" || return 1
    return 0
}

