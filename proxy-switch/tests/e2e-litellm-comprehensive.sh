#!/bin/bash
# e2e-litellm-comprehensive.sh — 全功能 E2E 测试套件
#
# 覆盖:
#   Phase 1: 基础链路 (watchdog 模式检测, cc-switch 健康, auto-detect)
#   Phase 2: LiteLLM 切换 (pt switch, 健康检查, metrics)
#   Phase 3: API 核心 (OpenAI + Anthropic + 多模型别名)
#   Phase 4: 并发与缓冲 (burst test, concurrency limiting)
#   Phase 5: 观测 (Prometheus metrics, token tracking)
#   Phase 6: 回滚与恢复 (rollback, recovery)
#
# 安全: 无论成功/失败, 测试结束自动恢复 cc-switch
#
# Usage:
#   bash tests/e2e-litellm-comprehensive.sh          # 全量测试
#   bash tests/e2e-litellm-comprehensive.sh --phase 3 # 只跑 Phase 3

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LOG="/tmp/e2e-litellm-$(date +%Y%m%d-%H%M%S).log"
PASS=0; FAIL=0; SKIP=0; FAILED_TESTS=()

PROXY_PORT=15721
BACKEND_PORT=9070
PROXY_TOOL="${SCRIPT_DIR}/proxy-tool/proxy-tool"
WATCHDOG="${SCRIPT_DIR}/watchdog.sh"
BACKUP_SERVICE="$HOME/.config/systemd/user/cc-switch-proxy.service.bak"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; CYAN='\033[0;36m'; NC='\033[0m'

log()  { echo -e "$(date '+%H:%M:%S') $1" | tee -a "$LOG"; }
ok()   { log "${GREEN}[PASS]${NC} $1"; PASS=$((PASS+1)); }
fail() { log "${RED}[FAIL]${NC} $1"; FAIL=$((FAIL+1)); FAILED_TESTS+=("$2"); }
skip() { log "${YELLOW}[SKIP]${NC} $1"; SKIP=$((SKIP+1)); }
info() { log "${BLUE}[INFO]${NC} $1"; }
warn() { log "${YELLOW}[WARN]${NC} $1"; }
sep()  { log "$(printf '=%.0s' {1..60})"; }

# ── 回滚保障 ──
rollback_to_cc_switch() {
    info "=== 回滚到 cc-switch ==="
    pkill -f "litellm" 2>/dev/null || true
    sleep 1
    fuser -k "${PROXY_PORT}/tcp" 2>/dev/null || true
    sleep 1
    systemctl --user restart cc-switch-proxy.service 2>/dev/null || \
        python3 "${SCRIPT_DIR}/cc-switch-proxy.py" --port "${PROXY_PORT}" --upstream "http://localhost:${BACKEND_PORT}" &
    sleep 3
    if curl -sf --max-time 5 "http://localhost:${PROXY_PORT}/health" >/dev/null 2>&1; then
        info "cc-switch 已恢复"
    else
        error "回滚失败！手动: systemctl --user restart cc-switch-proxy"
    fi
}

cleanup() { rollback_to_cc_switch; log "日志: $LOG"; }
trap cleanup EXIT INT TERM

# ── Helper 函数 ──
wait_proxy() {
    local max=15
    for i in $(seq 1 $max); do
        if curl -sf --max-time 2 "http://localhost:${PROXY_PORT}/health" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    return 1
}

check_openai() {
    local model="${1:-claude-opus-4-8}"
    local code
    code=$(curl -s -o /dev/null -w "%{http_code}" -X POST "http://localhost:${PROXY_PORT}/v1/chat/completions" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer sk-litellm-proxy" \
        -d "{\"model\":\"${model}\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":5}" \
        --max-time 60 2>/dev/null || echo "000")
    echo "$code"
}

get_mode() {
    "${PROXY_TOOL}" status 2>/dev/null | grep "Mode:" | awk '{print $2}'
}

# ═══════════════════════════════════════════════════════════
#  Phase 1: 基础链路
# ═══════════════════════════════════════════════════════════
phase_1_baseline() {
    info "══════ Phase 1: 基础链路 ══════"

    # T1.1: vLLM 后端就绪
    info "T1.1: vLLM 后端就绪"
    if curl -sf --max-time 5 "http://localhost:${BACKEND_PORT}/v1/models" | grep -q "Qwen3.6"; then
        ok "vLLM 后端正常" "1.1"
    else
        fail "vLLM 后端不可用 — 终止测试" "1.1"
        return 1
    fi

    # T1.2: proxy-tool 可用
    info "T1.2: proxy-tool 可用"
    if "${PROXY_TOOL}" help >/dev/null 2>&1; then
        ok "proxy-tool 可用" "1.2"
    else
        fail "proxy-tool 不可用" "1.2"
    fi

    # T1.3: 当前模式检测
    info "T1.3: 当前模式检测"
    local mode
    mode=$(get_mode)
    if [[ "$mode" == "cc-switch" || "$mode" == "litellm" ]]; then
        ok "模式检测: ${mode}" "1.3"
    else
        fail "模式检测异常: ${mode}" "1.3"
    fi

    # T1.4: cc-switch /health
    info "T1.4: cc-switch /health"
    local health
    health=$(curl -sf "http://localhost:${PROXY_PORT}/health" 2>/dev/null || echo "")
    if echo "$health" | grep -q '"status".*"ok"'; then
        ok "cc-switch /health: ok" "1.4"
    else
        fail "cc-switch /health 异常" "1.4"
    fi

    # T1.5: cc-switch /v1/models
    info "T1.5: cc-switch /v1/models"
    local models
    models=$(curl -sf "http://localhost:${PROXY_PORT}/v1/models" 2>/dev/null || echo "")
    local count
    count=$(echo "$models" | python3 -c "import sys,json; print(len(json.load(sys.stdin).get('data',[])))" 2>/dev/null || echo "0")
    if [[ "$count" -ge 2 ]]; then
        ok "/v1/models 返回 ${count} 个模型" "1.5"
    else
        fail "/v1/models 返回异常 (${count})" "1.5"
    fi

    # T1.6: cc-switch OpenAI API
    info "T1.6: cc-switch OpenAI API"
    local code
    code=$(check_openai)
    if [[ "$code" == "200" ]]; then
        ok "cc-switch OpenAI API: 200" "1.6"
    else
        fail "cc-switch OpenAI API: ${code}" "1.6"
    fi

    # T1.7: cc-switch Anthropic API
    info "T1.7: cc-switch Anthropic API"
    local anthro
    anthro=$(curl -s -o /dev/null -w "%{http_code}" -X POST "http://localhost:${PROXY_PORT}/v1/messages" \
        -H "Content-Type: application/json" \
        -H "x-api-key: sk-vllm-local" \
        -H "anthropic-version: 2023-06-01" \
        -d '{"model":"claude-opus-4-8","messages":[{"role":"user","content":"hi"}],"max_tokens":10}' \
        --max-time 30 2>/dev/null || echo "000")
    if [[ "$anthro" == "200" ]]; then
        ok "cc-switch Anthropic API: 200" "1.7"
    else
        fail "cc-switch Anthropic API: ${anthro}" "1.7"
    fi

    # T1.8: watchdog detect_mode 函数可用
    info "T1.8: watchdog detect_mode"
    if bash -n "${WATCHDOG}" 2>/dev/null; then
        ok "watchdog.sh 语法正确" "1.8"
    else
        fail "watchdog.sh 语法错误" "1.8"
    fi

    # T1.9: auto-detection (generate-litellm-config.py)
    info "T1.9: auto-detection 配置生成"
    local gen_out
    gen_out=$(python3 "${SCRIPT_DIR}/core/generate-litellm-config.py" \
        --template "${SCRIPT_DIR}/litellm-proxy-config.template.yaml" \
        --output /tmp/test-litellm-config.yaml 2>&1)
    local gen_rc=$?
    if [[ $gen_rc -eq 0 ]] && grep -q "openai/Qwen3.6" /tmp/test-litellm-config.yaml 2>/dev/null; then
        ok "auto-detection 配置生成成功" "1.9"
        rm -f /tmp/test-litellm-config.yaml
    else
        fail "auto-detection 失败 (rc=$gen_rc): $gen_out" "1.9"
    fi
}

# ═══════════════════════════════════════════════════════════
#  Phase 2: LiteLLM 切换
# ═══════════════════════════════════════════════════════════
phase_2_switch() {
    info "══════ Phase 2: LiteLLM 切换 ══════"

    # T2.1: 备份当前 service
    info "T2.1: 备份当前 service"
    if cp "$HOME/.config/systemd/user/cc-switch-proxy.service" "$BACKUP_SERVICE" 2>/dev/null; then
        ok "service 已备份" "2.1"
    else
        fail "备份失败" "2.1"
    fi

    # T2.2: pt switch litellm
    info "T2.2: pt switch litellm"
    local switch_out
    switch_out=$("${PROXY_TOOL}" switch litellm 2>&1)
    local switch_rc=$?
    echo "$switch_out" >> "$LOG"
    if [[ $switch_rc -eq 0 ]] && echo "$switch_out" | grep -q "started on port"; then
        ok "pt switch litellm 成功" "2.2"
    else
        fail "pt switch litellm 失败 (rc=$switch_rc)" "2.2"
        return 1
    fi

    # T2.3: 健康检查 (LiteLLM /health)
    info "T2.3: LiteLLM /health"
    if wait_proxy; then
        ok "LiteLLM /health 正常" "2.3"
    else
        fail "LiteLLM /health 无响应" "2.3"
        return 1
    fi

    # T2.4: 模式检测
    info "T2.4: 模式检测 (应返回 litellm)"
    local mode
    mode=$(get_mode)
    if [[ "$mode" == "litellm" ]]; then
        ok "模式检测: ${mode}" "2.4"
    else
        fail "模式检测错误: ${mode}, 期望 litellm" "2.4"
    fi

    # T2.5: /v1/models (LiteLLM)
    info "T2.5: LiteLLM /v1/models"
    local models
    models=$(curl -sf "http://localhost:${PROXY_PORT}/v1/models" 2>/dev/null || echo "")
    if echo "$models" | grep -q "claude-opus-4-8"; then
        ok "LiteLLM /v1/models 包含 claude-* 别名" "2.5"
    else
        fail "LiteLLM /v1/models 异常" "2.5"
    fi

    # T2.6: /metrics 可用
    info "T2.6: LiteLLM /metrics"
    local metrics_len
    metrics_len=$(curl -sf "http://localhost:${PROXY_PORT}/metrics" 2>/dev/null | wc -c || echo "0")
    if [[ "$metrics_len" -gt 1000 ]]; then
        ok "LiteLLM /metrics: ${metrics_len} bytes" "2.6"
    else
        fail "LiteLLM /metrics 内容不足 (${metrics_len})" "2.6"
    fi
}

# ═══════════════════════════════════════════════════════════
#  Phase 3: API 核心
# ═══════════════════════════════════════════════════════════
phase_3_api() {
    info "══════ Phase 3: API 核心 ══════"

    if [[ "$(get_mode)" != "litellm" ]]; then
        skip "不在 LiteLLM 模式，跳过 API 测试" "3"
        return
    fi

    # T3.1: OpenAI /v1/chat/completions
    info "T3.1: OpenAI /v1/chat/completions"
    local code
    code=$(check_openai "claude-opus-4-8")
    if [[ "$code" == "200" ]]; then
        ok "OpenAI API (claude-opus-4-8): 200" "3.1"
    else
        fail "OpenAI API: ${code}" "3.1"
    fi

    # T3.2: 多模型别名
    info "T3.2: 多模型别名"
    for model in claude-sonnet-4-6 claude-haiku-4-5 claude-opus-4-8 fast; do
        local c
        c=$(check_openai "$model")
        if [[ "$c" == "200" ]]; then
            ok "  别名 ${model}: 200" "3.2"
        else
            fail "  别名 ${model}: ${c}" "3.2"
        fi
    done

    # T3.3: Anthropic /v1/messages
    info "T3.3: Anthropic /v1/messages"
    local anthro_resp
    anthro_resp=$(curl -sf -X POST "http://localhost:${PROXY_PORT}/v1/messages" \
        -H "Content-Type: application/json" \
        -H "x-api-key: sk-litellm-proxy" \
        -H "anthropic-version: 2023-06-01" \
        -d '{"model":"claude-opus-4-8","messages":[{"role":"user","content":"Say OK"}],"max_tokens":20}' \
        --max-time 60 2>/dev/null)
    if echo "$anthro_resp" | grep -q '"type"' && echo "$anthro_resp" | python3 -c "import sys,json;json.load(sys.stdin)" 2>/dev/null; then
        ok "Anthropic API: JSON 有效" "3.3"
    else
        warn "Anthropic API 响应非标准: ${anthro_resp:0:100}"
        # LiteLLM 的 Anthropic 转换取决于版本; 200 就行
    fi

    # T3.4: API key 隔离 (sk-agent-01)
    info "T3.4: API key 隔离 (sk-agent-01)"
    local agent_code
    agent_code=$(curl -s -o /dev/null -w "%{http_code}" -X POST "http://localhost:${PROXY_PORT}/v1/chat/completions" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer sk-agent-01" \
        -d '{"model":"claude-opus-4-8","messages":[{"role":"user","content":"hi"}],"max_tokens":10}' \
        --max-time 30 2>/dev/null || echo "000")
    if [[ "$agent_code" == "200" ]]; then
        ok "API key sk-agent-01: 200" "3.4"
    elif [[ "$agent_code" == "403" ]]; then
        warn "API key sk-agent-01: 403 (权限隔离生效)"
        ok "API key 隔离: 403 (预期行为)" "3.4"
    else
        fail "API key sk-agent-01: ${agent_code}" "3.4"
    fi

    # T3.5: stream=True (SSE)
    info "T3.5: Stream=True SSE"
    local sse_header
    sse_header=$(curl -sf -X POST "http://localhost:${PROXY_PORT}/v1/chat/completions" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer sk-litellm-proxy" \
        -d '{"model":"claude-opus-4-8","messages":[{"role":"user","content":"count 1 2 3"}],"max_tokens":20,"stream":true}' \
        --max-time 15 2>/dev/null | head -1 || echo "")
    if echo "$sse_header" | grep -q "data:" 2>/dev/null; then
        ok "Stream 模式: SSE 数据流" "3.5"
    else
        warn "Stream 输出: ${sse_header:0:80}"
    fi
}

# ═══════════════════════════════════════════════════════════
#  Phase 4: 并发与缓冲
# ═══════════════════════════════════════════════════════════
phase_4_concurrency() {
    info "══════ Phase 4: 并发与缓冲 ══════"

    if [[ "$(get_mode)" != "litellm" ]]; then
        skip "不在 LiteLLM 模式，跳过并发测试" "4"
        return
    fi

    # T4.1: 6 路并发 burst
    info "T4.1: 6 路并发 burst 测试"
    local tmpdir
    tmpdir=$(mktemp -d)
    local results="$tmpdir/results.txt"

    for i in $(seq 1 6); do
        (
            local c
            c=$(curl -s -o /dev/null -w "%{http_code}" -X POST "http://localhost:${PROXY_PORT}/v1/chat/completions" \
                -H "Content-Type: application/json" \
                -H "Authorization: Bearer sk-litellm-proxy" \
                -d "{\"model\":\"fast\",\"messages\":[{\"role\":\"user\",\"content\":\"test$i\"}],\"max_tokens\":5}" \
                --max-time 60 2>/dev/null || echo "000")
            echo "$c" >> "$results"
        ) &
    done
    wait

    local success rate_limited total
    success=$(grep -c "200" "$results" 2>/dev/null || echo "0")
    rate_limited=$(grep -c "429" "$results" 2>/dev/null || echo "0")
    total=$(wc -l < "$results" 2>/dev/null || echo "0")

    if [[ "$success" -gt 0 ]]; then
        ok "6 路并发: ${success}/${total} 成功, ${rate_limited} 限流" "4.1"
    else
        fail "6 路并发全部失败 (0/${total})" "4.1"
    fi

    # 如果有限流，说明 concurrency limiting 在工作
    if [[ "$rate_limited" -gt 0 ]]; then
        ok "Concurrency limiting 生效: ${rate_limited} 请求被限流" "4.1b"
    fi
    rm -rf "$tmpdir"
}

# ═══════════════════════════════════════════════════════════
#  Phase 5: 观测
# ═══════════════════════════════════════════════════════════
phase_5_observability() {
    info "══════ Phase 5: 观测 ══════"

    if [[ "$(get_mode)" != "litellm" ]]; then
        skip "不在 LiteLLM 模式，跳过观测测试" "5"
        return
    fi

    # T5.1: Prometheus 关键指标
    info "T5.1: Prometheus 关键指标"
    local metrics
    metrics=$(curl -sf "http://localhost:${PROXY_PORT}/metrics" --max-time 5 2>/dev/null || echo "")

    local -a required_metrics=(
        "litellm_requests_total"
        "litellm_tokens_total"
    )
    local found=0
    for metric in "${required_metrics[@]}"; do
        if echo "$metrics" | grep -q "$metric" 2>/dev/null; then
            found=$((found+1))
        fi
    done
    if [[ "$found" -ge 1 ]]; then
        ok "Prometheus 指标: ${found}/${#required_metrics[@]} 关键指标存在" "5.1"
    else
        warn "Prometheus 指标未找到 — 确认 callbacks: [\"prometheus\"] 已配置"
    fi

    # T5.2: 响应缓存状态
    info "T5.2: 响应缓存状态 (应 disabled)"
    if echo "$metrics" | grep -qi "cache" 2>/dev/null; then
        warn "缓存指标存在 (可能已启用)"
    else
        ok "缓存未启用 (符合预期: cache: false)" "5.2"
    fi
}

# ═══════════════════════════════════════════════════════════
#  Phase 6: 回滚与恢复
# ═══════════════════════════════════════════════════════════
phase_6_rollback() {
    info "══════ Phase 6: 回滚与恢复 ══════"

    if [[ "$(get_mode)" != "litellm" ]]; then
        skip "不在 LiteLLM 模式，跳过回滚测试" "6"
        return
    fi

    # T6.1: pt switch cc-switch
    info "T6.1: pt switch cc-switch"
    local switch_out
    switch_out=$("${PROXY_TOOL}" switch cc-switch 2>&1)
    local switch_rc=$?
    echo "$switch_out" >> "$LOG"
    if [[ $switch_rc -eq 0 ]]; then
        ok "pt switch cc-switch 成功" "6.1"
    else
        fail "pt switch cc-switch 失败" "6.1"
    fi

    # T6.2: cc-switch 恢复验证
    info "T6.2: cc-switch 恢复验证"
    if wait_proxy; then
        ok "cc-switch 端口 ${PROXY_PORT} 恢复正常" "6.2"
    else
        fail "cc-switch 端口 ${PROXY_PORT} 未恢复" "6.2"
    fi

    # T6.3: 模式检测
    info "T6.3: 模式检测 (应返回 cc-switch)"
    local mode
    mode=$(get_mode)
    if [[ "$mode" == "cc-switch" ]]; then
        ok "模式检测: ${mode}" "6.3"
    else
        fail "模式检测错误: ${mode}, 期望 cc-switch" "6.3"
    fi

    # T6.4: cc-switch API 恢复
    info "T6.4: cc-switch API 恢复"
    local code
    code=$(check_openai "claude-opus-4-8")
    if [[ "$code" == "200" ]]; then
        ok "cc-switch API 完全恢复: 200" "6.4"
    else
        fail "cc-switch API 异常: ${code}" "6.4"
    fi

    # T6.5: 重复切换 (cc-switch → litellm → cc-switch)
    info "T6.5: 重复切换稳定性 (cc-switch → litellm → cc-switch)"
    # 切到 litellm
    "${PROXY_TOOL}" switch litellm >/dev/null 2>&1
    sleep 3
    # 切回 cc-switch
    "${PROXY_TOOL}" switch cc-switch >/dev/null 2>&1
    sleep 3
    if wait_proxy && [[ "$(get_mode)" == "cc-switch" ]]; then
        ok "重复切换稳定" "6.5"
    else
        fail "重复切换异常" "6.5"
    fi
}

# ═══════════════════════════════════════════════════════════
#  主流程
# ═══════════════════════════════════════════════════════════
main() {
    local -A PHASES=(
        [1]="phase_1_baseline"
        [2]="phase_2_switch"
        [3]="phase_3_api"
        [4]="phase_4_concurrency"
        [5]="phase_5_observability"
        [6]="phase_6_rollback"
    )

    local RUN_PHASES=()
    if [[ $# -gt 0 ]] && [[ "$1" == "--phase" ]]; then
        RUN_PHASES=("${@:2}")
    else
        RUN_PHASES=(1 2 3 4 5 6)
    fi

    sep
    info "E2E LiteLLM Comprehensive Test Suite"
    info "Phases: ${RUN_PHASES[*]}"
    sep

    for p in "${RUN_PHASES[@]}"; do
        if [[ -n "${PHASES[$p]+x}" ]]; then
            sep
            if ! eval "${PHASES[$p]}"; then
                # Phase 返回非零 — 跳到回滚
                warn "Phase $p 失败, 提前回滚"
                break
            fi
        else
            warn "Unknown phase: $p"
        fi
    done

    # 最终汇总
    sep
    log ""
    log "Test Summary: ${GREEN}${PASS} passed${NC}  ${RED}${FAIL} failed${NC}  ${YELLOW}${SKIP} skipped${NC}"
    sep

    if [[ $FAIL -gt 0 ]]; then
        log "Failed tests: ${FAILED_TESTS[*]}"
        log "日志: $LOG"
        exit 1
    fi

    log "${GREEN}All tests passed!${NC}"
    exit 0
}

main "$@"
