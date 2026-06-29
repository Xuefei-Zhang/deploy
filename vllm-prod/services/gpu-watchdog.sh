#!/bin/bash
# Blackwell GPU Watchdog
# Checks GPU health every 30s, resets if unresponsive

LOG="/var/log/gpu-watchdog.log"

# Require 3 consecutive failures before rescanning (avoids aggressive PCI resets
# that disturb the PCIe bus and disconnect WiFi). Check every 5 minutes.
FAILURES=0
THRESHOLD=3

while true; do
    if ! timeout 10 nvidia-smi -q -x > /dev/null 2>&1; then
        FAILURES=$((FAILURES + 1))
        echo "$(date): GPU check failed ($FAILURES/$THRESHOLD)" | tee -a "$LOG"
        if [ "$FAILURES" -ge "$THRESHOLD" ]; then
            echo "$(date): CRITICAL - GPU unresponsive ($THRESHOLD consecutive failures), forcing PCI rescan" | tee -a "$LOG"
            echo "1" > /sys/bus/pci/devices/0000:02:00.0/rescan 2>/dev/null
            echo "$(date): GPU rescanned" | tee -a "$LOG"
            FAILURES=0
        fi
    else
        if [ "$FAILURES" -gt 0 ]; then
            echo "$(date): GPU recovered (was $FAILURES failures, now ok)" | tee -a "$LOG"
        fi
        FAILURES=0
    fi
    sleep 300
done
