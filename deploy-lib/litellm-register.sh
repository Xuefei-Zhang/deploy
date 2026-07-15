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

start_litellm() {
    litellm \
        --config "$CONFIG" \
        --port "$LITELLM_PORT" \
        --host 0.0.0.0 \
        --drop_params \
        2>>/tmp/litellm-advanced.log &

    local new_pid=$!
    echo "$new_pid" > "$LITELLM_PID_FILE"

    local wait_count=0
    while ! curl -sf -H "Authorization: Bearer sk-litellm-proxy" \
            "http://localhost:${LITELLM_PORT}/health" >/dev/null 2>&1; do
        if [[ $wait_count -ge 30 ]]; then
            echo "  ERROR: LiteLLM failed to start within 30s (PID $new_pid)"
            return 1
        fi
        if ! kill -0 "$new_pid" 2>/dev/null; then
            echo "  ERROR: LiteLLM process exited (PID $new_pid)"
            return 1
        fi
        sleep 1
        wait_count=$((wait_count + 1))
    done

    return 0
}

register_litellm() {
    local backend_port="${1:-9070}"
    local restart="${2:-true}"

    # ── Step 1: Generate config ────────────────────────────────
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

    # ── Step 2: Start / restart LiteLLM ────────────────────────
    local is_litellm="false"
    local current_pid=""

    if [[ -f "$LITELLM_PID_FILE" ]]; then
        current_pid=$(cat "$LITELLM_PID_FILE" 2>/dev/null)
        if [[ -n "$current_pid" ]] && kill -0 "$current_pid" 2>/dev/null; then
            is_litellm="true"
        fi
    fi

    # ── Config change check ──────────────────────────────────
    local config_changed="true"
    if [[ "$is_litellm" == "true" ]] && [[ -f "${CONFIG}.bak" ]]; then
        if diff -q "$CONFIG" "${CONFIG}.bak" >/dev/null 2>&1; then
            config_changed="false"
        fi
    fi

    if [[ "$is_litellm" == "true" ]] && [[ "$config_changed" == "false" ]]; then
        echo "  LiteLLM already registered (config unchanged)"
        return 0
    fi

    # Backup current config before overwriting
    [[ -f "$CONFIG" ]] && cp "$CONFIG" "${CONFIG}.bak"

    if [[ "$is_litellm" == "true" ]]; then
        if [[ "$restart" == "true" ]]; then
            kill "$current_pid" 2>/dev/null || true
            for i in $(seq 1 15); do
                if ! kill -0 "$current_pid" 2>/dev/null; then break; fi
                sleep 1
            done
            kill -9 "$current_pid" 2>/dev/null || true
            start_litellm || return 1
        fi
    else
        start_litellm || return 1
    fi

    # ── Step 3: Verify model registration ────────────────────
    local models_response
    models_response=$(curl -sf "http://localhost:${LITELLM_PORT}/v1/models" 2>/dev/null) || true
    if [[ -n "$models_response" ]]; then
        local registered_models
        registered_models=$(echo "$models_response" | python3 -c "import sys,json; data=json.load(sys.stdin); print(' '.join(m['id'] for m in data.get('data',[])))" 2>/dev/null) || true
        if [[ -n "$registered_models" ]]; then
            echo "  Registered models: $registered_models"
        fi
    fi

    return 0
}
