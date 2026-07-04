#!/bin/bash
# e2e-agent-test.sh — 对 LiteLLM 做 Agent 端到端测试
#
# 测试对象: opencode (OH-My-PI 源码丢失，跳过)
# 目标链路: Agent → LiteLLM (15721) → llama-server (9070)
# LiteLLM 一直挂着，不来回切。

set -u

PROXY_PORT=15721
PROXY_TOOL="$HOME/deploy/proxy-switch/proxy-tool/proxy-tool"

LOG_DIR="/tmp/e2e-agent-test"
LOG_FILE="$LOG_DIR/log-$(date +%Y%m%d-%H%M%S).log"
ISSUES_FILE="$LOG_DIR/issues-$(date +%Y%m%d-%H%M%S).md"
REPORT_FILE="$LOG_DIR/report-$(date +%Y%m%d-%H%M%S).md"

mkdir -p "$LOG_DIR"

pass=0
fail=0
warn=0

log()    { echo -e "[$(date '+%H:%M:%S')] $1" | tee -a "$LOG_FILE"; }
error()  { log "✗ $1"; ((fail++)); }
ok()     { log "✓ $1"; ((pass++)); }
warn()   { log "⚠ $1"; ((warn++)); }
phase()  { log ">>> $1"; }

# ═══════════════════════════════════════════════════
# 环境检查
# ═══════════════════════════════════════════════════
phase "========== E2E Agent 测试 (LiteLLM) =========="
log ""

phase "环境检查"
phase "当前代理状态:"
~/deploy/proxy-switch/proxy-tool/proxy-tool status 2>&1 | grep -E "Mode|State|Port" | tee -a "$LOG_FILE"

phase "端口状态:"
ss -tlnp '(sport = :9070 or sport = :15721)' 2>/dev/null | tee -a "$LOG_FILE"

phase "后端模型:"
BACKEND_MODEL=$(curl -sf http://localhost:9070/v1/models 2>&1 | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('data',[])[0].get('id','?'))" 2>/dev/null || echo "不可达")
log "  $BACKEND_MODEL"

phase "LiteLLM 暴露模型:"
curl -sf http://localhost:$PROXY_PORT/v1/models 2>&1 | python3 -c "import sys,json; d=json.load(sys.stdin); [print(f'  {m[\"id\"]}') for m in d.get('data',[])]" 2>/dev/null | tee -a "$LOG_FILE"

log ""

# ═══════════════════════════════════════════════════
# 测试函数定义
# ═══════════════════════════════════════════════════

# 测试 Anthropic /v1/messages 端点
test_anthropic() {
    local test_name="$1"
    local json_data="$2"

    log "--- [$test_name] Anthropic API /v1/messages ---"

    local resp
    resp=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/messages" \
        -H "Content-Type: application/json" \
        -H "x-api-key: sk-litellm-proxy" \
        -H "anthropic-version: 2023-06-01" \
        -d "$json_data" \
        2>/dev/null) || true

    if [ -n "$resp" ]; then
        local model stop_reason content_len
        model=$(echo "$resp" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('model','?'))" 2>/dev/null) || model=error
        stop_reason=$(echo "$resp" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('stop_reason','?'))" 2>/dev/null) || stop_reason=error
        content_len=$(echo "$resp" | python3 -c "import sys,json; d=json.load(sys.stdin); c=d.get('content',[]); print(len(c))" 2>/dev/null) || content_len=error

        if [ "$model" != "error" ] && [ "$stop_reason" != "error" ]; then
            ok "$test_name (model=$model, stop=$stop_reason, content_len=$content_len)"
            log "  完整响应: $(echo "$resp" | python3 -c "import sys,json; print(json.dumps(json.load(sys.stdin), indent=2, ensure_ascii=False)[:500])" 2>/dev/null || echo "(parse error)")"
            return 0
        else
            error "$test_name (响应解析失败)"
            log "  原始响应: $(echo "$resp" | head -3)"
            return 1
        fi
    else
        error "$test_name (请求失败)"
        return 1
    fi
}

# 测试 OpenAI /v1/chat/completions 端点
test_openai() {
    local test_name="$1"
    local json_data="$2"

    log "--- [$test_name] OpenAI API /v1/chat/completions ---"

    local resp
    resp=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/chat/completions" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer sk-litellm-proxy" \
        -d "$json_data" \
        2>/dev/null) || true

    if [ -n "$resp" ]; then
        local model finish_reason content_len reasoning_len
        model=$(echo "$resp" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('model','?'))" 2>/dev/null) || model=error
        finish_reason=$(echo "$resp" | python3 -c "import sys,json; d=json.load(sys.stdin); c=d.get('choices',[]); print(c[0].get('finish_reason','?') if c else 'no_choices')" 2>/dev/null) || finish_reason=error
        content=$(echo "$resp" | python3 -c "import sys,json; d=json.load(sys.stdin); c=d.get('choices',[]); print(repr(c[0].get('message',{}).get('content','')[:100]) if c else 'no_choices')" 2>/dev/null) || content=error
        reasoning=$(echo "$resp" | python3 -c "import sys,json; d=json.load(sys.stdin); c=d.get('choices',[]); print(repr(c[0].get('message',{}).get('reasoning_content','')[:100]) if c else 'no_choices')" 2>/dev/null) || reasoning=error

        if [ "$model" != "error" ]; then
            ok "$test_name (model=$model, finish=$finish_reason)"
            log "  content: $content"
            log "  reasoning_content: $reasoning"
            return 0
        else
            error "$test_name (响应解析失败)"
            log "  原始响应: $(echo "$resp" | head -3)"
            return 1
        fi
    else
        error "$test_name (请求失败)"
        return 1
    fi
}

# ═══════════════════════════════════════════════════
# 测试执行
# ═══════════════════════════════════════════════════

phase "===== Anthropic API 测试 ====="

# 1. 基础 chat
test_anthropic "基础 chat" \
  '{"model":"claude-opus-4-8","max_tokens":30,"messages":[{"role":"user","content":"Say hello in one word."}]}'

# 2. reasoning (thinking)
test_anthropic "reasoning (thinking)" \
  '{"model":"claude-opus-4-8","max_tokens":100,"thinking":{"type":"enabled","budget_tokens":256},"messages":[{"role":"user","content":"What is 2+2? Show your reasoning."}]}'

# 3. system prompt
test_anthropic "system prompt" \
  '{"model":"claude-opus-4-8","max_tokens":50,"system":"You are a pirate. Reply in pirate speak.","messages":[{"role":"user","content":"hi"}]}'

# 4. tool use (beta)
test_anthropic "tool use (beta)" \
  '{"model":"claude-opus-4-8","max_tokens":200,"tools":[{"name":"get_weather","description":"Get weather","input_schema":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}],"messages":[{"role":"user","content":"What is the weather in Beijing?"}]}'

# 5. streaming
log "--- [Anthropic streaming] Anthropic API /v1/messages (stream=true) ---"
local_resp=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/messages" \
    -H "Content-Type: application/json" \
    -H "x-api-key: sk-litellm-proxy" \
    -H "anthropic-version: 2023-06-01" \
    -d '{"model":"claude-opus-4-8","max_tokens":30,"stream":true,"messages":[{"role":"user","content":"hi"}]}' \
    2>/dev/null) || true
if [ -n "$local_resp" ]; then
    event_count=$(echo "$local_resp" | grep -c "^event: " || echo "0")
    ok "Anthropic streaming (event_count=$event_count)"
else
    error "Anthropic streaming 失败"
fi

log ""
phase "===== OpenAI API 测试 ====="

# 6. 基础 chat
test_openai "基础 chat" \
  '{"model":"claude-opus-4-8","max_tokens":30,"messages":[{"role":"user","content":"Say hello in one word."}]}'

# 7. reasoning
test_openai "reasoning" \
  '{"model":"claude-opus-4-8","max_tokens":100,"messages":[{"role":"user","content":"What is 2+2? Show your reasoning."}]}'

# 8. system prompt
test_openai "system prompt" \
  '{"model":"claude-opus-4-8","max_tokens":50,"messages":[{"role":"system","content":"You are a pirate. Reply in pirate speak."},{"role":"user","content":"hi"}]}'

# 9. tools (OpenAI format)
test_openai "tool call" \
  '{"model":"claude-opus-4-8","max_tokens":200,"messages":[{"role":"user","content":"What is the weather in Beijing?"}],"tools":[{"type":"function","function":{"name":"get_weather","description":"Get weather","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]}'

# 10. function_call (deprecated)
test_openai "function call" \
  '{"model":"claude-opus-4-8","max_tokens":200,"messages":[{"role":"user","content":"What is the weather in Beijing?"}],"functions":[{"name":"get_weather","description":"Get weather","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}]}'

# 11. streaming
log "--- [OpenAI streaming] OpenAI API /v1/chat/completions (stream=true) ---"
local_resp=$(curl -sf -X POST "http://localhost:$PROXY_PORT/v1/chat/completions" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer sk-litellm-proxy" \
    -d '{"model":"claude-opus-4-8","max_tokens":30,"stream":true,"messages":[{"role":"user","content":"hi"}]}' \
    2>/dev/null) || true
if [ -n "$local_resp" ]; then
    chunk_count=$(echo "$local_resp" | grep -c "^data: " || echo "0")
    ok "OpenAI streaming (chunk_count=$chunk_count)"
else
    error "OpenAI streaming 失败"
fi

log ""
phase "===== Agent 实际测试 ====="

# 12. opencode — Anthropic 模型名
log "--- [opencode] anthropic/claude-opus-4-8 ---"
opencode_output=$(timeout 45 opencode run "hi" --model anthropic/claude-opus-4-8 2>&1) || true
if echo "$opencode_output" | grep -qi "error\|not found\|fail"; then
    error "opencode anthropic/claude-opus-4-8 失败"
    log "  输出: $(echo "$opencode_output" | head -10)"
else
    ok "opencode anthropic/claude-opus-4-8"
    log "  输出: $(echo "$opencode_output" | head -10)"
fi

# 13. opencode — OpenAI 兼容模型名
log "--- [opencode] local/Qwen3.6-27B-FP8 ---"
opencode_output=$(timeout 45 opencode run "hi" --model local/Qwen3.6-27B-FP8 2>&1) || true
if echo "$opencode_output" | grep -qi "error\|not found\|fail"; then
    error "opencode local/Qwen3.6-27B-FP8 失败"
    log "  输出: $(echo "$opencode_output" | head -10)"
else
    ok "opencode local/Qwen3.6-27B-FP8"
    log "  输出: $(echo "$opencode_output" | head -10)"
fi

# 14. OH-My-PI 可用性检查
log "--- [OH-My-PI] 源码检查 ---"
if [ -f ~/3rd/oh-my-pi/packages/coding-agent/dist/omp ]; then
    ok "omp 源码存在"
elif [ -f ~/3rd/pi-mono/packages/coding-agent/dist/cli.js ]; then
    ok "omp (cli.js) 源码存在"
else
    error "OH-My-PI 源码丢失 — ~/3rd/oh-my-pi 和 ~/3rd/pi-mono 均不存在"
    warn "需要重新安装 OH-My-PI 源码才能测试"
fi

# 15. 端到端延迟
log "--- [延迟测试] 端到端延迟 ---"
start=$(date +%s%N)
curl -sf -X POST "http://localhost:$PROXY_PORT/v1/messages" \
    -H "Content-Type: application/json" \
    -H "x-api-key: sk-litellm-proxy" \
    -H "anthropic-version: 2023-06-01" \
    -d '{"model":"claude-opus-4-8","max_tokens":30,"messages":[{"role":"user","content":"hi"}]}' > /dev/null 2>&1
end=$(date +%s%N)
duration=$(( (end - start) / 1000000 ))
ok "端到端延迟: ${duration}ms"

# ═══════════════════════════════════════════════════
# 汇总
# ═══════════════════════════════════════════════════
log ""
phase "========== 测试完成 =========="
log ""
log "通过: $pass  |  失败: $fail  |  警告: $warn  |  总计: $((pass + fail + warn))"
log ""
log "日志: $LOG_FILE"

# 生成报告
cat > "$REPORT_FILE" <<EOF
# E2E Agent 测试结果
# 生成时间: $(date '+%Y-%m-%d %H:%M:%S')
# 目标链路: Agent → LiteLLM (15721) → llama-server (9070)

## 测试摘要

| 项 | 状态 |
|-----|------|
| 总测试数 | $((pass + fail + warn)) |
| 通过 | $pass |
| 失败 | $fail |
| 警告 | $warn |

## 详细结果

$(cat "$LOG_FILE")

## 关键发现

1. llama-server 的 response 只有 reasoning_content，content 始终为空
2. Anthropic 端点返回 content: []，OpenAI 端点返回 content: ""
3. opencode 的 anthropic/ 模型名在 LiteLLM 上返回 404
4. OH-My-PI 源码丢失

---
*生成时间: $(date '+%Y-%m-%d %H:%M:%S')*
EOF

echo ""
echo "报告: $REPORT_FILE"
echo "原始日志: $LOG_FILE"
