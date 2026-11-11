#!/usr/bin/env bash
# agent-e2e-worker.sh — Run end-to-end tests over every registered Agent.
#
# Waits for the inference stack (vLLM :9070 + LiteLLM proxy :15721) to be ready,
# then runs each registered Agent's non-interactive e2e test IN PARALLEL and
# records a machine-readable summary.
#
# This worker is READ-ONLY with respect to the model: it only sends chat
# completions through the existing chain. It never starts/stops/reloads any
# model or proxy. Safe to run at boot.
#
# Launched (detached) by agent-e2e-boot.sh. Do not run it in the foreground of
# a boot-critical unit.
#
# Outputs:
#   logs/agent-e2e/boot-<stamp>.log     full run log
#   logs/agent-e2e/<agent>.log          per-agent raw output
#   logs/agent-e2e/latest.json          machine-readable summary (for TUI/user)

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")"/.. && pwd)"
LOG_DIR="$REPO_ROOT/logs/agent-e2e"
mkdir -p "$LOG_DIR"

STAMP="$(date +%Y%m%d-%H%M%S)"
RUN_LOG="$LOG_DIR/boot-$STAMP.log"
RESULT_JSON="$LOG_DIR/latest.json"
LOCK_FILE="/tmp/.agent-e2e-worker.lock"

# Agent test timeout (seconds). Grok is the slowest observed (~60s); leave headroom.
AGENT_TIMEOUT="${AGENT_TIMEOUT:-180}"
# How long to wait for the model + proxy to come up after boot (seconds).
READY_TIMEOUT="${READY_TIMEOUT:-600}"

PROMPT="Reply with exactly: E2E_OK"

BIN_CLAUDE="/home/xuefeiz2/.local/bin/claude"
BIN_OMP="/home/xuefeiz2/3rd/llm_agent/oh-my-pi/packages/coding-agent/dist/omp"
BIN_OPENCODE="/home/xuefeiz2/.bun/bin/opencode"
BIN_GROK="/home/xuefeiz2/3rd/grok-build/target/debug/xai-grok-pager"
BIN_JCODE="/home/xuefeiz2/.local/bin/jcode"
# DeepSeek Harness (dsh): source launch via tsx, Node 24.9 required (node:util
# parseEnv). The harness resolves its node_modules from its own cwd, so the test
# cds there; DEEPSEEK_API_KEY is the LiteLLM master key, the profile overlay
# routes the headless provider at the local proxy.
BIN_DSH_REPO="/home/xuefeiz2/3rd/deepseek-harness"
BIN_DSH_BIN="$BIN_DSH_REPO/apps/cli/src/bin.ts"
BIN_DSH_NODE="/home/xuefeiz2/.nvm/versions/node/v24.15.0/bin/node"
BIN_DSH_PATCH="/home/xuefeiz2/.dsh/profiles/headless/e2e-local-proxy.patch.yml"

# Isolated HOME for OMP so its test config never touches the user's real ~/.omp.
OMP_HOME="$LOG_DIR/omp-home"

log() { echo "[$(date +%H:%M:%S)] $*" | tee -a "$RUN_LOG"; }

# ── Single-instance guard (never run two boot e2e sweeps at once) ───────────
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[$(date +%H:%M:%S)] another agent-e2e-worker is running; exiting" >> "$RUN_LOG"
    exit 0
fi

# ── Readiness wait ───────────────────────────────────────────────────────────
port_up() { curl -s -m 3 -o /dev/null "http://127.0.0.1:$1" 2>/dev/null; }

backend_ready() {
    curl -s -m 5 "http://127.0.0.1:9070/v1/models" 2>/dev/null | grep -q '"id"'
}
proxy_ready() {
    curl -s -m 5 -H "Authorization: Bearer sk-litellm-proxy" \
        "http://127.0.0.1:15721/v1/models" 2>/dev/null | grep -q '"id"'
}

wait_ready() {
    log "Waiting for backend :9070 + proxy :15721 (up to ${READY_TIMEOUT}s)..."
    local waited=0
    until backend_ready && proxy_ready; do
        if (( waited >= READY_TIMEOUT )); then
            log "FATAL: stack not ready after ${READY_TIMEOUT}s — aborting e2e sweep"
            write_result "skipped" "stack-not-ready"
            return 1
        fi
        sleep 5
        waited=$((waited + 5))
    done
    log "Stack ready after ${waited}s."

    # ccxray (:5577) is Claude Code's entry point. Soft wait — if it lags, the
    # claude test will surface it; do not block the whole sweep on it.
    local cw=0
    until port_up 5577; do
        (( cw >= 120 )) && { log "WARN: ccxray :5577 not up after 120s (claude test may fail)"; break; }
        sleep 3; cw=$((cw + 3))
    done
    return 0
}

# ── Per-agent tests (each writes its own log, returns 0=PASS 1=FAIL) ────────
# Each function: runs the agent non-interactively, greps for the success marker.
test_claude() {
    timeout "$AGENT_TIMEOUT" "$BIN_CLAUDE" -p "$PROMPT" >"$LOG_DIR/claude.log" 2>&1
    local rc=$?
    (( rc != 0 )) && { log "claude: exit $rc"; return 1; }
    grep -q "E2E_OK" "$LOG_DIR/claude.log"
}

test_omp() {
    mkdir -p "$OMP_HOME/.omp/agent"
    cat > "$OMP_HOME/.omp/agent/models.yml" <<'EOF'
providers:
  local-proxy:
    baseUrl: http://127.0.0.1:15721/v1
    apiKey: sk-litellm-proxy
    api: openai-completions
    models:
      - id: Qwen3.6-27B-FP8
        name: Qwen3.6-27B-FP8 (local proxy)
        contextWindow: 200000
        maxTokens: 8192
        supportsTools: true
EOF
    HOME="$OMP_HOME" timeout "$AGENT_TIMEOUT" "$BIN_OMP" -p --no-session \
        --model local-proxy/Qwen3.6-27B-FP8 "$PROMPT" >"$LOG_DIR/omp.log" 2>&1
    local rc=$?
    (( rc != 0 )) && { log "omp: exit $rc"; return 1; }
    grep -q "E2E_OK" "$LOG_DIR/omp.log"
}

test_opencode() {
    timeout "$AGENT_TIMEOUT" "$BIN_OPENCODE" run --pure \
        -m local/Qwen3.6-27B-FP8 "$PROMPT" >"$LOG_DIR/opencode.log" 2>&1
    local rc=$?
    (( rc != 0 )) && { log "opencode: exit $rc"; return 1; }
    grep -q "E2E_OK" "$LOG_DIR/opencode.log"
}

test_grok() {
    timeout "$AGENT_TIMEOUT" "$BIN_GROK" -p "$PROMPT" >"$LOG_DIR/grok.log" 2>&1
    local rc=$?
    (( rc != 0 )) && { log "grok: exit $rc"; return 1; }
    grep -q "E2E_OK" "$LOG_DIR/grok.log"
}

test_jcode() {
    # jcode has no plain one-shot prompt mode that is reliable headless; its
    # built-in provider-doctor exercises chat + streaming + tool-calls end-to-end.
    timeout "$AGENT_TIMEOUT" "$BIN_JCODE" provider-doctor openai-compatible \
        --tier full >"$LOG_DIR/jcode.log" 2>&1
    local rc=$?
    (( rc != 0 )) && { log "jcode: exit $rc"; return 1; }
    grep -q "Verdict: READY" "$LOG_DIR/jcode.log"
}

test_dsh() {
    # DeepSeek Harness one-shot headless profile over the local proxy. tsx
    # source-launch needs the harness repo as cwd and its node 24 (node:util
    # parseEnv); the overlay pins the local proxy + serving alias.
    (cd "$BIN_DSH_REPO" && timeout "$AGENT_TIMEOUT" \
        DEEPSEEK_API_KEY=sk-litellm-proxy DSH_TELEMETRY_DISABLED=1 \
        "$BIN_DSH_NODE" --import tsx/esm "$BIN_DSH_BIN" \
        --profile headless --patch "$BIN_DSH_PATCH" "$PROMPT") \
        >"$LOG_DIR/dsh.log" 2>&1
    local rc=$?
    (( rc != 0 )) && { log "dsh: exit $rc"; return 1; }
    grep -q "E2E_OK" "$LOG_DIR/dsh.log"
}

# ── Result writer ────────────────────────────────────────────────────────────
# Args: overall model, then name status dur triples.
write_result() {
    local overall="$1" model="$2"; shift 2
    local all_pass="false"
    [[ "$overall" == "all_pass" ]] && all_pass="true"
    local results=""
    while (( $# >= 3 )); do
        local name="$1" status="$2" dur="$3"; shift 3
        results+="    \"$name\": {\"status\": \"$status\", \"duration_s\": $dur},"$'\n'
    done
    # Drop the trailing newline+comma on the last entry to keep the JSON valid.
    results="${results%$'\n'}"
    results="${results%,}"
    cat > "$RESULT_JSON" <<EOF
{
  "timestamp": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "model": "$model",
  "overall": "$overall",
  "all_pass": $all_pass,
  "results": {
$results
  },
  "log": "$RUN_LOG"
}
EOF
    log "Summary written to $RESULT_JSON (overall=$overall)"
}

# ── Main ─────────────────────────────────────────────────────────────────────
main() {
    log "=== agent e2e sweep start (stamp $STAMP) ==="

    wait_ready || {
        write_result "skipped" "stack-not-ready"
        log "=== sweep aborted (stack not ready) ==="
        exit 1
    }

    # Record which physical model is actually serving (all serve the same alias).
    local model_root
    model_root="$(curl -s -m 5 http://127.0.0.1:9070/v1/models 2>/dev/null \
        | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["data"][0].get("root","?"))' 2>/dev/null || echo "?")"
    log "Serving model root: $model_root"

    # Launch every agent test in parallel. Each job writes its own result file
    # "STATUS dur" so the main loop can report accurate per-agent timings.
    local -a names=(claude omp opencode grok jcode dsh)
    local -a pids=()
    for name in "${names[@]}"; do
        rm -f "$LOG_DIR/.res-$name"
        (
            t0=$SECONDS
            if "test_$name" 9>&-; then echo "PASS $((SECONDS - t0))" > "$LOG_DIR/.res-$name"
            else echo "FAIL $((SECONDS - t0))" > "$LOG_DIR/.res-$name"; fi
        ) 9>&- &
        pids+=("$!")
    done

    # Collect results (do not abort the sweep on a single failure).
    local overall="all_pass"
    local -a summary=()
    for i in "${!names[@]}"; do
        local name="${names[$i]}"
        wait "${pids[$i]}"
        local res status dur
        res="$(cat "$LOG_DIR/.res-$name" 2>/dev/null)" || res="FAIL -1"
        status="${res%% *}"; dur="${res##* }"
        if [[ "$status" == "PASS" ]]; then
            log "PASS  $name (${dur}s)"
        else
            log "FAIL  $name (${dur}s) — see $LOG_DIR/$name.log"
            overall="some_failed"
        fi
        summary+=("$name" "$status" "$dur")
    done

    write_result "$overall" "Qwen3.6-27B-FP8 (root: $model_root)" "${summary[@]}"
    log "=== agent e2e sweep done (overall=$overall) ==="
    [[ "$overall" == "all_pass" ]] && exit 0 || exit 2
}

main
