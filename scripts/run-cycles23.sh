#!/usr/bin/env bash
# run-cycles23.sh — Unattended A/B/C engine comparison, Phase B (FreeToken + SGLang)
#
# Stops production vLLM (vllm-qwen38-fp8), runs:
#   Cycle 2: FreeToken  (profile freetoken-prod, CLI freetoken_ft)
#   Cycle 3: SGLang     (profile sglang-qwen38-fp8-prod, CLI sglang_qwen38_fp8)
# Per cycle: e2e (--no-deploy) → proxy routing probe → bench c1/c4 → GPU before/after → stop.
# Restores production vLLM + proxy at the end (also via EXIT trap if interrupted).
# Deadman: cycles23-watchdog.sh (heartbeat + done marker).
#
# Artifacts land in freetoken-prod/ as cycles23-*.
set -u

DEPLOY=/home/xuefeiz2/deploy
ART=$DEPLOY/freetoken-prod
E2E=$DEPLOY/model-deploy/e2e-test.py
LOG=$ART/cycles23-main.log
HB=$ART/.cycles23-hb
DONE=$ART/cycles23.done
FAIL=$ART/cycles23.failed
RESTORE_LOCK=$ART/.cycles23-restored
ALIAS=Qwen3.6-27B-FP8
MODEL_PATH=/home/xuefeiz2/models/Qwen3.8-27B-FP8
STATE_FILE=/tmp/.deploy-desired-state
export XDG_RUNTIME_DIR=/run/user/$(id -u)

log() { echo "[$(date '+%H:%M:%S')] $*" | tee -a "$LOG"; }

MAIN_PID=$$
( while kill -0 "$MAIN_PID" 2>/dev/null; do touch "$HB" 2>/dev/null || true; sleep 30; done ) &
HB_PID=$!

gpu_snap() { nvidia-smi --query-gpu=name,memory.total,memory.used,memory.free,utilization.gpu,power.draw,temperature.gpu --format=csv -i 0 2>&1 | tee -a "$LOG"; }

wait_port_free() { # port timeout_loops
  local port=$1 tmo=$2 i=0
  while ss -tln 2>/dev/null | awk '{print $4}' | grep -q ":${port}$"; do
    i=$((i+1)); [ "$i" -ge "$tmo" ] && return 1; sleep 2
  done
  return 0
}

wait_gpu_drain() { # threshold_mib timeout_s
  local thr=$1 tmo=$2 i=0 used
  while :; do
    used=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i 0 2>/dev/null | tr -d ' ')
    if [ -n "$used" ] && [ "$used" -lt "$thr" ]; then return 0; fi
    i=$((i+2)); [ "$i" -ge "$tmo" ] && return 1; sleep 2
  done
}

proxy_chat_probe() { # real end-to-end chat through the LiteLLM proxy (15721)
  curl -sf --max-time 90 http://localhost:15721/v1/chat/completions \
    -H "Authorization: Bearer sk-litellm-proxy" \
    -H "Content-Type: application/json" \
    -d "{\"model\":\"$ALIAS\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with exactly: PONG\"}],\"max_tokens\":16,\"temperature\":0}" 2>&1
}

wait_proxy() { # timeout_s
  local tmo=$1 i=0
  while [ "$i" -lt "$tmo" ]; do
    # master key required — unauthenticated /v1/models returns 401 (false "down")
    if curl -sf --max-time 5 -H "Authorization: Bearer sk-litellm-proxy" \
        http://localhost:15721/v1/models >/dev/null 2>&1; then return 0; fi
    sleep 3; i=$((i+3))
  done
  return 1
}

wait_model_ready() { # name pgrep_pattern — wait until :9070 serves a REAL chat (model loaded), not just port bind
  # Fixes 2026-09-19 race: FT binds :9070 in ~4s but loads the 27B weights for ~3min,
  # answering 503 "model is still loading" until warm. e2e must never start before this.
  local name=$1 pat=$2 i=0 mid probe_out=""
  log "CYCLE $name: warmup — waiting for real chat on :9070 (cap 900s)"
  while [ "$i" -lt 900 ]; do
    if ! pgrep -f "$pat" >/dev/null; then
      log "CYCLE $name: engine process died during warmup — aborting wait"
      return 1
    fi
    mid=$(curl -sf --max-time 5 http://localhost:9070/v1/models 2>/dev/null \
      | python3 -c 'import sys,json
try:
    print(json.load(sys.stdin)["data"][0]["id"])
except Exception:
    pass' 2>/dev/null || true)
    if [ -n "$mid" ]; then
      probe_out=$(curl -s --max-time 60 http://localhost:9070/v1/chat/completions \
        -H "Content-Type: application/json" \
        -d "{\"model\":\"$mid\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with exactly: PONG\"}],\"max_tokens\":16,\"temperature\":0}" 2>&1)
      if echo "$probe_out" | grep -q '"choices"'; then
        log "CYCLE $name: model ready (id=$mid) after ${i}s"
        return 0
      fi
    fi
    sleep 5; i=$((i+5))
  done
  log "CYCLE $name: model NOT ready after 900s (last probe: ${probe_out:0:200})"
  return 1
}

RESTORED=0
do_restore() {
  [ "$RESTORED" = 1 ] && return 0
  [ -f "$RESTORE_LOCK" ] && return 0
  touch "$RESTORE_LOCK"
  RESTORED=1
  log "RESTORE: begin"
  pkill -f "ft serve --model-path $MODEL_PATH" 2>/dev/null || true
  pkill -f "sglang serve --model-path $MODEL_PATH" 2>/dev/null || true
  sleep 3
  wait_port_free 9070 90 || log "RESTORE: WARN port 9070 not free after kill"
  wait_gpu_drain 8192 180 || log "RESTORE: WARN GPU not fully drained"
  if ! pgrep -f "vllm serve.*models/Qwen3.8-27B-FP8" >/dev/null; then
    log "RESTORE: starting production vLLM (qwen38_fp8 start)"
    timeout 420 "$DEPLOY/qwen38-fp8-prod/qwen38_fp8" start >>"$LOG" 2>&1 \
      || log "RESTORE: WARN vllm CLI start returned non-zero"
  fi
  local i=0
  while [ "$i" -lt 300 ]; do
    curl -sf --max-time 5 http://localhost:9070/v1/models >/dev/null 2>&1 && break
    sleep 3; i=$((i+3))
  done
  if curl -sf --max-time 10 http://localhost:9070/v1/models >>"$LOG" 2>&1; then
    echo running > "$STATE_FILE"
  else
    log "RESTORE: WARN vLLM /v1/models not answering"
  fi
  # clean proxy: fuser guards against a stray litellm from a pre-patch e2e run
  # or a crashed manual start; the systemd unit is the only intended owner of 15721
  fuser -k 15721/tcp 2>/dev/null || true
  sleep 2
  systemctl --user start cc-switch-proxy >>"$LOG" 2>&1 || log "RESTORE: WARN cc-switch-proxy start failed"
  wait_proxy 60 || log "RESTORE: WARN proxy not ready in 60s"
  local body
  body=$(proxy_chat_probe) || true
  echo "$body" >>"$LOG"
  if echo "$body" | grep -qi "error\|refused\|not found"; then
    log "RESTORE: FAIL end-to-end chat through 15721"
    return 1
  fi
  log "RESTORE: end-to-end chat OK — production restored"
  return 0
}

on_exit() {
  kill "$HB_PID" 2>/dev/null || true
  if [ ! -f "$DONE" ]; then
    log "EXIT: no done marker — running restore"
    if ! do_restore; then
      log "EXIT: restore FAILED — leaving cycles23.failed for deadman rescue"
      touch "$FAIL"
    fi
  fi
}
trap on_exit EXIT INT TERM

fail() { log "FATAL: $*"; touch "$FAIL"; exit 1; }

log "=== run-cycles23 start (main) ==="
log "pre: desired_state=$(cat "$STATE_FILE" 2>/dev/null || echo none)"
pgrep -af "vllm serve.*models/Qwen3.8-27B-FP8" | head -3 | tee -a "$LOG"

# ── Pre-flight: the thing we stop MUST be production vLLM ──
pgrep -f "vllm serve.*models/Qwen3.8-27B-FP8" >/dev/null \
  || fail "pre-flight: production vLLM (vllm serve Qwen3.8-27B-FP8) not found — aborting"

log "sleep 45 (grace for any in-flight requests)"
sleep 45
log "pre: stopping production vLLM — production interruption begins"
echo offloaded > "$STATE_FILE"
systemctl --user stop vllm-qwen38-fp8 >>"$LOG" 2>&1 || true
pkill -f "vllm serve.*models/Qwen3.8-27B-FP8" 2>/dev/null || true
wait_port_free 9070 90 || fail "vLLM did not release port 9070 within 90s"
wait_gpu_drain 8192 180 || log "WARN: GPU not fully drained before cycles"
log "pre: port 9070 free; GPU snapshot:"
gpu_snap

run_cycle() { # name e2e_profile pgrep_pattern start_cli
  local name=$1 e2e_prof=$2 pat=$3 start_cli=$4
  log "=== CYCLE $name: begin ==="
  echo offloaded > "$STATE_FILE"
  "$start_cli" start >>"$LOG" 2>&1 \
    || { log "CYCLE $name: START FAILED — skipping cycle"; return 1; }
  # CLI set 'running' — re-assert so deploy-watchdog does not fight mid-cycle
  echo offloaded > "$STATE_FILE"
  pgrep -f "$pat" >/dev/null \
    || { log "CYCLE $name: engine not alive after start — skipping cycle"; return 1; }
  if ! wait_model_ready "$name" "$pat"; then
    log "CYCLE $name: skipping cycle — model never became ready"
    pkill -f "$pat" 2>/dev/null || true
    sleep 5
    pkill -9 -f "$pat" 2>/dev/null || true
    wait_port_free 9070 90 || log "CYCLE $name: WARN port 9070 not free after stop"
    wait_gpu_drain 8192 180 || log "CYCLE $name: WARN GPU not drained after stop"
    echo offloaded > "$STATE_FILE"
    return 1
  fi
  # e2e --no-deploy never starts the proxy: it hard-fails if the production
  # systemd proxy (15721) is down, so ensure it is up before running (nudge if down).
  if ! wait_proxy 15; then
    log "CYCLE $name: proxy down before e2e — starting cc-switch-proxy"
    systemctl --user start cc-switch-proxy >>"$LOG" 2>&1 || true
    wait_proxy 60 || log "CYCLE $name: WARN proxy still down after restart — e2e proxy subtests will fail"
  fi
  log "CYCLE $name: e2e (profile $e2e_prof, --no-deploy)"
  ( cd "$ART" && timeout 240 python3 "$E2E" --profile "$e2e_prof" \
      --no-deploy --skip-hardware --skip-offload --json "cycles23-e2e-$name.json" \
      > "cycles23-e2e-$name.out" 2>&1 )
  local rc=$?
  log "CYCLE $name: e2e rc=$rc (output: cycles23-e2e-$name.out)"
  # --no-deploy is readiness-only: the production proxy (systemd cc-switch-proxy)
  # stays up throughout cycles and is never restarted by e2e. This loop just
  # verifies it can route end-to-end to THIS cycle's engine on :9070 (and rides
  # out a systemd auto-restart if the proxy ever died mid-cycle).
  log "CYCLE $name: authoritative routing probe through production proxy"
  local i=0
  while [ "$i" -lt 120 ]; do
    if proxy_chat_probe > "$ART/cycles23-proxy-check-$name.txt" 2>&1; then
      log "CYCLE $name: proxy routing probe OK"
      break
    fi
    sleep 5; i=$((i+5))
  done
  if [ "$i" -ge 120 ]; then
    log "CYCLE $name: WARN proxy routing probe failed after 120s"
  fi
  # benches — only if engine still alive (data integrity guard)
  if pgrep -f "$pat" >/dev/null; then
    gpu_snap > "$ART/cycles23-gpu-before-$name.txt" 2>&1
    log "CYCLE $name: bench c1"
    timeout 300 python3 "$ART/bench.py" --base-url http://localhost:9070/v1 \
      --model "$ALIAS" --concurrency 1 --max-tokens 256 \
      > "$ART/cycles23-bench-$name-c1.json" 2> "$ART/cycles23-bench-$name-c1.err" \
      || log "CYCLE $name: WARN bench c1 failed"
    log "CYCLE $name: bench c4"
    timeout 300 python3 "$ART/bench.py" --base-url http://localhost:9070/v1 \
      --model "$ALIAS" --concurrency 4 --max-tokens 256 \
      > "$ART/cycles23-bench-$name-c4.json" 2> "$ART/cycles23-bench-$name-c4.err" \
      || log "CYCLE $name: WARN bench c4 failed"
    gpu_snap > "$ART/cycles23-gpu-after-$name.txt" 2>&1
    log "CYCLE $name: benches complete"
  else
    log "CYCLE $name: engine died before benches — skipping (integrity guard)"
  fi
  log "CYCLE $name: stopping engine"
  pkill -f "$pat" 2>/dev/null || true
  sleep 5
  pkill -9 -f "$pat" 2>/dev/null || true
  wait_port_free 9070 90 || log "CYCLE $name: WARN port 9070 not free after stop"
  wait_gpu_drain 8192 180 || log "CYCLE $name: WARN GPU not drained after stop"
  echo offloaded > "$STATE_FILE"
  log "=== CYCLE $name: end ==="
  return 0
}

run_cycle ft     freetoken-prod           "ft serve --model-path $MODEL_PATH"     "$DEPLOY/freetoken-prod/freetoken_ft"
run_cycle sglang sglang-qwen38-fp8-prod   "sglang serve --model-path $MODEL_PATH" "$DEPLOY/sglang-qwen38-fp8-prod/sglang_qwen38_fp8"

# ── RESTORE production ──
log "=== RESTORE: begin ==="
if do_restore; then
  log "=== RESTORE: OK — production back (vLLM 9070 + proxy 15721 verified) ==="
  touch "$DONE"
  exit 0
else
  log "=== RESTORE: FAILED — NOT touching done; deadman will rescue ==="
  touch "$FAIL"
  exit 1
fi
