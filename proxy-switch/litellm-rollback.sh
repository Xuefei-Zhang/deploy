#!/bin/bash
# litellm-rollback.sh — LiteLLM proxy 健康监控与自动回退
#
# 核心逻辑: 持续监控 LiteLLM proxy 健康状态, 如果连续 N 次检查失败
# 或超时, 自动回退到 cc-switch proxy。
#
# 使用方式:
#   后台运行: nohup ./litellm-rollback.sh &
#   或 systemd service (推荐)

# ── 配置 ──
PROXY_PORT=15721
CHECK_INTERVAL=5           # 检查间隔 (秒)
FAILURE_THRESHOLD=3        # 连续失败 N 次触发回退
CHECK_TIMEOUT=3            # 单次检查超时 (秒)
MAX_CONSECUTIVE_FAILURES=0

# ── 颜色 ──
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log() { echo -e "$(date '+%H:%M:%S') $1" | tee -a /tmp/litellm-rollback.log; }
error()  { log "${RED}✗ $1${NC}"; }
ok()     { log "${GREEN}✓ $1${NC}"; }
warn()   { log "${YELLOW}⚠ $1${NC}"; }

# ── 健康检查 ──
health_check() {
    # 检查代理是否响应 — 兼容 LiteLLM (healthy_count) 和 cc-switch (status: ok)
    local resp
    resp=$(curl -sf --max-time "$CHECK_TIMEOUT" "http://localhost:$PROXY_PORT/health" 2>/dev/null) || { echo "FAIL"; return; }

    # LiteLLM 返回 {"healthy_count":1,...}，cc-switch 返回 {"status":"ok",...}
    if echo "$resp" | grep -Eq '"healthy_count"|"status"[[:space:]]*:[[:space:]]*"ok"'; then
        echo "OK"
    else
        echo "FAIL"
    fi
}

# ── 回滚到 cc-switch ──
rollback_to_cc() {
    warn "触发回滚: LiteLLM proxy 连续 $MAX_CONSECUTIVE_FAILURES 次检查失败"
    log "执行回滚到 cc-switch proxy..."

    # Kill ALL LiteLLM processes
    pkill -f "litellm" 2>/dev/null || true
    sleep 2

    # Kill any process on port 15721
    fuser -k 15721/tcp 2>/dev/null || true
    sleep 1

    # Restart cc-switch proxy
    systemctl --user restart cc-switch-proxy.service 2>&1 | tee -a /tmp/litellm-rollback.log

    sleep 3

    # Verify recovery
    local resp
    resp=$(curl -sf --max-time 5 "http://localhost:$PROXY_PORT/health" 2>/dev/null) || true
    if [ -n "$resp" ] && echo "$resp" | grep -q "healthy_count"; then
        ok "回滚成功: cc-switch proxy 已恢复"
    else
        error "回滚异常: cc-switch proxy 可能未恢复"
        warn "手动恢复: systemctl --user restart cc-switch-proxy.service"
    fi
}

# ── 主循环 ──
main() {
    ok "LiteLLM 自动回退监控启动 (间隔: ${CHECK_INTERVAL}s, 阈值: ${FAILURE_THRESHOLD})"
    log "监控 PID: $$"
    log "日志: /tmp/litellm-rollback.log"

    while true; do
        # 仅在 LiteLLM 模式下执行健康检查，cc-switch 模式下不干预
        current_mode=$(systemctl --user show -p ExecStart cc-switch-proxy.service 2>/dev/null || echo "")
        if ! echo "$current_mode" | grep -q "litellm"; then
            # cc-switch 模式 — 重置失败计数，不干预
            MAX_CONSECUTIVE_FAILURES=0
            sleep "$CHECK_INTERVAL"
            continue
        fi

        local status
        status=$(health_check)

        if [ "$status" = "OK" ]; then
            if [ "$MAX_CONSECUTIVE_FAILURES" -gt 0 ]; then
                ok "LiteLLM proxy 恢复正常 (失败次数: $MAX_CONSECUTIVE_FAILURES → 0)"
            fi
            MAX_CONSECUTIVE_FAILURES=0
        else
            MAX_CONSECUTIVE_FAILURES=$((MAX_CONSECUTIVE_FAILURES + 1))
            warn "LiteLLM proxy 检查失败 ($MAX_CONSECUTIVE_FAILURES/$FAILURE_THRESHOLD)"

            if [ "$MAX_CONSECUTIVE_FAILURES" -ge "$FAILURE_THRESHOLD" ]; then
                rollback_to_cc
                MAX_CONSECUTIVE_FAILURES=0
            fi
        fi

        sleep "$CHECK_INTERVAL"
    done
}

main "$@"
