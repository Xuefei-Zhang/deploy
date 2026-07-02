#!/bin/bash
# proxy-watchdog.sh — Mode-aware proxy watchdog
#
# 根据当前代理模式自适应守护:
#   - LiteLLM 模式: 不干预 (litellm-rollback.sh 负责监控 + 回滚)
#   - cc-switch 模式: 通过 systemctl + 端口探测检查, 异常则 systemctl restart
#
# 关键原则: 永不直接 nohup 启动进程, 全部通过 systemctl 管理.

SERVICE_NAME="cc-switch-proxy"
PROXY_PORT=15721
CHECK_INTERVAL=15
LOG="/tmp/proxy-watchdog.log"
BACKEND_URL="http://localhost:9070/v1/models"

SERVICE_DIR="$HOME/.config/systemd/user"
SERVICE_FILE="${SERVICE_DIR}/${SERVICE_NAME}.service"
UPSTREAM="http://localhost:9070"

# cc-switch 脚本路径
PROXY_SWITCH_DIR="$HOME/deploy/proxy-switch"
CC_SWITCH_SCRIPT="${PROXY_SWITCH_DIR}/cc-switch-proxy.py"

detect_mode() {
  if [[ ! -f "$SERVICE_FILE" ]]; then
    echo "none"
    return
  fi
  local execstart
  execstart=$(grep -m1 '^ExecStart=' "$SERVICE_FILE" | cut -d= -f2-)
  if echo "$execstart" | grep -q 'litellm'; then
    echo "litellm"
  elif echo "$execstart" | grep -q 'cc-switch\|python3.*cc-switch'; then
    echo "cc-switch"
  else
    echo "unknown"
  fi
}

port_listening() {
  ss -tlnp "sport = :${PROXY_PORT}" 2>/dev/null | grep -q "${PROXY_PORT}"
}

log() {
  echo "$(date '+%Y-%m-%d %H:%M:%S') [watchdog] $*" | tee -a "$LOG"
}

log "proxy-watchdog started (interval: ${CHECK_INTERVAL}s)"
log "Watching service: ${SERVICE_NAME}, port: ${PROXY_PORT}"

while true; do
  mode=$(detect_mode)

  case "$mode" in
    litellm)
      # LiteLLM 模式: litellm-rollback.sh 负责监控 + 回滚, 本脚本不干预
      ;;

    cc-switch)
      if ! port_listening; then
        log "cc-switch not listening on port ${PROXY_PORT}"

        # 先确认后端 vLLM 就绪, 避免后段挂掉时反复重启代理
        backend_ok=false
        if curl -sf --max-time 3 "${BACKEND_URL}" >/dev/null 2>&1; then
          backend_ok=true
        fi

        if [ "$backend_ok" != true ]; then
          log "Backend vLLM not ready (${BACKEND_URL}) — will retry next cycle"
        else
          if systemctl --user is-active "${SERVICE_NAME}" &>/dev/null; then
            # systemd 说 active 但端口没在监听 — 服务可能挂了但进程未退出
            log "Service shows active but port unreachable — restarting via systemctl"
            systemctl --user restart "${SERVICE_NAME}"
          elif systemctl --user is-failed "${SERVICE_NAME}" &>/dev/null; then
            # systemd 记录了失败 — 重置状态后重启
            log "Service is in failed state — resetting and restarting"
            systemctl --user reset-failed "${SERVICE_NAME}" 2>/dev/null || true
            systemctl --user restart "${SERVICE_NAME}"
          else
            # 完全没在运行 (可能从未启动过)
            log "Service not running — starting"
            systemctl --user start "${SERVICE_NAME}"
          fi

          # 等待几秒看是否恢复
          sleep 3
          if port_listening; then
            log "cc-switch recovered on port ${PROXY_PORT}"
          else
            log "WARN: cc-switch still not listening after restart"
          fi
        fi
      fi
      ;;

    none)
      # 没有 systemd service — 这是首次启动或 service 文件被删除
      # 默认初始化 cc-switch 作为兜底链路
      log "No proxy service file found — initializing cc-switch as default"

      if [[ ! -f "$CC_SWITCH_SCRIPT" ]]; then
        log "ERROR: cc-switch script not found at ${CC_SWITCH_SCRIPT} — cannot initialize"
      else
        # 生成 systemd service 文件 (与 proxy-tool 逻辑一致)
        mkdir -p "$SERVICE_DIR"
        cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=CC-Switch Proxy (port ${PROXY_PORT})
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${CC_SWITCH_SCRIPT} --port ${PROXY_PORT} --upstream ${UPSTREAM}
Restart=always
RestartSec=30
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
EOF

        systemctl --user daemon-reload
        systemctl --user enable "${SERVICE_NAME}"
        systemctl --user restart "${SERVICE_NAME}"

        sleep 3
        if port_listening; then
          log "cc-switch initialized on port ${PROXY_PORT}"
        else
          log "WARN: cc-switch started but not listening on port ${PROXY_PORT}"
        fi
      fi
      ;;

    unknown)
      # systemd service 文件存在但无法识别 ExecStart 格式 — 日志警告不干预
      log "WARN: unknown proxy mode in ${SERVICE_FILE} — manual check needed"
      ;;
  esac

  sleep "$CHECK_INTERVAL"
done
