#!/usr/bin/env bash
# nvfp4-monitor.sh — 部署 NVFP4 期间的系统资源监控（持久化到磁盘，硬关机后可复盘）
# 用法: bash scripts/nvfp4-monitor.sh /path/to/logfile [duration_seconds]
# 默认每 3 秒记录一次：时间 / 内存 / swap / 内存压力 / GPU / 进程内存 TOP5

LOG="$1"
DURATION="${2:-0}"   # 0 = 无限
INTERVAL=3

mkdir -p "$(dirname "$LOG")"
echo "=== nvfp4-monitor started $(date '+%F %T') (interval=${INTERVAL}s, duration=${DURATION}s) ===" > "$LOG"

START=$(date +%s)
while :; do
  NOW=$(date '+%F %T')

  # 内存 / swap
  MEM=$(free -m | awk '/^Mem:/{printf "used=%dMB free=%dMB avail=%dMB", $3, $4, $7}')
  SWAP=$(free -m | awk '/^Swap:/{printf "used=%dMB free=%dMB", $3, $4}')

  # 内核内存压力 (psi) — 硬挂前最后的信号
  PSI=""
  if [ -r /proc/pressure/memory ]; then
    PSI=$(tr '\n' ' ' < /proc/pressure/memory)
  fi

  # GPU
  GPU=$(nvidia-smi --query-gpu=memory.used,memory.total,utilization.gpu,temperature.gpu --format=csv,noheader,nounits 2>/dev/null | head -1)

  # 进程内存 TOP5（SGLang/vLLM 相关）
  TOP=$(ps -eo rss,comm,args --sort=-rss 2>/dev/null | head -6 | awk 'NR==1{next}{printf "  %s(%.1fGB)", $2, $1/1048576}' | cut -c1-200)

  # CPU 负载 + 最长运行进程状态
  LOAD=$(cut -d' ' -f1-3 /proc/loadavg)

  echo "[$NOW] mem:$MEM swap:$SWAP load:$LOAD gpu:[$GPU] psi:[$PSI] top:$TOP" >> "$LOG"

  if [ "$DURATION" -gt 0 ]; then
    ELAPSED=$(( $(date +%s) - START ))
    [ "$ELAPSED" -ge "$DURATION" ] && break
  fi
  sleep "$INTERVAL"
done
echo "=== nvfp4-monitor ended $(date '+%F %T') ===" >> "$LOG"
