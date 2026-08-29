#!/usr/bin/env bash
# ci-gpu-lifecycle.sh — 三阶段测试生命周期包装器（AGENTS.md "Test Lifecycle" 的可执行实现）
#
#   Phase 1 (backup):  快照 9070/15721 当前状态（模型、PID、systemd 服务、proxy 状态）
#   Phase 2 (run):     model-ready-check 门禁 → 硬超时执行测试命令
#   Phase 3 (restore): 无论测试成败，恢复/校验生产模型；恢复失败 = 退出码 2（最严重）
#
# 设计约束:
#   - 9070 独占、15721 易碎：本脚本是 CI 侧唯一直接操作 9070/15721 生命周期的入口。
#   - receipt 是脱敏的（无 token、无原始日志、无用户数据），可安全上传为 artifact。
#   - 若测试前 9070 本就空闲（生产模型 down），Phase 3 把标准生产模型 vllm-fp8 拉起来
#     而不是留空 —— 9070 空闲意味着全机 AI 后端 down，恢复 vllm-fp8 才是期望态。
#
# Usage:
#   bash scripts/ci-gpu-lifecycle.sh --receipt FILE [--timeout SECONDS] -- <cmd...>
#
# Exit codes:
#   0 — 测试通过且恢复已验证
#   1 — 测试失败/超时，或测试前环境不可用；恢复已尽力执行并验证
#   2 — 恢复失败（机器可能处于破损状态，需要人工介入；CI 必须红）
#   3 — 参数错误

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")"/.. && pwd)"
RECEIPT=""
HARD_TIMEOUT=5400
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --receipt) RECEIPT="$2"; shift 2 ;;
        --timeout) HARD_TIMEOUT="$2"; shift 2 ;;
        --) shift; break ;;
        *) echo "FATAL: unknown option: $1" >&2; exit 3 ;;
    esac
done

if [[ -z "$RECEIPT" || $# -eq 0 ]]; then
    echo "FATAL: usage: $0 --receipt FILE [--timeout SECONDS] -- <cmd...>" >&2
    exit 3
fi
mkdir -p "$(dirname "$RECEIPT")"

log() { echo "[lifecycle $(date -u +%H:%M:%S)] $*"; }

BACKEND_PORT=9070
PROXY_PORT=15721

# ── 状态探测 ────────────────────────────────────────────────────────

backend_model_id() {
    curl -sf --max-time 5 "http://localhost:${BACKEND_PORT}/v1/models" 2>/dev/null \
        | python3 -c "import json,sys
try:
    d = json.load(sys.stdin)
    print(d['data'][0]['id'] if d.get('data') else '')
except Exception:
    print('')" 2>/dev/null
}

port_pid() {
    ss -tlnp 2>/dev/null | grep -E "[:.]$1 " | sed -n 's/.*pid=\([0-9]*\).*/\1/p' | head -1
}

# 9070 独占：把 9070 上进程的 MainPID 匹配到 systemd --user 服务名
active_service_for_pid() {
    local pid="$1" svc mainpid
    for svc in vllm-fp8 qwopus qwen38 qwen38-fp8 sglang-qwen38 sglang-qwen38-fp8 \
               qwen35b qwen35-9b qwen25-14b-1m nvfp4; do
        mainpid=$(systemctl --user show "$svc" --property=MainPID --value 2>/dev/null || echo 0)
        if [[ "$mainpid" == "$pid" ]]; then
            echo "$svc"
            return 0
        fi
    done
    echo ""
}

proxy_up() {
    curl -sf --max-time 5 -H "Authorization: Bearer sk-litellm-proxy" \
        "http://localhost:${PROXY_PORT}/v1/models" >/dev/null 2>&1
}

# ── 结果字段（供 receipt 使用）─────────────────────────────────────

SNAP_MODEL="" SNAP_SERVICE="" SNAP_PID="" SNAP_PROXY="down" SNAP_PROXY_PID=""
READY_GATE="not-run"
TEST_STATUS="not-run" TEST_EXIT="" TEST_DURATION=0
RESTORE_STATUS="not-run" RESTORE_MODEL=""
OVERALL="not-run"
restore_failed=false

# ── Phase 1: 快照 ──────────────────────────────────────────────────

log "Phase 1: snapshot current state"
SNAP_MODEL=$(backend_model_id)
SNAP_PID=$(port_pid "$BACKEND_PORT" || true)
SNAP_SERVICE=$(active_service_for_pid "$SNAP_PID")
proxy_up && SNAP_PROXY="up" || SNAP_PROXY="down"
SNAP_PROXY_PID=$(port_pid "$PROXY_PORT" || true)
log "  backend=${SNAP_MODEL:-none} (pid=${SNAP_PID:-none}, service=${SNAP_SERVICE:-none}) proxy=${SNAP_PROXY} (pid=${SNAP_PROXY_PID:-none})"

# ── Phase 2: 门禁 + 硬超时执行 ─────────────────────────────────────

log "Phase 2: model readiness gate"
if bash "$REPO_ROOT/scripts/model-ready-check.sh" > "$RECEIPT.ready-gate.log" 2>&1; then
    READY_GATE="pass"
else
    READY_GATE="fail"
    log "  model-ready-check failed — aborting if backend is not at least alive"
    if [[ -z "$(backend_model_id)" ]]; then
        OVERALL="environment"
        write_receipt
        exit 1
    fi
    log "  backend alive — proceeding (proxy degraded)"
fi

log "Phase 2: running test command (hard timeout ${HARD_TIMEOUT}s): $*"
TEST_START=$(date +%s)
set +e
timeout --signal=KILL --kill-after=30 "$HARD_TIMEOUT" "$@" > "$RECEIPT.steps.log" 2>&1
TEST_EXIT=$?
TEST_DURATION=$(( $(date +%s) - TEST_START ))
if [[ $TEST_EXIT -eq 0 ]]; then
    TEST_STATUS="pass"
elif [[ $TEST_EXIT -eq 124 || $TEST_EXIT -eq 137 ]]; then
    TEST_STATUS="timeout"
else
    TEST_STATUS="fail"
fi
log "  test result: ${TEST_STATUS} (exit=${TEST_EXIT}, ${TEST_DURATION}s)"
tail -20 "$RECEIPT.steps.log" 2>/dev/null | sed 's/^/  | /' || true

# ── Phase 3: 恢复 + 验证（无条件执行）──────────────────────────────

log "Phase 3: restore + verify"

# 期望恢复目标 = 测试前快照；快照为空时回落到标准生产模型 vllm-fp8（理由见文件头）
EXPECT_MODEL="$SNAP_MODEL"
EXPECT_SERVICE="$SNAP_SERVICE"
if [[ -z "$EXPECT_MODEL" ]]; then
    EXPECT_MODEL="Qwen3.6-27B-FP8"
    EXPECT_SERVICE="vllm-fp8"
fi

verify_stack() {
    local current
    current=$(backend_model_id)
    [[ "$current" == "$EXPECT_MODEL" ]] && proxy_up
}

for attempt in 1 2 3; do
    if verify_stack; then
        RESTORE_STATUS="verified"
        RESTORE_MODEL="$EXPECT_MODEL"
        log "  stack verified on attempt $attempt (model=${EXPECT_MODEL}, proxy=up)"
        break
    fi
    RESTORE_STATUS="failed"
    if [[ $attempt -eq 3 ]]; then
        log "FATAL: restore failed after 3 attempts — machine may be left broken"
        break
    fi
    log "  restore attempt $attempt: starting ${EXPECT_SERVICE} ..."
    echo "attempt $attempt at $(date -u +%H:%M:%S): systemctl --user start ${EXPECT_SERVICE}" >> "$RECEIPT.restore.log"
    systemctl --user start "$EXPECT_SERVICE" >> "$RECEIPT.restore.log" 2>&1 || true
    # vllm 启动约 60-120s，proxy 注册随启动脚本进行
    for i in $(seq 1 30); do
        sleep 5
        if verify_stack; then
            break
        fi
    done
done

if [[ "$RESTORE_STATUS" != "verified" ]]; then
    restore_failed=true
    # 最后手段：vllm_fp8 CLI（含 proxy 注册 + watchdog + crash 恢复）
    if [[ -z "$(backend_model_id)" ]] && command -v vllm_fp8 >/dev/null 2>&1; then
        log "  last resort: vllm_fp8 start"
        timeout 240 vllm_fp8 start >> "$RECEIPT.restore.log" 2>&1 || true
        if verify_stack; then
            RESTORE_STATUS="verified-last-resort"
            RESTORE_MODEL="$EXPECT_MODEL"
            restore_failed=false
            log "  recovered via vllm_fp8 CLI"
        fi
    fi
fi

# ── receipt ────────────────────────────────────────────────────────

if [[ "$OVERALL" == "not-run" ]]; then
    if [[ "$restore_failed" == true ]]; then
        OVERALL="restore-failed"
    elif [[ "$TEST_STATUS" == "pass" ]]; then
        OVERALL="pass"
    else
        OVERALL="fail"
    fi
fi

write_receipt() {
    RECEIPT="$RECEIPT" OVERALL="$OVERALL" TEST_STATUS="$TEST_STATUS" TEST_EXIT="${TEST_EXIT:-}" \
    TEST_DURATION="$TEST_DURATION" READY_GATE="$READY_GATE" \
    SNAP_MODEL="$SNAP_MODEL" SNAP_SERVICE="$SNAP_SERVICE" SNAP_PID="${SNAP_PID:-}" \
    SNAP_PROXY="$SNAP_PROXY" SNAP_PROXY_PID="${SNAP_PROXY_PID:-}" \
    RESTORE_STATUS="$RESTORE_STATUS" RESTORE_MODEL="$RESTORE_MODEL" \
    STARTED_AT="$STARTED_AT" python3 - <<'PYEOF'
import datetime, json, os, socket
r = {
    "schema": "deploy-ci-receipt/v1",
    "hostname": socket.gethostname(),
    "started_at": os.environ["STARTED_AT"],
    "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "overall": os.environ["OVERALL"],
    "phases": {
        "backup": {
            "model": os.environ["SNAP_MODEL"] or None,
            "service": os.environ["SNAP_SERVICE"] or None,
            "backend_pid": int(os.environ["SNAP_PID"]) if os.environ.get("SNAP_PID") else None,
            "proxy": os.environ["SNAP_PROXY"],
            "proxy_pid": int(os.environ["SNAP_PROXY_PID"]) if os.environ.get("SNAP_PROXY_PID") else None,
        },
        "readiness_gate": os.environ["READY_GATE"],
        "test": {
            "status": os.environ["TEST_STATUS"],
            "exit": int(os.environ["TEST_EXIT"]) if os.environ.get("TEST_EXIT") else None,
            "duration_s": int(os.environ["TEST_DURATION"]),
        },
        "restore": {
            "status": os.environ["RESTORE_STATUS"],
            "model": os.environ["RESTORE_MODEL"] or None,
            "verified": os.environ["RESTORE_STATUS"].startswith("verified"),
        },
    },
    # 脱敏约束：不得加入 token、原始日志、用户数据
}
with open(os.environ["RECEIPT"], "w") as f:
    json.dump(r, f, indent=2)
print("receipt written:", os.environ["RECEIPT"])
PYEOF
}

write_receipt

# ── 收尾 ───────────────────────────────────────────────────────────

if [[ "$OVERALL" == "environment" || "$OVERALL" == "pass" || "$OVERALL" == "fail" || "$OVERALL" == "restore-failed" ]]; then
    :
fi
if [[ "$restore_failed" == true ]]; then
    log "EXIT 2: restore failed"
    exit 2
fi
if [[ "$OVERALL" == "environment" ]]; then
    log "EXIT 1: environment not available"
    exit 1
fi
if [[ "$TEST_STATUS" == "pass" ]]; then
    log "EXIT 0: all green"
    exit 0
fi
log "EXIT 1: test ${TEST_STATUS}"
exit 1
