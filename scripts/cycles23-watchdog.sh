#!/usr/bin/env bash
# cycles23-watchdog.sh — deadman watchdog for run-cycles23.sh
#
# From T+20min, every 5min:
#   cycles23.done + production verified OK → exit 0
#   heartbeat fresh (<180s)                → keep waiting
#   otherwise (stale/missing)              → kill main, rescue-restore production,
#                                            touch cycles23.rescued, exit 1
set -u

DEPLOY=/home/xuefeiz2/deploy
ART=$DEPLOY/freetoken-prod
LOG=$ART/cycles23-watchdog.log
HB=$ART/.cycles23-hb
DONE=$ART/cycles23.done
RESTORE_LOCK=$ART/.cycles23-restored
ALIAS=Qwen3.6-27B-FP8
MODEL_PATH=/home/xuefeiz2/models/Qwen3.8-27B-FP8
export XDG_RUNTIME_DIR=/run/user/$(id -u)
START_EPOCH=$(date +%s)

log() { echo "[$(date '+%H:%M:%S')] $*" >>"$LOG"; }

wait_port_free() { local port=$1 tmo=$2 i=0; while ss -tln 2>/dev/null | awk '{print $4}' | grep -q ":${port}$"; do i=$((i+1)); [ "$i" -ge "$tmo" ] && return 1; sleep 2; done; return 0; }

wait_gpu_drain() { local thr=$1 tmo=$2 i=0 used; while :; do used=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i 0 2>/dev/null | tr -d ' '); if [ -n "$used" ] && [ "$used" -lt "$thr" ]; then return 0; fi; i=$((i+2)); [ "$i" -ge "$tmo" ] && return 1; sleep 2; done; }

proxy_chat_probe() {
  curl -sf --max-time 90 http://localhost:15721/v1/chat/completions \
    -H "Authorization: Bearer sk-litellm-proxy" \
    -H "Content-Type: application/json" \
    -d "{\"model\":\"$ALIAS\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with exactly: PONG\"}],\"max_tokens\":16,\"temperature\":0}" 2>&1
}

production_healthy() {
  curl -sf --max-time 10 http://localhost:9070/v1/models >/dev/null 2>&1 || return 1
  pgrep -f "vllm serve.*models/Qwen3.8-27B-FP8" >/dev/null || return 1
  proxy_chat_probe | grep -qiv "error" || return 1
  return 0
}

rescue_restore() {
  if [ -f "$RESTORE_LOCK" ] && production_healthy; then
    log "rescue: lock present AND production verified healthy — nothing to do"
    return 0
  fi
  if [ -f "$RESTORE_LOCK" ]; then
    log "rescue: lock present but production UNHEALTHY — overriding lock, running full restore"
  fi
  touch "$RESTORE_LOCK"
  log "rescue: begin"
  pkill -f "ft serve --model-path $MODEL_PATH" 2>/dev/null || true
  pkill -f "sglang serve --model-path $MODEL_PATH" 2>/dev/null || true
  sleep 3
  wait_port_free 9070 90 || log "rescue: WARN port 9070 busy after kill"
  wait_gpu_drain 8192 180 || log "rescue: WARN GPU not drained"
  if ! pgrep -f "vllm serve.*models/Qwen3.8-27B-FP8" >/dev/null; then
    timeout 420 "$DEPLOY/qwen38-fp8-prod/qwen38_fp8" start >>"$LOG" 2>&1 \
      || log "rescue: WARN vllm start failed"
  fi
  local i=0
  while [ "$i" -lt 300 ]; do
    curl -sf --max-time 5 http://localhost:9070/v1/models >/dev/null 2>&1 && break
    sleep 3; i=$((i+3))
  done
  if curl -sf --max-time 5 http://localhost:9070/v1/models >/dev/null 2>&1; then
    echo running > /tmp/.deploy-desired-state 2>/dev/null || true
  fi
  fuser -k 15721/tcp 2>/dev/null || true
  sleep 2
  systemctl --user start cc-switch-proxy >>"$LOG" 2>&1 || log "rescue: WARN proxy start failed"
  local i2=0
  while [ "$i2" -lt 60 ]; do
    curl -sf --max-time 5 http://localhost:15721/v1/models >/dev/null 2>&1 && break
    sleep 3; i2=$((i2+3))
  done
  local body
  body=$(proxy_chat_probe) || true
  echo "$body" >>"$LOG"
  if echo "$body" | grep -qi "error\|refused\|not found"; then
    log "rescue: FAIL end-to-end chat — USER INTERVENTION NEEDED"
    return 1
  fi
  log "rescue: production restored OK"
  return 0
}

log "watchdog: launched (T+20min grace, 5min cadence)"
sleep 1200

while true; do
  if [ -f "$DONE" ]; then
    if production_healthy; then
      log "watchdog: done marker + production verified OK — exiting"
      exit 0
    fi
    log "watchdog: done marker present but production unhealthy — rescue"
    if rescue_restore; then
      log "watchdog: rescue OK — exiting"
      exit 0
    fi
    log "watchdog: rescue FAILED — USER INTERVENTION NEEDED"
    exit 1
  fi

  hb_age=""
  if [ -f "$HB" ]; then
    hb_age=$(( $(date +%s) - $(stat -c %Y "$HB") ))
  fi

  if [ -n "$hb_age" ] && [ "$hb_age" -lt 180 ]; then
    if [ $(( $(date +%s) - START_EPOCH )) -ge 10800 ]; then
      log "watchdog: heartbeat fresh but T+3h exceeded — main presumed hung"
      pkill -f "run-cycles23.sh" 2>/dev/null || true
      rescue_restore || log "watchdog: rescue reported failure"
      touch "$ART/cycles23.rescued"
      exit 1
    fi
    log "watchdog: heartbeat fresh (${hb_age}s) — continuing"
    sleep 300
    continue
  fi

  log "watchdog: heartbeat stale/missing (age=${hb_age:-unknown}) — main presumed dead"
  pkill -f "run-cycles23.sh" 2>/dev/null || true
  rescue_restore || log "watchdog: rescue reported failure"
  touch "$ART/cycles23.rescued"
  exit 1
done
