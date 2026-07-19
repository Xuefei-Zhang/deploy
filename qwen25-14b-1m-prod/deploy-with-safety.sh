#!/usr/bin/env bash
# deploy-with-safety.sh — 部署 qwen25-14b-1m 的安全 wrapper
#
# 职责：部署前保护生产模型，部署后恢复生产模型。
# 不做任何模型 offload/load，只负责安全地切换端口。
#
# 用法:
#   source deploy-with-safety.sh
#   deploy_test          # 自动完成：检查→停生产→部署→恢复
#   deploy_test --quick  # 只检查端口，不调用 deploy 脚本
#
# 依赖:
#   - ~/deploy/qwen35b-prod/qwen35b       # 生产模型的 CLI 命令
#   - ~/deploy/qwen25-14b-1m-prod/qwen25-14b-1m   # 被测试模型的 CLI 命令

set -eu

# ═══════════════════════════════════════════════════════════════
# 配置
# ═══════════════════════════════════════════════════════════════

PROD_MODEL_CLI="${HOME}/deploy/qwen35b-prod/qwen35b"   # 生产模型 CLI
TEST_MODEL_CLI="${HOME}/deploy/qwen25-14b-1m-prod/qwen25-14b-1m"  # 被测试模型 CLI
TEST_PORT=9073                                         # 被测试模型端口
PROBE_PORT=9070                                        # 探针端口（检测谁在用）
RECOVERY_DELAY=300                                     # 恢复前等待（秒），硬编码 5 分钟
LOG_FILE="/tmp/deploy-safety-$(date +%Y%m%d-%H%M%S).log"

# 记录生产模型信息的变量
PROD_INFO=""  # 格式: "command=<cli_path> service=<service_name> model=<model_name>"

# ═══════════════════════════════════════════════════════════════
# 日志
# ═══════════════════════════════════════════════════════════════

ts() { date '+%Y-%m-%d %H:%M:%S'; }

log() {
    local msg="[$(ts)] $*"
    echo "$msg" | tee -a "$LOG_FILE"
}

# ═══════════════════════════════════════════════════════════════
# 阶段 1: 端口检查 & 生产信息收集
# ═══════════════════════════════════════════════════════════════

# 检查 9070 端口占用者，返回 (pid, process_name, cmdline)
probe_port_9070() {
    local result
    result=$(ss -tlnp 2>/dev/null | grep ":9070 " | head -1) || true
    if [ -z "$result" ]; then
        echo "free"
        return
    fi
    # 提取 pid: "users:(("xxx",pid=NNNNN,fd=NN))"
    local pid
    pid=$(echo "$result" | grep -oP 'pid=\K\d+') || true
    if [ -z "$pid" ]; then
        echo "unknown"
        return
    fi
    # 获取进程名
    local pname
    pname=$(ps -p "$pid" -o comm= 2>/dev/null) || pname="unknown"
    # 获取完整 cmdline（截断到 100 字符）
    local cmdline
    cmdline=$(cat /proc/"$pid"/cmdline 2>/dev/null | tr '\0' ' ' | head -c 100) || cmdline="unknown"
    echo "${pid}:${pname}:${cmdline}"
}

# 根据进程名推断生产 CLI 命令和 systemd service
identify_production_model() {
    local probe_result="$1"

    if [ "$probe_result" = "free" ]; then
        PROD_INFO=""
        return
    fi

    local pname
    pname=$(echo "$probe_result" | cut -d: -f2)

    case "$pname" in
        llama-server*)
            PROD_INFO="command=${PROD_MODEL_CLI} service=qwen35b model=Qwen3.6-35B-A3B-GGUF engine=llama-server"
            ;;
        python*)
            # vLLM 进程 — 进一步判断是哪个 model
            local cmdline
            cmdline=$(echo "$probe_result" | cut -d: -f3)
            if echo "$cmdline" | grep -q "Qwen3.6-27B-FP8"; then
                PROD_INFO="command=${HOME}/deploy/vllm-prod/vllm_fp8 service=vllm-fp8 model=Qwen3.6-27B-FP8 engine=vllm"
            elif echo "$cmdline" | grep -q "Qwen3.5-9B"; then
                PROD_INFO="command=${HOME}/deploy/qwen35-9b-prod/qwen35-9b service=qwen35-9b model=Qwen3.5-9B engine=vllm"
            elif echo "$cmdline" | grep -q "Qwopus"; then
                PROD_INFO="command=${HOME}/deploy/qwopus-prod/qwopus service=qwopus model=Qwen3.6-27B-FP8 engine=vllm"
            else
                PROD_INFO="command=unknown service=unknown model=unknown engine=vllm"
            fi
            ;;
        nvfp4*|nvfp4-server*)
            PROD_INFO="command=${HOME}/deploy/nvfp4-prod/nvfp4 service=nvfp4 model=Qwen3.6-27B-FP8 engine=vllm"
            ;;
        *)
            PROD_INFO="command=unknown service=unknown model=unknown engine=${pname}"
            ;;
    esac
}

# ═══════════════════════════════════════════════════════════════
# 阶段 2: 停生产模型
# ═══════════════════════════════════════════════════════════════

stop_production() {
    if [ -z "$PROD_INFO" ]; then
        log "[PROD] 无生产模型运行，跳过停生产"
        return 0
    fi

    local cli
    cli=$(echo "$PROD_INFO" | grep -oP 'command=\K[^ ]+')
    local svc
    svc=$(echo "$PROD_INFO" | grep -oP 'service=\K[^ ]+')
    local model
    model=$(echo "$PROD_INFO" | grep -oP 'model=\K[^ ]+')

    log "[PROD] 停止生产模型: $model (service: $svc)"

    if [ -x "$cli" ]; then
        "$cli" stop 2>&1 | while read -r line; do log "[PROD]   $line"; done
    else
        log "[PROD]   CLI 不存在，直接尝试 systemd stop"
        systemctl --user stop "$svc" 2>&1 | while read -r line; do log "[PROD]   $line"; done
    fi

    # 等待端口释放
    local waited=0
    while [ "$waited" -lt 15 ]; do
        sleep 1
        waited=$((waited + 1))
        local probe
        probe=$(probe_port_9070)
        if [ "$probe" = "free" ]; then
            log "[PROD] 端口 9070 已释放 (${waited}s)"
            return 0
        fi
    done

    log "[WARN] 端口 9070 未在 15s 内释放，继续执行（端口可能不是 9070）"
    return 0
}

# ═══════════════════════════════════════════════════════════════
# 阶段 3: 运行部署测试
# ═══════════════════════════════════════════════════════════════

run_deploy_test() {
    log "[TEST] 开始部署测试: $TEST_MODEL_CLI"

    local result=0
    "$TEST_MODEL_CLI" start 2>&1 | tee -a "$LOG_FILE" || result=$?

    if [ $result -ne 0 ]; then
        log "[TEST] 部署失败 (exit $result)"
        return $result
    fi

    log "[TEST] 部署成功"
    return 0
}

# ═══════════════════════════════════════════════════════════════
# 阶段 4: 恢复生产模型
# ═══════════════════════════════════════════════════════════════

restore_production() {
    if [ -z "$PROD_INFO" ]; then
        log "[PROD] 无生产模型需要恢复，跳过"
        return 0
    fi

    local cli
    cli=$(echo "$PROD_INFO" | grep -oP 'command=\K[^ ]+')
    local svc
    svc=$(echo "$PROD_INFO" | grep -oP 'service=\K[^ ]+')
    local model
    model=$(echo "$PROD_INFO" | grep -oP 'model=\K[^ ]+')

    log "[PROD] 等待 ${RECOVERY_DELAY}s 后恢复生产模型: $model"
    log "[PROD] 在此期间生产模型不可用。如需提前恢复，手动运行:"
    log "[PROD]   $cli start"

    # 后台恢复（不阻塞调用者）
    (
        sleep "$RECOVERY_DELAY"
        log "[PROD] 恢复倒计时结束，开始恢复..."

        # 先确保测试模型已停
        if [ -x "$TEST_MODEL_CLI" ]; then
            log "[PROD] 停止测试模型: $TEST_MODEL_CLI stop"
            "$TEST_MODEL_CLI" stop 2>&1 | while read -r line; do log "[PROD]   $line"; done
        fi

        # 等待测试端口释放
        local waited=0
        while [ "$waited" -lt 30 ]; do
            sleep 1
            waited=$((waited + 1))
            if ss -tlnp 2>/dev/null | grep -q ":${TEST_PORT} "; then
                continue
            fi
            log "[PROD] 端口 ${TEST_PORT} 已释放 (${waited}s)"
            break
        done

        # 恢复生产
        if [ "$svc" = "qwen35b" ]; then
            log "[PROD] 恢复生产: $cli start"
            "$cli" start 2>&1 | while read -r line; do log "[PROD]   $line"; done
        elif [ -n "$cli" ] && [ -x "$cli" ]; then
            log "[PROD] 恢复生产: $cli start"
            "$cli" start 2>&1 | while read -r line; do log "[PROD]   $line"; done
        else
            log "[PROD] CLI 不存在，直接 systemd start"
            systemctl --user start "$svc" 2>&1 | while read -r line; do log "[PROD]   $line"; done
        fi

        # 验证恢复
        sleep 5
        if systemctl --user is-active "$svc" 2>/dev/null | grep -q active; then
            log "[PROD] ✅ 生产模型 $model 已恢复"
        else
            log "[PROD] ❌ 生产模型 $model 恢复失败，请手动处理"
        fi
    ) &
    local bg_pid=$!
    log "[PROD] 恢复进程已后台运行 (PID $bg_pid)"
}

# ═══════════════════════════════════════════════════════════════
# 主流程
# ═══════════════════════════════════════════════════════════════

deploy_test() {
    log "========================================="
    log "部署安全测试开始"
    log "========================================="

    # ── 阶段 1: 端口检查 ──
    log ""
    log "━━━ 阶段 1: 端口检查 ━━━"
    local probe
    probe=$(probe_port_9070)
    log "[CHECK] Port 9070: $probe"

    identify_production_model "$probe"
    if [ -n "$PROD_INFO" ]; then
        log "[PROD] 发现生产模型: $(echo "$PROD_INFO" | sed 's/command=[^ ]* /  CLI: /' | sed 's/service=.*//' )"
        log "[PROD]   $(echo "$PROD_INFO" | tr ' ' '\n' | sed 's/^/   /' | tr '\n' ' ')"
    else
        log "[PROD] 无生产模型运行，端口 9070 空闲"
    fi

    # ── 阶段 2: 停生产 ──
    log ""
    log "━━━ 阶段 2: 停止生产模型 ━━━"
    stop_production

    # ── 阶段 3: 运行部署 ──
    log ""
    log "━━━ 阶段 3: 部署测试 ━━━"
    local test_result=0
    run_deploy_test || test_result=$?

    # ── 阶段 4: 恢复生产 ──
    log ""
    log "━━━ 阶段 4: 恢复生产模型 ━━━"
    restore_production

    log ""
    log "========================================="
    if [ $test_result -ne 0 ]; then
        log "部署测试失败 (exit $test_result)，日志: $LOG_FILE"
    else
        log "部署测试成功，日志: $LOG_FILE"
    fi
    log "========================================="

    return $test_result
}

# ═══════════════════════════════════════════════════════════════
# 入口
# ═══════════════════════════════════════════════════════════════

case "${1:-}" in
    --quick)
        # 只运行阶段 1，不做任何实际部署
        probe=$(probe_port_9070)
        identify_production_model "$probe"
        if [ -n "$PROD_INFO" ]; then
            echo "Port 9070 被占用: $PROD_INFO"
        else
            echo "Port 9070 空闲"
        fi
        ;;
    --help|-h)
        echo "用法: $0 [deploy_test|--quick|--help]"
        echo ""
        echo "  deploy_test  完整流程：检查→停生产→部署→恢复（后台）"
        echo "  --quick      只检查端口，不执行任何部署或停恢复"
        echo "  --help       显示帮助"
        ;;
    *)
        deploy_test "$@"
        ;;
esac
