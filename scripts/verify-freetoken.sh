#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# verify-freetoken.sh — Atomic A/B verification of the FreeToken profile
#
# THE sanctioned way to swap the :9070 model for verification. Interactive
# manual stop/start of the production model is NOT allowed: stopping 9070
# also stops every agent's backend on this box (including this script's
# invoker), so the whole stop → test → restore sequence must run as ONE
# self-contained process with a hard timeout and a trap that restores the
# original model on ANY exit path (success, failure, timeout, Ctrl-C).
#
# Phases:
#   0  detect & snapshot production on :9070 (model id + owning service)
#   1  stop production (desired-state=offloaded shields the swap window
#      from the watchdog), wait for port + GPU memory to free
#   2  start freetoken-ft, wait for :9070 readiness
#   3  tests: direct routing probe + E2E suite (no-deploy) + A/B bench
#   4  restore original service, verify model id AND real routing via
#      the :15721 proxy, restore desired-state=running
#
# Usage:   timeout 1500 bash scripts/verify-freetoken.sh
# Exit:    0 tests passed + restore verified
#          1 tests failed (restore completed and verified)
#          2 RESTORE FAILED — manual intervention required (9070 may be down)
#          3 aborted before touching anything (no recognizable production)
# ──────────────────────────────────────────────────────────────
set -uo pipefail
export PATH="$HOME/.local/bin:$PATH"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="/tmp/verify-freetoken-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT_DIR"
LOG="$OUT_DIR/run.log"

log()  { echo "[$(date +%H:%M:%S)] $*" | tee -a "$LOG"; }
fail() { log "FATAL: $*"; exit "${2:-3}"; }

# ── helpers ──────────────────────────────────────────────────
wait_port_free() {  # $1=port $2=timeout
    local start=$(date +%s)
    while ss -tln | grep -q ":$1 "; do
        (( $(date +%s) - start > ${2:-60} )) && return 1
        sleep 1
    done
    return 0
}

wait_gpu_free() {   # $1=needed-MiB $2=timeout
    local start=$(date +%s)
    while true; do
        local free; free=$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits | head -1)
        (( free >= ${1:-40960} )) && return 0
        (( $(date +%s) - start > ${2:-120} )) && return 1
        sleep 2
    done
}

wait_models() {     # $1=timeout — wait until :9070 answers /v1/models
    local start=$(date +%s)
    while ! curl -sf http://localhost:9070/v1/models >/dev/null 2>&1; do
        (( $(date +%s) - start > ${1:-180} )) && return 1
        sleep 2
    done
    return 0
}

model_id() {
    curl -sf http://localhost:9070/v1/models 2>/dev/null | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    print(d['data'][0]['id'] if d.get('data') else 'unknown')
except Exception:
    print('unknown')" 2>/dev/null || echo "unknown"
}

# Real end-to-end routing check through the :15721 proxy (AGENTS.md:
# /health 200 does NOT prove routing). max_tokens=300 so a reasoning model
# actually reaches the answer body.
verify_proxy_routing() {
    timeout 60 python3 - <<'EOF' 2>>"$LOG"
import json, urllib.request, sys
body = json.dumps({"model": "claude-sonnet-4-6",
                   "messages": [{"role": "user", "content": "Reply with exactly the word OK"}],
                   "max_tokens": 300, "temperature": 0, "stream": False}).encode()
req = urllib.request.Request("http://localhost:15721/v1/chat/completions",
                             data=body, headers={"Content-Type": "application/json",
                                                 "Authorization": "Bearer sk-litellm-proxy"})
r = json.load(urllib.request.urlopen(req, timeout=50))
c = r["choices"][0]["message"].get("content") or ""
sys.exit(0 if "OK" in c else 1)
EOF
}

set_desired() { echo "$1" > /tmp/.deploy-desired-state; }

# ── Phase 0: detect production ───────────────────────────────
# Known (pgrep-fragment, systemd-service, cli) triples, checked in order.
PRODUCTION=""   # "service|cli" of whatever owns :9070
PRODUCTION_PGREP=""
PROD_MODEL=""
detect_production() {
    local pid; pid=$(ss -tlnp | grep ":9070 " | grep -oP 'pid=\K[0-9]+' | head -1)
    [[ -n "$pid" ]] || return 1
    local cmd; cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null)
    PROD_MODEL=$(model_id)
    local frag rest service cli
    for entry in \
        "vllm serve /home/xuefeiz2/models/Qwen3.8-27B-FP8|vllm-qwen38-fp8|qwen38_fp8" \
        "vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8|vllm-fp8|vllm_fp8" \
        "Qwopus3.6-27B-v2-FP8|qwopus|qwopus" \
        "sglang serve /home/xuefeiz2/models/Qwen3.8-27B-FP8|sglang-qwen38-fp8|sglang_qwen38_fp8" \
        "sglang serve /home/xuefeiz2/models/Qwen3.8-27B|sglang-qwen38|sglang_qwen38" \
        "llama-server /home/xuefeiz2/models/Qwen3.6-35B|qwen35b|qwen35b"; do
        frag="${entry%%|*}"; rest="${entry#*|}"; service="${rest%%|*}"; cli="${rest#*|}"
        if [[ "$cmd" == *"$frag"* ]]; then
            PRODUCTION="$service|$cli"
            PRODUCTION_PGREP="$frag"
            return 0
        fi
    done
    log "  :9070 pid $pid cmd: ${cmd:0:100}"
    return 1
}

# ── restore (runs on EVERY exit path) ────────────────────────
# TOUCHED=true once we have actually stopped production; the trap only
# restores when something was disturbed. Aborting in Phase 0 (detection
# failure) must leave the untouched system exactly as it was.
RESTORE_DONE=false
RESTORE_OK=false
TOUCHED=false
restore_production() {
    # Re-assert the watchdog shield for the whole restore window. The
    # freetoken_ft CLI re-sets desired=running once the test model is ready
    # (its normal-use contract: "this is now production, protect it"), which
    # clobbers the Phase-1 offloaded. Left alone, the watchdog then sees
    # "9070 briefly down + desired=running" during the swap and cycles the
    # service on us — killing the half-loaded vllm and restarting the proxy
    # mid-verify (observed 2026-09-18: watchdog qwen38_fp8 stop/start at
    # 01:35:12/19 + proxy restart at 01:36:56 → script's routing probe
    # landed in the restart window → false exit 2). Setting offloaded lets
    # THIS script own the restore; main/trap re-set running afterward (and
    # on a failed restore, running hands recovery to the watchdog).
    set_desired offloaded
    # 1. kill whatever we started (freetoken)
    systemctl --user stop freetoken-ft >/dev/null 2>&1 || true
    pkill -9 -f "ft serve --model-path" 2>/dev/null || true
    wait_port_free 9070 60 || { log "  restore: port 9070 still occupied"; return 1; }
    # The freed port is NOT enough — the previous engine (freetoken or a
    # lingering vllm zombie) may still be releasing VRAM. Wait for real GPU
    # headroom before starting the restore, or its load will OOM-fail.
    wait_gpu_free 40960 180 || { log "  restore: GPU <40 GiB free after stop — VRAM not released"; return 1; }

    # 2. start the ORIGINAL service (service name preferred, CLI fallback)
    local service cli
    service="${PRODUCTION%%|*}"; cli="${PRODUCTION##*|}"
    log "  restore: starting ${service} (cli: ${cli})"
    if ! systemctl --user is-active "$service" >/dev/null 2>&1; then
        if ! systemctl --user start "$service" >>"$LOG" 2>&1; then
            log "  restore: systemd start failed, falling back to ${cli} start"
            "$cli" start >>"$LOG" 2>&1 || return 1
        fi
    fi

    # 3. wait for readiness, verify model identity + real routing
    wait_models 300 || { log "  restore: :9070 not ready after 300s"; return 1; }
    local restored; restored=$(model_id)
    if [[ "$restored" != "$PROD_MODEL" ]]; then
        log "  restore: serves '${restored}', expected '${PROD_MODEL}'"
        return 1
    fi
    # 3b. real routing through :15721. The watchdog may concurrently cycle
    # the proxy (the *_ft CLI re-sets desired=running, which the watchdog
    # reads as "production was down" and recovers), so a single probe can
    # land in the proxy's restart window. Retry across ~90s before failing.
    local i
    for i in 1 2 3 4 5; do
        if verify_proxy_routing; then
            log "  restore: verified — ${restored} routing OK via :15721"
            RESTORE_OK=true
            return 0
        fi
        log "  restore: routing probe $i/5 failed, retrying in 15s (proxy may be restarting)"
        sleep 15
    done
    log "  restore: WARNING proxy routing still failing after retries (verify manually)"
    return 1
}

on_exit() {
    local code=$?
    if [[ "$TOUCHED" != true ]]; then
        log "── exited before touching production (exit=$code) ──"
        return
    fi
    # Disturbed production but main never got to restore (timeout / test
    # abort / start failure): restore now. Always leave desired=running so
    # the watchdog owns recovery if we could not restore it ourselves.
    if [[ "$RESTORE_DONE" != true ]]; then
        log "── trap: restoring production (original exit=$code) ──"
        restore_production || true
        set_desired running
        if [[ "$RESTORE_OK" != true ]]; then
            log "RESTORE FAILED — check :9070 NOW (journalctl --user -u ${PRODUCTION_SERVICE:-?})"
            exit 2
        fi
        # No explicit exit: the original code (0/1) is preserved.
    fi
    if [[ "$RESTORE_OK" == true ]]; then
        [[ $code -eq 0 ]] || log "NOTE: test phase reported failure; restore itself is verified."
    fi
}
trap on_exit EXIT
trap 'exit 130' INT TERM

# ════════════════════════════════════════════════════════════
# main
# ════════════════════════════════════════════════════════════
log "=== Phase 0: detect production ==="
detect_production || fail "no recognizable production model on :9070 — refusing to touch anything" 3
PRODUCTION_SERVICE="${PRODUCTION%%|*}"
PRODUCTION_CLI="${PRODUCTION##*|}"
log "  production: ${PROD_MODEL} via ${PRODUCTION_SERVICE} (cli ${PRODUCTION_CLI})"
log "  output dir: ${OUT_DIR}"
[[ "$PROD_MODEL" == "unknown" ]] && fail "could not read model id on :9070" 3

# Safety: never run against an unknown 'current model is freetoken' state
if ss -tlnp | grep ":9070 " | grep -q . && pgrep -f "ft serve --model-path" >/dev/null; then
    fail ":9070 is ALREADY freetoken — nothing to swap (stop it / restore vLLM first)" 3
fi

log "=== Phase 1: stop production (shield watchdog) ==="
set_desired offloaded
TOUCHED=true
systemctl --user stop "$PRODUCTION_SERVICE" >>"$LOG" 2>&1 || true
# vllm can hang on SIGTERM: systemd stop times out while the engine process
# lingers (port frees, but the zombie still holds ~87 GiB VRAM, and the
# restore later cannot load a fresh engine). Force-kill the lingering engine
# process — same force-kill approach as model-deploy/e2e-test.py. (Seen in
# the wild: 2026-09-18 run, vllm PID 235378 survived systemctl stop and
# blocked the restore until the watchdog cycled the service.)
if pgrep -f "$PRODUCTION_PGREP" >/dev/null 2>&1; then
    log "  $PRODUCTION_SERVICE still alive after SIGTERM — force killing"
    pkill -9 -f "$PRODUCTION_PGREP" 2>/dev/null || true
fi
wait_port_free 9070 120 || fail "port 9070 not freed after stopping ${PRODUCTION_SERVICE}" 2
wait_gpu_free 40960 180 || fail "GPU still <40 GiB free 180s after stop — zombie engine process?" 2
log "  production stopped, port + GPU free"

log "=== Phase 2: start freetoken-ft ==="
freetoken_ft start >>"$LOG" 2>&1 || fail "freetoken_ft start failed (see ${LOG})" 1
wait_models 120 || fail ":9070 not answering after freetoken_ft start" 1
log "  freetoken up: $(model_id)"

TESTS_OK=true
log "=== Phase 3: tests ==="
# 3a. direct routing probe (real completion through :9070)
if timeout 90 python3 - <<'EOF' >>"$LOG" 2>&1
import json, urllib.request, sys
body = json.dumps({"model": "Qwen3.6-27B-FP8",
                   "messages": [{"role": "user", "content": "Reply with exactly the word OK"}],
                   "max_tokens": 300, "temperature": 0, "stream": False}).encode()
req = urllib.request.Request("http://localhost:9070/v1/chat/completions", data=body,
                             headers={"Content-Type": "application/json"})
r = json.load(urllib.request.urlopen(req, timeout=80))
c = r["choices"][0]["message"].get("content") or ""
print("direct probe content:", repr(c), "usage:", r.get("usage"))
sys.exit(0 if "OK" in c else 1)
EOF
then log "  direct routing probe            OK"; else log "  direct routing probe            FAIL"; TESTS_OK=false; fi

# 3b. E2E suite (no-deploy: model already up, hardware check self-skip)
if timeout 300 python3 "$REPO_ROOT/model-deploy/e2e-test.py" --profile freetoken-prod --no-deploy \
        >"$OUT_DIR/e2e.txt" 2>&1; then
    log "  e2e suite (9 cases)               OK"
else
    log "  e2e suite (9 cases)               FAIL (see ${OUT_DIR}/e2e.txt)"; TESTS_OK=false
fi

# 3c. A/B bench, same params as the vLLM baseline (c1 warmup + c1 + c4, 512 tok)
cd "$REPO_ROOT/freetoken-prod"
timeout 240 python3 bench.py --concurrency 1 --max-tokens 512 >/dev/null 2>&1 || true   # warmup
if timeout 240 python3 bench.py --concurrency 1 --max-tokens 512 >"$OUT_DIR/bench-c1.json" 2>&1 \
   && timeout 240 python3 bench.py --concurrency 4 --max-tokens 512 >"$OUT_DIR/bench-c4.json" 2>&1; then
    cp "$OUT_DIR/bench-c1.json" bench-freetoken-c1.json
    cp "$OUT_DIR/bench-c4.json" bench-freetoken-c4.json
    log "  bench c1/c4                       OK"
else
    log "  bench c1/c4                       FAIL"; TESTS_OK=false
fi

# ════════════════════════════════════════════════════════════
log "=== Phase 4: restore production ==="
restore_production || true
RESTORE_DONE=true
set_desired running

log "=== summary ==="
cat > "$OUT_DIR/summary.json" <<EOF
{
  "production": "$PRODUCTION_SERVICE",
  "prod_model": "$PROD_MODEL",
  "tests_ok": $TESTS_OK,
  "restore_ok": $RESTORE_OK
}
EOF
cat "$OUT_DIR/summary.json" | tee -a "$LOG"

if [[ "$RESTORE_OK" != true ]]; then
    exit 2
fi
if [[ "$TESTS_OK" == true ]]; then
    exit 0
fi
exit 1
