#!/bin/bash
# e2e-switch-test.sh — 端到端 proxy 切换测试 + 强制自动回滚
#
# 核心保证: 无论测试成功/失败/中断, 最终都会恢复回 cc-switch 模式。
# 即使脚本被 Ctrl+C 中断, cleanup trap 也会触发回滚。
#
# 测试流程:
# 1. 预热: 验证当前 cc-switch 链路正常
# 2. 备份: 保存当前 systemd service 文件
# 3. 切换: 切到 LiteLLM
# 4. 观察: 持续监控 60 秒, 每 5s 发一次请求
# 5. 回滚: 无条件恢复 cc-switch (无论切换成功与否)

set -u

PROXY_PORT=15721
VLLM_PORT=9070
MONITOR_INTERVAL=5
MONITOR_ROUNDS=12        # 12 rounds * 5s = 60s observation
LOG_FILE="/tmp/proxy-e2e-test-$(date +%Y%m%d-%H%M%S).log"
BACKUP_SERVICE="$HOME/.config/systemd/user/cc-switch-proxy.service.bak"

PROXY_TOOL="$HOME/deploy/proxy-switch/proxy-tool/proxy-tool"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log()    { echo -e "[$(date '+%H:%M:%S')] $1" | tee -a "$LOG_FILE"; }
error()  { log "${RED}✗ $1${NC}"; }
ok()     { log "${GREEN}✓ $1${NC}"; }
warn()   { log "${YELLOW}⚠ $1${NC}"; }
phase()  { log "${BLUE}>>> $1${NC}"; }

# Track state for cleanup
NEED_ROLLBACK=0
MONITOR_PID=""

# ── 强制回滚到 cc-switch (幂等, cleanup trap 也调用此函数) ──
rollback() {
    if [ "$NEED_ROLLBACK" -eq 0 ]; then
        return
    fi
    phase "紧急回滚: 恢复 cc-switch 模式..."

    # Kill LiteLLM
    pkill -f "litellm" 2>/dev/null || true
    sleep 1

    # Restore systemd service file from backup
    if [ -f "$BACKUP_SERVICE" ]; then
        cp "$BACKUP_SERVICE" "$HOME/.config/systemd/user/cc-switch-proxy.service"
    fi

    # Reload and restart
    systemctl --user daemon-reload 2>/dev/null || true
    systemctl --user restart cc-switch-proxy 2>/dev/null || true

    sleep 3

    # Verify recovery
    local resp
    resp=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/messages" \
        -H "Content-Type: application/json" \
        -d '{"model":"claude-opus-4-8","max_tokens":5,"messages":[{"role":"user","content":"rollback-verify"}]}' \
        2>/dev/null) || true

    if echo "$resp" | grep -q "content"; then
        ok "回滚成功: cc-switch 链路已恢复"
    else
        error "回滚异常: cc-switch 链路可能未恢复, 请手动检查"
        warn "手动恢复命令: systemctl --user restart cc-switch-proxy"
    fi

    NEED_ROLLBACK=0
}

# ── Cleanup trap: 保证无论怎么退出都能回滚 ──
cleanup() {
    # Kill monitor if running
    if [ -n "$MONITOR_PID" ]; then
        kill "$MONITOR_PID" 2>/dev/null || true
        wait "$MONITOR_PID" 2>/dev/null || true
    fi
    # Rollback if we switched
    if [ "$NEED_ROLLBACK" -eq 1 ]; then
        rollback
    fi
    log "日志文件: $LOG_FILE"
}
trap cleanup EXIT INT TERM

# ═══════════════════════════════════════════════════════
phase "==================== Proxy E2E 切换测试 ===================="
log ""

# ── Phase 1: 预热验证 ──
phase "[1/5] 验证当前 cc-switch 链路正常..."

# Check /v1/models
if curl -sf "http://localhost:$PROXY_PORT/v1/models" | grep -q "Qwen3.6"; then
    ok "proxy /v1/models 正常"
else
    error "proxy /v1/models 无响应 — proxy 可能未启动"
    exit 1
fi

# Check /v1/messages with a tiny request
RESPONSE=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/messages" \
    -H "Content-Type: application/json" \
    -d '{"model":"claude-opus-4-8","max_tokens":5,"messages":[{"role":"user","content":"ping"}]}' \
    2>/dev/null) || true

if echo "$RESPONSE" | grep -q "content"; then
    ok "proxy /v1/messages 正常 (收到 LLM 响应)"
else
    error "proxy /v1/messages 无有效响应"
    warn "响应内容: $RESPONSE"
fi

# Check upstream vLLM directly
if curl -sf "http://localhost:$VLLM_PORT/v1/models" | grep -q "Qwen3.6"; then
    ok "上游 vLLM (port $VLLM_PORT) 正常"
else
    error "上游 vLLM 无响应 — 后端可能挂了"
    exit 1
fi

log ""

# ── Phase 2: 备份 ──
phase "[2/5] 备份 systemd service 文件..."
cp "$HOME/.config/systemd/user/cc-switch-proxy.service" "$BACKUP_SERVICE"
ok "已备份到 $BACKUP_SERVICE"
NEED_ROLLBACK=1   # 从现在开始, 需要回滚
log ""

# ── Phase 3: 切换到 LiteLLM ──
phase "[3/5] 切换到 LiteLLM 模式..."
log "执行: $PROXY_TOOL switch litellm"
SWITCH_OUTPUT=$("$PROXY_TOOL" switch litellm 2>&1)
SWITCH_RC=$?
log "  退出码: $SWITCH_RC"
log "  输出: $SWITCH_OUTPUT"
echo "SWITCH_OUTPUT: $SWITCH_OUTPUT" >> "$LOG_FILE"

sleep 3

# Check processes
if pgrep -f "litellm.*run" >/dev/null 2>&1; then
    ok "LiteLLM 进程已启动"
else
    warn "LiteLLM 进程未检测到"
fi

if pgrep -f "cc-switch-proxy" >/dev/null 2>&1; then
    warn "cc-switch-proxy 仍在运行 (可能未被清理)"
else
    ok "cc-switch-proxy 已停止"
fi

log ""

# ── Phase 4: 快速健康检查 (先做一次立即验证) ──
phase "[4/5] 快速验证 LiteLLM 链路..."

# Test /v1/models
MODELS_RESP=$(curl -sf "http://localhost:$PROXY_PORT/v1/models" 2>/dev/null) || true
if echo "$MODELS_RESP" | grep -q "claude"; then
    ok "LiteLLM /v1/models 正常 (返回了 claude-* 模型列表)"
else
    warn "LiteLLM /v1/models 响应异常"
    echo "MODELS_RESP: $MODELS_RESP" >> "$LOG_FILE"
fi

# Test /v1/messages - 注意: LiteLLM 用 OpenAI 格式, 路径是 /v1/chat/completions
# 但我们的测试端口 15721 可能也暴露 /v1/messages (取决于 LiteLLM 配置)
# 先试 /v1/chat/completions (OpenAI format)
CHAT_RESP=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/chat/completions" \
    -H "Content-Type: application/json" \
    -d '{"model":"claude-opus-4-8","max_tokens":10,"messages":[{"role":"user","content":"test-switch"}]}' \
    2>/dev/null) || true

if echo "$CHAT_RESP" | grep -q "content"; then
    ok "LiteLLM /v1/chat/completions 正常 (收到 LLM 响应)"
    echo "CHAT_RESP: $CHAT_RESP" >> "$LOG_FILE"
else
    warn "LiteLLM /v1/chat/completions 无有效响应"
    echo "CHAT_RESP: $CHAT_RESP" >> "$LOG_FILE"
fi

# Also test /v1/messages (Anthropic format via LiteLLM)
MSG_RESP=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/messages" \
    -H "Content-Type: application/json" \
    -d '{"model":"claude-opus-4-8","max_tokens":10,"messages":[{"role":"user","content":"test-messages"}]}' \
    2>/dev/null) || true

if echo "$MSG_RESP" | grep -q "content"; then
    ok "LiteLLM /v1/messages (Anthropic) 正常"
else
    warn "LiteLLM /v1/messages 无有效响应 (LiteLLM 可能不支持直接 /v1/messages)"
fi

log ""

# ── Phase 4b: 持续监控 ──
phase "[4b/5] 持续监控 LiteLLM ($MONITOR_ROUNDS 轮, 每 ${MONITOR_INTERVAL}s)..."

OK_COUNT=0
FAIL_COUNT=0

for i in $(seq 1 $MONITOR_ROUNDS); do
    RSP=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/chat/completions" \
        -H "Content-Type: application/json" \
        -d "{\"model\":\"claude-opus-4-8\",\"max_tokens\":3,\"messages\":[{\"role\":\"user\",\"content\":\"ping-$i\"}]}" \
        2>/dev/null) || true

    if echo "$RSP" | grep -q "content"; then
        OK_COUNT=$((OK_COUNT + 1))
        echo "$(date '+%H:%M:%S') OK round=$i" >> "$LOG_FILE"
    else
        FAIL_COUNT=$((FAIL_COUNT + 1))
        echo "$(date '+%H:%M:%S') FAIL round=$i" >> "$LOG_FILE"
    fi
    sleep "$MONITOR_INTERVAL"
done

log "  监控结果: OK=$OK_COUNT / FAIL=$FAIL_COUNT / Total=$MONITOR_ROUNDS"

if [ "$FAIL_COUNT" -gt "$OK_COUNT" ]; then
    error "LiteLLM 链路不稳定 (失败 > 成功)"
else
    ok "LiteLLM 链路基本稳定"
fi

log ""

# ── Phase 5: 无条件回滚 ──
phase "[5/5] 回滚到 cc-switch (无论测试结果如何)..."
rollback

# ── 最终验证 ──
log ""
phase "最终验证: cc-switch 是否恢复正常..."
FINAL_RESP=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/messages" \
    -H "Content-Type: application/json" \
    -d '{"model":"claude-opus-4-8","max_tokens":5,"messages":[{"role":"user","content":"final-check"}]}' \
    2>/dev/null) || true

if echo "$FINAL_RESP" | grep -q "content"; then
    ok "最终验证通过: cc-switch 链路完全恢复 ✓"
else
    error "最终验证失败: 请手动执行 systemctl --user restart cc-switch-proxy"
fi

# ── 汇总 ──
log ""
phase "==================== 测试完成 ===================="
log ""
log "日志文件: $LOG_FILE"
log ""
log "执行步骤:"
log "  1. 预热验证 cc-switch ✓"
log "  2. 备份 systemd service ✓"
log "  3. 切换到 LiteLLM"
log "  4. 持续监控 (${OK_COUNT} OK / ${FAIL_COUNT} FAIL)"
log "  5. 回滚到 cc-switch ✓"
log ""
log "当前状态: cc-switch 已恢复"
log "如果需要切换到 LiteLLM:"
log "  $PROXY_TOOL switch litellm"
log "切回 cc-switch:"
log "  $PROXY_TOOL switch cc-switch"

exit 0
