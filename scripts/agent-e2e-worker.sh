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
# 2026-12-13: 600 → 900。冷启实测：端口开 599 s，引擎真正可用（fired up）
# 719 s，首个 agent 请求 752 s。旧的 600 s 在最坏情况下会在模型刚要好的
# 那一刻把整个 sweep 判成 "stack-not-ready" 跳过 —— 11-07 / 11-08 两次都在
# 600 s 处 abort 过。900 与 CLI 的 READY_TIMEOUT=1800 相比仍偏保守，
# 但比 600 现实。
READY_TIMEOUT="${READY_TIMEOUT:-900}"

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

# ── 就绪判据：必须走数据路径，不能只看端口 ────────────────────────────────
#
# 2026-12-13 实测的坑：端口 09:17:01 就开了（`/v1/models` 200），
# 但引擎随后卡在 freeze_gc 上 **105 秒**，期间所有真实请求挂死。
# 旧的判据（只看 `/v1/models` 里有没有 "id"）在这一刻判 "ready"，
# 于是 4 个 agent 全部在这个窗口里测试失败 —— 而且没有任何一层报出
# "服务是坏的"。这正是 AGENTS.md 写的那条教训：
#     *A health check that doesn't test the actual data path is not a health check.*
#
# 所以：真发一个 chat 请求，并按「身份 + 出词」两层确认
# （判定复用 deploy-lib/verify_routing_check.py，可单测）。
#
#   · 后端：SGLang 会原样回显请求里的 model 名，所以身份层是空的，
#     真正起作用的是「出词」层。
#   · 代理：LiteLLM 报的是**它自己路由到的**模型，身份层在这里才有意义。

ROUTING_CHECK="${DEPLOY_ROOT:-/home/xuefeiz2/deploy}/deploy-lib/verify_routing_check.py"

_chat_produces_tokens() {
    # $1 = base url, $2 = model, $3 = 是否需要 auth header
    local base="$1" model="$2" auth="$3" resp verdict
    [[ -z "$model" ]] && return 1
    resp=$(curl -sf -m 90 \
        ${auth:+-H "Authorization: Bearer $auth"} \
        -H "Content-Type: application/json" \
        -d "{\"model\":\"${model}\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":16}" \
        "${base}/v1/chat/completions" 2>/dev/null) || true
    [[ -z "$resp" ]] && return 1
    verdict=$(printf '%s' "$resp" | EXPECTED_MODEL="$model" \
        python3 "$ROUTING_CHECK" 2>/dev/null) || verdict="PARSE_FAIL"
    [[ "$verdict" == "OK" ]]
}

_backend_model() {
    curl -s -m 10 "http://127.0.0.1:9070/v1/models" 2>/dev/null | \
        python3 -c "import sys,json; d=json.load(sys.stdin); print((d.get('data') or [{}])[0].get('id',''))" 2>/dev/null
}

backend_ready() {
    # 真发一次请求并确认后端真的生成了东西（不只是端口回 200）
    _chat_produces_tokens "http://127.0.0.1:9070" "$(_backend_model)" ""
}

proxy_ready() {
    # 代理这条路径才是 agent 真正走的：身份 + 出词都要过
    local model
    model=$(curl -s -m 10 -H "Authorization: Bearer sk-litellm-proxy" \
        "http://127.0.0.1:15721/v1/models" 2>/dev/null | \
        python3 -c "import sys,json; d=json.load(sys.stdin); print((d.get('data') or [{}])[0].get('id',''))" 2>/dev/null)
    _chat_produces_tokens "http://127.0.0.1:15721" "$model" "sk-litellm-proxy"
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
    # 2026-12-13: 去掉 --pure —— 这个 opencode 版本没有这个 flag，
    # 旧调用直接 "Unrecognized flag: --pure" 秒退（开机时记成 "opencode: exit 1"，
    # 看起来像模型没就绪，其实是脚本自己的锅）。--auto 自动批准权限，
    # 无头跑的时候没人点"允许"。
    timeout "$AGENT_TIMEOUT" "$BIN_OPENCODE" run --auto \
        -m local/Qwen3.6-27B-FP8 "$PROMPT" >"$LOG_DIR/opencode.log" 2>&1
    local rc=$?
    (( rc != 0 )) && { log "opencode: exit $rc"; return 1; }
    grep -q "E2E_OK" "$LOG_DIR/opencode.log"
}

test_grok() {
    # 2026-12-13: grok 默认走 magpie 网关（:3425），而那个网关**没有开机服务**
    # → 开机后 grok 默认模型是坏的（"Not signed in" → 退回 xAI 登录）。
    # 这里显式走本地链路（~/.grok/config.toml 的 [model.local] → LiteLLM 代理），
    # 保证 e2e 测的是"agent 能不能通过本机模型干活"，而不是"网关有没有起"。
    LITELLM_API_KEY=sk-litellm-proxy timeout "$AGENT_TIMEOUT" \
        "$BIN_GROK" -m local -p "$PROMPT" >"$LOG_DIR/grok.log" 2>&1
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
    # 2026-12-13: `timeout 180 DEEPSEEK_API_KEY=... cmd` 是错的 ——
    # timeout 把 "DEEPSEEK_API_KEY=sk-..." 当成了要执行的**命令名**，
    # 于是 "failed to run command 'DEEPSEEK_API_KEY=sk-litellm-proxy':
    # No such file or directory"（exit 127）。正确写法是用 env 前缀。
    (cd "$BIN_DSH_REPO" && timeout "$AGENT_TIMEOUT" \
        env DEEPSEEK_API_KEY=sk-litellm-proxy DSH_TELEMETRY_DISABLED=1 \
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
        | python3 -c 'import sys,json; d=json.load(sys.stdin); m=(d.get("data") or [{}])[0]; print(m.get("root") or m.get("owned_by") or m.get("id") or "?")' 2>/dev/null || echo "?")"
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
