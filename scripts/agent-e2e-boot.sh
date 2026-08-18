#!/usr/bin/env bash
# agent-e2e-boot.sh — Boot-time launcher for the parallel Agent e2e sweep.
#
# Hands the actual work (agent-e2e-worker.sh) to an INDEPENDENT systemd scope
# via `systemd-run --user`, so the worker:
#   - survives this unit's exit (a plain setsid child would be killed when the
#     oneshot unit's cgroup is torn down),
#   - never blocks boot / login / other services,
#   - runs at most once (single-instance guard in the worker + unit check).
#
# Usage:
#   bash scripts/agent-e2e-boot.sh            # hand off to a systemd scope (boot path)
#   bash scripts/agent-e2e-boot.sh --wait     # run in foreground (manual/debug)

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")"/.. && pwd)"
WORKER="$REPO_ROOT/scripts/agent-e2e-worker.sh"
LAUNCH_LOG="$REPO_ROOT/logs/agent-e2e/boot-launch.log"
WORKER_UNIT="agent-e2e-worker"

mkdir -p "$REPO_ROOT/logs/agent-e2e"

if [[ "${1:-}" == "--wait" ]]; then
    exec bash "$WORKER"
fi

# Already running? Skip (worker also self-guards via flock).
if systemctl --user is-active --quiet "$WORKER_UNIT.service" 2>/dev/null; then
    echo "[$(date +%H:%M:%S)] $WORKER_UNIT already running; skip" >> "$LAUNCH_LOG"
    exit 0
fi

if command -v systemd-run >/dev/null 2>&1 && [[ -n "${XDG_RUNTIME_DIR:-}" ]]; then
    # Independent transient scope; --collect removes the unit after it exits.
    if systemd-run --user --collect --unit="$WORKER_UNIT" \
            --setenv=HOME=/home/xuefeiz2 \
            --setenv=PATH=/home/xuefeiz2/.venv/bin:/home/xuefeiz2/.local/bin:/home/xuefeiz2/.bun/bin:/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin \
            bash "$WORKER" >>"$LAUNCH_LOG" 2>&1; then
        echo "[$(date +%H:%M:%S)] worker handed to scope $WORKER_UNIT.service" >> "$LAUNCH_LOG"
    else
        echo "[$(date +%H:%M:%S)] systemd-run failed; falling back to setsid" >> "$LAUNCH_LOG"
        setsid bash "$WORKER" </dev/null >>"$LAUNCH_LOG" 2>&1 &
        disown 2>/dev/null || true
    fi
else
    # Non-systemd context (manual run): plain detach.
    setsid bash "$WORKER" </dev/null >>"$LAUNCH_LOG" 2>&1 &
    disown 2>/dev/null || true
    echo "[$(date +%H:%M:%S)] worker detached via setsid (pid $!)" >> "$LAUNCH_LOG"
fi
exit 0
