#!/bin/bash
# Watchdog: auto-restart cc-switch proxy if it dies
while true; do
  if ! pgrep -f "cc-switch-proxy.py" >/dev/null 2>&1; then
    if curl -sf http://localhost:9070/v1/models >/dev/null 2>&1; then
      echo "$(date): Proxy not running, restarting..."
      nohup python3 ~/deploy/proxy-switch/cc-switch-proxy.py \
        --port 15721 --upstream http://localhost:9070 \
        >> /tmp/cc-switch-proxy.log 2>&1 &
    else
      echo "$(date): vLLM not ready, waiting..."
    fi
  fi
  sleep 15
done
