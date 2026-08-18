#!/usr/bin/env bash
# desired-state.sh — Shared state management for deploy topology
#
# Source this from CLI scripts to signal the watchdog about
# intentional stops vs. unexpected crashes.
#
# Usage:
#   source ~/deploy/common/desired-state.sh
#   set_desired_state "stopped"    # before intentional stop
#   set_desired_state "running"    # after successful start
#   set_desired_state "offloaded"  # after offload (GPU freed)

DESIRED_STATE_FILE="/tmp/.deploy-desired-state"

set_desired_state() {
    echo "$1" > "$DESIRED_STATE_FILE" 2>/dev/null || true
}

get_desired_state() {
    if [[ -f "$DESIRED_STATE_FILE" ]]; then
        cat "$DESIRED_STATE_FILE"
    else
        echo "running"
    fi
}
