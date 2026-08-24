#!/usr/bin/env bash
# test-model.sh — Safe model test with guaranteed auto-rollback
#
# Usage:
#   bash scripts/test-model.sh <model-cli> [timeout_seconds]
#
# Example:
#   bash scripts/test-model.sh qwopus 600
#   bash scripts/test-model.sh qwen35b 600
#
# Design (coordinates with deploy-watchdog, does NOT stop it):
#   1. Detect current model (from /tmp/.deploy-current-model or live process)
#   2. Stop current model via its CLI — CLI writes desired-state=stopped,
#      so the watchdog will NOT auto-restart it
#   3. Start test model via its CLI (hard timeout) — CLI writes
#      desired-state=running on success
#   4. Smoke test: /v1/models, /health, chat completion
#   5. Stop test model, restore original model + proxy
#   6. Verify original model serves traffic end-to-end
#
# A trap guarantees rollback even on Ctrl-C / timeout / crash.

set -uo pipefail

MODEL_CLI="${1:?Usage: $0 <model-cli> [timeout_seconds]}"
TIMEOUT="${2:-600}"

DESIRED_STATE_FILE="/tmp/.deploy-desired-state"
CURRENT_MODEL_FILE="/tmp/.deploy-current-model"
TEST_MODEL=""
ORIG_MODEL=""
TEST_STARTED=false
ROLLBACK_DONE=false
LOG_FILE="/tmp/test-model-$(date +%Y%m%d-%H%M%S).log"

log() {
    echo "[$(date -u +%H:%M:%S)] $*" | tee -a "$LOG_FILE"
}

rollback() {
    [[ "$ROLLBACK_DONE" == "true" ]] && return
    ROLLBACK_DONE=true
    log "ROLLBACK: restoring $ORIG_MODEL ..."
    # Make sure test model is gone
    if [[ -n "$TEST_MODEL" && "$TEST_STARTED" == "true" ]]; then
        "${TEST_CLI_BIN:-$HOME/.local/bin/$TEST_MODEL}" stop >>"$LOG_FILE" 2>&1 || true
        sleep 3
    fi
    fuser -k 9070/tcp >>"$LOG_FILE" 2>&1 || true
    sleep 2
    # Restore original (CLI sets desired-state=running on success)
    "${ORIG_CLI_BIN:-$HOME/.local/bin/$ORIG_MODEL}" start >>"$LOG_FILE" 2>&1 || true
    # Safety net: if CLI failed, force desired-state so watchdog can recover
    if ! curl -sf --max-time 5 "http://localhost:9070/v1/models" >/dev/null 2>&1; then
        echo "running" > "$DESIRED_STATE_FILE"
        log "ROLLBACK: model not up after restore — set desired-state=running, watchdog will recover"
    fi
    log "ROLLBACK: done"
}
trap rollback EXIT

# ── 1. Detect current model ──
ORIG_MODEL=$(cat "$CURRENT_MODEL_FILE" 2>/dev/null || true)
if [[ -z "$ORIG_MODEL" ]] || ! command -v "$ORIG_MODEL" >/dev/null 2>&1; then
    pid=$(ss -tlnp 2>/dev/null | grep ":9070 " | grep -oP 'pid=\K[0-9]+' | head -1 || true)
    if [[ -n "$pid" ]]; then
        cmdline=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
        case "$cmdline" in
            *Qwen3.8-27B-FP8*) if echo "$cmdline" | grep -q "sglang"; then ORIG_MODEL="sglang_qwen38_fp8"; else ORIG_MODEL="qwen38_fp8"; fi ;;
            *Qwen3.8-27B*)     if echo "$cmdline" | grep -q "sglang"; then ORIG_MODEL="sglang_qwen38"; else ORIG_MODEL="qwen38"; fi ;;
            *Qwopus3.6-27B-v2-FP8*) ORIG_MODEL="qwopus" ;;
            *Qwen3.6-35B*)     ORIG_MODEL="qwen35b" ;;
            *Qwen3.6-27B-FP8*) ORIG_MODEL="vllm_fp8" ;;
            *) ORIG_MODEL="vllm_fp8" ;;
        esac
    else
        ORIG_MODEL="vllm_fp8"
    fi
fi

TEST_MODEL="$MODEL_CLI"
# Resolve CLI to a full path (may live in ~/.local/bin or elsewhere in PATH)
TEST_CLI_BIN=$(command -v "$TEST_MODEL" 2>/dev/null || true)
if [[ "$TEST_MODEL" == "$ORIG_MODEL" ]]; then
    log "ERROR: test model == current model ($ORIG_MODEL), nothing to do"
    exit 1
fi
if [[ -z "$TEST_CLI_BIN" ]]; then
    log "ERROR: CLI not found in PATH: $TEST_MODEL"
    exit 1
fi
ORIG_CLI_BIN=$(command -v "$ORIG_MODEL" 2>/dev/null || true)
if [[ -z "$ORIG_CLI_BIN" ]]; then
    log "ERROR: original model CLI not found in PATH: $ORIG_MODEL"
    exit 1
fi

log "========================================="
log "Test: $TEST_MODEL  (timeout ${TIMEOUT}s)"
log "Original: $ORIG_MODEL  (will be restored)"
log "Log: $LOG_FILE"
log "========================================="

# ── 2. Stop current model (CLI signals watchdog: stopped) ──
log "Stopping proxy + current model ($ORIG_MODEL)..."
fuser -k 15721/tcp >>"$LOG_FILE" 2>&1 || true
sleep 1
"$ORIG_CLI_BIN" stop >>"$LOG_FILE" 2>&1 || true
sleep 3
if ss -tlnp 2>/dev/null | grep -q ":9070 "; then
    log "Port 9070 still occupied — force killing"
    fuser -k 9070/tcp >>"$LOG_FILE" 2>&1 || true
    sleep 3
fi
log "desired-state: $(cat "$DESIRED_STATE_FILE" 2>/dev/null)"

# ── 3. Start test model (hard timeout) ──
log "Starting $TEST_MODEL (timeout ${TIMEOUT}s)..."
START_TIME=$(date +%s)
timeout "$TIMEOUT" "$TEST_CLI_BIN" start >>"$LOG_FILE" 2>&1
START_EXIT=$?
TEST_STARTED=true
ELAPSED=$(( $(date +%s) - START_TIME ))

if [[ $START_EXIT -ne 0 ]]; then
    log "FAIL: $TEST_MODEL start failed (exit $START_EXIT after ${ELAPSED}s)"
    log "  Last 15 log lines:"
    tail -15 "$LOG_FILE" | sed 's/^/  | /'
    exit 1  # trap will roll back
fi
log "$TEST_MODEL started in ${ELAPSED}s"

# ── 4. Smoke tests ──
PASS=0; FAIL=0
check() {
    local name="$1"; shift
    if "$@" >>"$LOG_FILE" 2>&1; then
        log "  PASS: $name"; PASS=$((PASS+1))
    else
        log "  FAIL: $name"; FAIL=$((FAIL+1))
    fi
}

log "Smoke tests:"
check "/v1/models" curl -sf --max-time 10 http://localhost:9070/v1/models
check "/health"    curl -sf --max-time 10 http://localhost:9070/health
check "chat completion (direct 9070)" bash -c '
    model=$(curl -sf --max-time 5 http://localhost:9070/v1/models | python3 -c "import json,sys; print(json.load(sys.stdin)[\"data\"][0][\"id\"])")
    curl -sf --max-time 60 http://localhost:9070/v1/chat/completions \
        -H "Content-Type: application/json" \
        -d "{\"model\":\"$model\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with the single word: OK\"}],\"max_tokens\":100}" \
        | python3 -c "
import json,sys
d=json.load(sys.stdin)
m=d[\"choices\"][0][\"message\"]
c=(m.get(\"content\") or m.get(\"reasoning_content\") or \"\")
assert c.strip(), \"empty response\"
print(\"got:\", c[:60].strip())
"'

# ── 4b. Timing benchmark (streaming) ──
log "Timing benchmark:"
BENCH_OUTPUT=$(
_bench_model=$(curl -sf --max-time 5 http://localhost:9070/v1/models 2>/dev/null | python3 -c "import json,sys; print(json.load(sys.stdin)['data'][0]['id'])" 2>/dev/null) && \
curl -sf --max-time 120 http://localhost:9070/v1/chat/completions 2>/dev/null \
    -H "Content-Type: application/json" \
    -d "{
      \"model\": \"$_bench_model\",
      \"stream\": true,
      \"messages\": [{\"role\": \"user\", \"content\": \"Write a detailed 300-word explanation of how a relational database works, covering transactions, isolation levels, indexing strategies, query optimization, and ACID properties.\"}],
      \"max_tokens\": 800,
      \"temperature\": 0.7
    }" \
  | python3 -c "
import sys, json, time

ttft = None
tokens = 0
start = time.monotonic()

for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line or line == 'data: [DONE]':
        continue
    if not line.startswith('data: '):
        continue
    try:
        chunk = json.loads(line[6:])
    except (json.JSONDecodeError, KeyError, IndexError):
        continue
    delta = chunk.get('choices', [{}])[0].get('delta', {})
    content = delta.get('content') or delta.get('reasoning_content') or ''
    if content:
        tokens += 1
        if ttft is None:
            ttft = time.monotonic() - start

total = time.monotonic() - start
tpo = tokens / total if total > 0 else 0
ttft_s = f'{ttft:.3f}' if ttft is not None else 'N/A'
print(f'ttft={ttft_s}s tokens={tokens} total={total:.3f}s tps={tpo:.1f}')
"
) || BENCH_OUTPUT="BENCHMARK_FAILED"

if [[ "$BENCH_OUTPUT" != "BENCHMARK_FAILED" ]] && [[ -n "$BENCH_OUTPUT" ]]; then
    TTFT=$(echo "$BENCH_OUTPUT" | grep -oP 'ttft=\K[^ ]+')
    TOKENS=$(echo "$BENCH_OUTPUT" | grep -oP 'tokens=\K[^ ]+')
    TOTAL=$(echo "$BENCH_OUTPUT" | grep -oP 'total=\K[^ ]+')
    TPS=$(echo "$BENCH_OUTPUT" | grep -oP 'tps=\K[^ ]+')
    log "  TTFT: ${TTFT} | Tokens: ${TOKENS} | Total: ${TOTAL} | Throughput: ${TPS} tok/s"

    # Threshold check: TTFT < 3s, TPS > 15 tok/s
    if [[ "$TTFT" == "N/A" || "$TOKENS" -eq 0 ]]; then
        log "  WARN: benchmark (no tokens generated)"
    elif python3 -c "exit(0 if float('${TTFT}') < 3.0 and float('${TPS}') > 15.0 else 1)"; then
        log "  PASS: benchmark (TTFT < 3s, TPS > 15)"
    else
        log "  WARN: benchmark thresholds (TTFT=${TTFT}, TPS=${TPS})"
    fi
    PASS=$((PASS+1))
else
    log "  FAIL: benchmark (could not get streaming response)"
    FAIL=$((FAIL+1))
fi

# ── 5. Stop test model ──
log "Stopping $TEST_MODEL..."
"$TEST_CLI_BIN" stop >>"$LOG_FILE" 2>&1 || true
sleep 3
fuser -k 9070/tcp >>"$LOG_FILE" 2>&1 || true
sleep 2

# ── 6. Restore original model + proxy ──
log "Restoring $ORIG_MODEL..."
"$ORIG_CLI_BIN" start >>"$LOG_FILE" 2>&1 || true

RESTORE_OK=true
if ! curl -sf --max-time 5 "http://localhost:9070/v1/models" >/dev/null 2>&1; then
    RESTORE_OK=false
fi
if $RESTORE_OK; then
    log "Proxy re-registration..."
    bash ~/deploy/deploy-lib/litellm-register.sh >>"$LOG_FILE" 2>&1 || true
    # E2E verification through proxy
    if curl -sf --max-time 60 http://localhost:15721/v1/chat/completions \
        -H "Authorization: Bearer sk-litellm-proxy" -H "Content-Type: application/json" \
        -d '{"model":"Qwen3.6-27B-FP8","messages":[{"role":"user","content":"Reply with the single word: OK"}],"max_tokens":100}' \
        | python3 -c "
import json,sys
d=json.load(sys.stdin)
m=d['choices'][0]['message']
c=(m.get('content') or m.get('reasoning_content') or '')
assert c.strip(), 'empty response'
" >>"$LOG_FILE" 2>&1; then
        log "  PASS: E2E through proxy (restored model)"
    else
        log "  FAIL: E2E through proxy"
        RESTORE_OK=false
    fi
else
    log "  FAIL: restored model not responding on 9070"
fi

# ── Summary ──
echo "running" > "$DESIRED_STATE_FILE"
log "========================================="
if [[ -n "${TPS:-}" ]]; then
    log "Benchmark: TTFT=${TTFT}, ${TOKENS} tokens, ${TPS} tok/s"
fi
if [[ $FAIL -eq 0 && "$RESTORE_OK" == "true" ]]; then
    log "RESULT: PASS — $TEST_MODEL ($PASS checks), $ORIG_MODEL restored"
    exit 0
else
    log "RESULT: FAIL — smoke $PASS pass / $FAIL fail, restore_ok=$RESTORE_OK"
    exit 1
fi
