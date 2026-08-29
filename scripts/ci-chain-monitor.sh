#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────────────
# ci-chain-monitor.sh — standalone monitor for the self-hosted CI chain test
#
# WHY THIS EXISTS
#   The E2E model-deploy CI test (e2e-test.yml) OFFLOADS the production
#   vLLM on port 9070. That vLLM is also the LLM backend that powers this
#   Agent, so the Agent goes silent while the test runs. This script is a
#   plain bash process that keeps running with or without the Agent, logs a
#   full timeline to a file, and (optionally) restores production as a
#   backup safety net.
#
# IT IS STRICTLY OBSERVATIONAL BY DEFAULT. It never touches vLLM unless
# you explicitly arm --restore. The existing deploy-watchdog is a separate
# mechanism; do not run two auto-restorers at once.
#
# LAUNCH (fully detached — survives the Agent dying):
#   setsid env MONITOR_WORKFLOW=e2e-test.yml MONITOR_RUN_ID=<id> \
#     bash scripts/ci-chain-monitor.sh </dev/null >/dev/null 2>&1 &
#
# CONFIG VIA ENV (all optional):
#   MONITOR_WORKFLOW      workflow file name (default: e2e-test.yml)
#   MONITOR_RUN_ID        GitHub run id to track (default: newest run)
#   MONITOR_INTERVAL      local probe interval seconds (default: 5)
#   MONITOR_CI_INTERVAL   CI poll interval seconds (default: 30)
#   MONITOR_MAX_RUNTIME   hard stop, seconds (default: 5400 = 90m)
#   MONITOR_AUTORESTORE   1 = auto-run RESTORE_CMD if prod still down at end
#   MONITOR_RESTORE_CMD   restore command (default: restart vllm-qwen38-fp8)
#   MONITOR_OUT           log path (default: /tmp/ci-chain-monitor-<ts>.log)
# ──────────────────────────────────────────────────────────────────────
set -uo pipefail

# ── Config ────────────────────────────────────────────────────────────
WORKFLOW="${MONITOR_WORKFLOW:-e2e-test.yml}"
RUN_ID="${MONITOR_RUN_ID:-}"
INTERVAL="${MONITOR_INTERVAL:-5}"
CI_INTERVAL="${MONITOR_CI_INTERVAL:-30}"
MAX_RUNTIME="${MONITOR_MAX_RUNTIME:-5400}"
AUTORESTORE="${MONITOR_AUTORESTORE:-0}"
RESTORE_CMD="${MONITOR_RESTORE_CMD:-systemctl --user restart vllm-qwen38-fp8}"
BACKEND_PORT=9070
PROXY_PORT=15721
PROD_SERVICE="vllm-qwen38-fp8"
OUT="${MONITOR_OUT:-/tmp/ci-chain-monitor-$(date +%Y%m%d-%H%M%S).log}"
RESULT_FILE="${OUT%.log}.result"
RESTORE_GRACE=120   # after CI completes, wait this long before declaring prod stuck

# ── Helpers ───────────────────────────────────────────────────────────
log() {
  local line="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
  echo "$line" | tee -a "$OUT"
}

# backend model name on 9070, or "DOWN"
backend_model() {
  local m
  m=$(timeout 5 curl -sf "http://localhost:${BACKEND_PORT}/v1/models" 2>/dev/null \
      | python3 -c 'import sys,json
try:
    d=json.load(sys.stdin); print(d["data"][0]["id"] if d.get("data") else "UNKNOWN")
except Exception:
    print("DOWN")' 2>/dev/null)
  echo "${m:-DOWN}"
}

proxy_up() {
  if timeout 5 curl -sf -H "Authorization: Bearer sk-litellm-proxy" \
       "http://localhost:${PROXY_PORT}/v1/models" >/dev/null 2>&1; then
    echo UP; else echo DOWN; fi
}

gpu_line() {
  timeout 5 nvidia-smi --query-gpu=memory.used,memory.total,utilization.gpu \
    --format=csv,noheader 2>/dev/null | head -1 | tr '\n' ' '
}

svc_state() {
  systemctl --user is-active "$PROD_SERVICE" 2>/dev/null || echo "inactive"
}

# CI run status: "status/conclusion" (best-effort; never fatal)
ci_state() {
  if [ -z "$RUN_ID" ]; then
    # find newest run of the workflow
    RUN_ID=$(timeout 20 gh run list --workflow "$WORKFLOW" --limit 1 \
      --json databaseId --jq '.[0].databaseId' 2>/dev/null || true)
    [ -z "$RUN_ID" ] && { echo "no-run-id"; return; }
  fi
  timeout 20 gh run view "$RUN_ID" --json status,conclusion \
    --jq '.status + "/" + (.conclusion // "none")' 2>/dev/null || echo "gh-error"
}

# ── Snapshot line (used for baseline / final) ─────────────────────────
snapshot() {
  log "STATE | backend=${backend_model} proxy=$(proxy_up) svc=${svc_state} gpu=[$(gpu_line)] ci=$(ci_state)"
}

# ── Resolve RUN_ID up front so the whole log references one run ───────
if [ -z "$RUN_ID" ]; then
  RUN_ID=$(timeout 20 gh run list --workflow "$WORKFLOW" --limit 1 \
    --json databaseId,headBranch --jq '.[0] | "\(.databaseId) (\(.headBranch))"' \
    2>/dev/null || echo "unresolved")
fi

# ── Baseline ──────────────────────────────────────────────────────────
log "══════════════════════════════════════════════════════════════════"
log "CI-CHAIN-MONITOR started (PID $$)"
log "  workflow   = ${WORKFLOW}"
log "  run id     = ${RUN_ID}"
log "  interval   = ${INTERVAL}s local / ${CI_INTERVAL}s ci"
log "  max runtime= ${MAX_RUNTIME}s"
log "  autorestore= ${AUTORESTORE} ${AUTORESTORE:+(cmd: $RESTORE_CMD)}"
log "  prod svc   = ${PROD_SERVICE}"
log "══════════════════════════════════════════════════════════════════"
snapshot
log "── watching (Agent may go silent while backend is DOWN) ──"

# ── State tracking ────────────────────────────────────────────────────
prev_backend=""; prev_ci=""; down_since=""; total_down=0
ci_final=""; restore_done=0
START=$(date +%s)

while true; do
  NOW=$(date +%s)
  if [ $((NOW - START)) -ge "$MAX_RUNTIME" ]; then
    log "MAX_RUNTIME (${MAX_RUNTIME}s) reached — stopping."
    break
  fi

  b=$(backend_model)
  p=$(proxy_up)
  s=$(svc_state)

  # Backend state transitions (the signal the user cares about most)
  if [ "$b" != "$prev_backend" ]; then
    if [ "$b" = "DOWN" ]; then
      down_since="$NOW"
      log "▼▼▼ BACKEND DOWN (port 9070) at $(date '+%H:%M:%S') — Agent will go silent"
    else
      if [ -n "$down_since" ]; then
        dt=$((NOW - down_since)); total_down=$((total_down + dt))
        log "▲▲▲ BACKEND RESTORED → ${b} at $(date '+%H:%M:%S') (downtime ${dt}s)"
        down_since=""
      else
        log "· backend now: ${b}"
      fi
    fi
    prev_backend="$b"
  fi

  # CI status transitions (every CI_INTERVAL)
  if [ -z "$prev_ci_tick" ] || [ $((NOW - prev_ci_tick)) -ge "$CI_INTERVAL" ]; then
    prev_ci_tick="$NOW"
    c=$(ci_state)
    if [ "$c" != "$prev_ci" ]; then
      log "CI → ${c}"
      prev_ci="$c"
      case "$c" in
        completed/*|cancelled/*) ci_final="$c" ;;
      esac
    fi
  fi

  # Exit when CI is terminal AND we've seen the backend settle (or stuck)
  if [ -n "$ci_final" ]; then
    if [ "$b" != "DOWN" ]; then
      log "CI finished (${ci_final}) and backend is UP — exiting."
      break
    fi
    # backend still down after CI finished — give it RESTORE_GRACE
    if [ -n "$down_since" ] && [ $((NOW - down_since)) -ge "$RESTORE_GRACE" ]; then
      log "CI finished (${ci_final}) but backend still DOWN after ${RESTORE_GRACE}s."
      break
    fi
  fi

  sleep "$INTERVAL"
done

# ── Optional backup restore (ONLY if armed) ──────────────────────────
final_backend=$(backend_model)
if [ "$final_backend" = "DOWN" ] && [ "$AUTORESTORE" = "1" ] && [ "$restore_done" -eq 0 ]; then
  log "⚠ backend still DOWN at end and --restore armed → running: $RESTORE_CMD"
  eval "$RESTORE_CMD" >>"$OUT" 2>&1 && log "restore command returned 0" \
                                || log "restore command FAILED (check $OUT)"
  restore_done=1
  # give it a moment to come up, then re-check
  for i in $(seq 1 12); do
    sleep 10
    final_backend=$(backend_model)
    [ "$final_backend" != "DOWN" ] && { log "backend back after auto-restore: ${final_backend}"; break; }
    log "waiting for backend... ($i/12) gpu=[$(gpu_line)]"
  done
fi

# ── Final summary ─────────────────────────────────────────────────────
log "────────────────────────── SUMMARY ──────────────────────────"
log "CI final status  = ${ci_final:-unknown}"
log "Total backend down = ${total_down}s"
log "Final backend    = ${final_backend}"
log "Final proxy      = $(proxy_up)"
log "Final prod svc   = $(svc_state)"
log "Final GPU        = [$(gpu_line)]"
log "Full log         = ${OUT}"
if [ "$final_backend" = "DOWN" ]; then
  log "🔴🔴 PRODUCTION LLM IS DOWN. Manual restore required:"
  log "     $RESTORE_CMD"
else
  log "🟢 production LLM is UP."
fi
log "══════════════════════════════════════════════════════════════════"

# One-line machine-readable result for quick post-mortem / a resumed Agent
{
  echo "workflow=${WORKFLOW} run=${RUN_ID} ci_final=${ci_final:-unknown}"
  echo "total_backend_down_s=${total_down} final_backend=${final_backend}"
  echo "final_prod_svc=$(svc_state) autorestore_taken=${restore_done}"
  echo "log=${OUT}"
} > "$RESULT_FILE" 2>/dev/null
log "result file: ${RESULT_FILE}"
