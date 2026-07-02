#!/bin/bash
# e2e-claude-test.sh — 切换到 LiteLLM，用 Claude Code 发一条消息验证完整链路，失败自动回滚
#
# 用法: bash ~/deploy/proxy-switch/e2e-claude-test.sh
#
# 流程:
#   1. 备份当前状态
#   2. 切换到 LiteLLM
#   3. 用 claude --print 发 "hi" (timeout 120s)
#   4. 收集 LiteLLM 日志
#   5. 无论成功/失败，回滚到 cc-switch

set -u

PROXY_PORT=15721
PROXY_TOOL="$HOME/deploy/proxy-switch/proxy-tool/proxy-tool"
BACKUP="$HOME/.config/systemd/user/cc-switch-proxy.service.bak"
LOG="/tmp/e2e-claude-test-$(date +%Y%m%d-%H%M%S).log"
LITELLM_LOG="/tmp/litellm-stdout-$(date +%Y%m%d-%H%M%S).log"
CLAUDE_RESPONSE="/tmp/claude-response-$(date +%Y%m%d-%H%M%S).log"

NEED_ROLLBACK=0

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log()    { echo -e "[$(date '+%H:%M:%S')] $1" | tee -a "$LOG"; }
error()  { log "${RED}✗ $1${NC}"; }
ok()     { log "${GREEN}✓ $1${NC}"; }
warn()   { log "${YELLOW}⚠ $1${NC}"; }
phase()  { log "${BLUE}>>> $1${NC}"; }

rollback() {
    if [ "$NEED_ROLLBACK" -eq 0 ]; then return; fi
    phase "回滚到 cc-switch..."
    pkill -f "litellm" 2>/dev/null || true
    sleep 1
    if [ -f "$BACKUP" ]; then
        cp "$BACKUP" "$HOME/.config/systemd/user/cc-switch-proxy.service"
    fi
    systemctl --user daemon-reload 2>/dev/null || true
    systemctl --user restart cc-switch-proxy 2>/dev/null || true
    sleep 3
    local resp
    resp=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/messages" \
        -H "Content-Type: application/json" \
        -d '{"model":"claude-opus-4-8","max_tokens":5,"messages":[{"role":"user","content":"ping"}]}' \
        2>/dev/null) || true
    if echo "$resp" | grep -q "content"; then
        ok "回滚成功: cc-switch 已恢复"
    else
        error "回滚失败! 请手动: systemctl --user restart cc-switch-proxy"
    fi
    NEED_ROLLBACK=0
}

cleanup() {
    rollback
    log "日志: $LOG"
}
trap cleanup EXIT INT TERM

phase "========== E2E Claude Code → LiteLLM 测试 =========="
log ""

# ── Phase 1: 验证 cc-switch 正常 ──
phase "[1/5] 验证当前 cc-switch 链路..."
RESPONSE=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/messages" \
    -H "Content-Type: application/json" \
    -d '{"model":"claude-opus-4-8","max_tokens":5,"messages":[{"role":"user","content":"ping"}]}' \
    2>/dev/null) || true
if echo "$RESPONSE" | grep -q "content"; then
    ok "cc-switch 链路正常"
else
    error "cc-switch 链路异常 — 先修好再测"
    exit 1
fi

# ── Phase 2: 备份 ──
phase "[2/5] 备份 systemd service..."
cp "$HOME/.config/systemd/user/cc-switch-proxy.service" "$BACKUP"
ok "已备份"
NEED_ROLLBACK=1

# ── Phase 3: 切换 LiteLLM ──
phase "[3/5] 切换到 LiteLLM..."
"$PROXY_TOOL" switch litellm 2>&1 | tee -a "$LOG"
sleep 3

if curl -sf "http://localhost:$PROXY_PORT/v1/models" | grep -q "claude"; then
    ok "LiteLLM /v1/models 正常"
else
    error "LiteLLM 未正常启动"
    exit 1
fi

# ── Phase 4: Claude Code 端到端测试 ──
phase "[4/5] 发送 Claude Code 消息 (timeout 120s)..."
phase "命令: claude --print 'hi' (timeout 120s)"

set +e
timeout 120 claude --print "hi" > "$CLAUDE_RESPONSE" 2>&1
CLAUDE_RC=$?
set -e

echo "--- claude response ---" >> "$LOG"
cat "$CLAUDE_RESPONSE" >> "$LOG" 2>/dev/null
echo "" >> "$LOG"

if [ $CLAUDE_RC -eq 0 ] && [ -s "$CLAUDE_RESPONSE" ]; then
    ok "Claude Code 响应成功 (exit=$CLAUDE_RC)"
    log "响应内容:"
    head -20 "$CLAUDE_RESPONSE" | sed 's/^/  /' | tee -a "$LOG"
else
    error "Claude Code 失败 (exit=$CLAUDE_RC)"
    log "输出:"
    head -20 "$CLAUDE_RESPONSE" | sed 's/^/  /' | tee -a "$LOG"
fi

# ── Phase 5: 收集 LiteLLM 日志 ──
phase "[5/5] 收集 LiteLLM 日志..."
LITELLM_JOURNAL=$(journalctl --user -u cc-switch-proxy --since "$(date -d '3 minutes ago' '+%H:%M')" --no-pager 2>&1 | tail -50)

echo "--- LiteLLM journal ---" >> "$LOG"
echo "$LITELLM_JOURNAL" >> "$LOG"

# Check for errors
if echo "$LITELLM_JOURNAL" | grep -qi "error\|exception\|traceback\|500\|400\|404"; then
    WARNINGS=$(echo "$LITELLM_JOURNAL" | grep -i "error\|exception\|traceback\|500\|400\|404" | head -10)
    warn "LiteLLM 日志中发现错误:"
    echo "$WARNINGS" | sed 's/^/  /' | tee -a "$LOG"
else
    ok "LiteLLM 日志无错误"
fi

# ── 回滚 ──
log ""
phase "回滚到 cc-switch..."
rollback

# ── 最终验证 ──
FINAL=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/messages" \
    -H "Content-Type: application/json" \
    -d '{"model":"claude-opus-4-8","max_tokens":5,"messages":[{"role":"user","content":"alive"}]}' \
    2>/dev/null) || true

log ""
if echo "$FINAL" | grep -q "content"; then
    ok "最终验证: cc-switch 完全恢复 ✓"
else
    error "最终验证失败! 请手动: systemctl --user restart cc-switch-proxy"
fi

log ""
phase "========== 测试完成 =========="
log "日志: $LOG"
log "Claude 响应: $CLAUDE_RESPONSE"

exit 0
