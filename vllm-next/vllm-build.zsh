# vllm-build — zshrc snippet (source this file from ~/.zshrc)
#
# Add to ~/.zshrc:
#   source ~/deploy/vllm-next/vllm-build.zsh
#
# Provides TWO modes of operation:
#   A) Daemon mode  — start/stop/restart/status/logs  (full automated pipeline)
#   B) Manual mode  — step-N / from-N / steps         (per-step foreground control)
#
# Service:   vllm-builder.service (systemd --user)
# State:     ~/.local/state/vllm-build/{next_step, build.log}
# Script:    ~/deploy/vllm-next/vllm-build.sh
#
# Tip: when a step crashes (OOM, etc.), check it by running that step manually:
#   vllm-build-step 3     # runs step 3 in foreground, shows real-time output

# ─── Config ────────────────────────────────────────────────
_VB_SCRIPT="${VLLM_BUILD_SH:-$HOME/deploy/vllm-next/vllm-build.sh}"
_VB_STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/vllm-build"
_VB_STATE_FILE="$_VB_STATE_DIR/next_step"
_VB_LOG_FILE="$_VB_STATE_DIR/build.log"
_VB_SVC="vllm-builder.service"

# Pretty enum: step number → human label
_VB_STEP_LABEL() {
    case "$1" in
        2) echo "cmake --preset release (TRITON_KERNELS_SRC_DIR, FetchContent fetch deps)";;
        3) echo "cmake --build build --target _C -j2                    (slowest, 15-30 min)";;
        4) echo "cmake --build build --target _C_stable_libtorch -j2";;
        5) echo "cmake --build build --target _moe_C -j2";;
        6) echo "cmake --build build --target cumem_allocator -j2";;
        7) echo "cmake --build build --target install -j2";;
        8) echo "VLLM_USE_PRECOMPILED=1 pip install -e . --no-build-isolation";;
        *) echo "?";;
    esac
}

# ─── DAEMON-mode commands ───────────────────────────────────
vllm-build-start() {
    systemctl --user daemon-reload 2>/dev/null
    systemctl --user start "$_VB_SVC"
    print -r -- "✓ started $_VB_SVC (resumes from state file)"
    vllm-build-status
}

vllm-build-stop() {
    systemctl --user stop "$_VB_SVC"
    print -r -- "✓ stopped $_VB_SVC"
}

vllm-build-restart() {
    systemctl --user restart "$_VB_SVC"
    print -r -- "✓ restarted $_VB_SVC"
    vllm-build-status
}

vllm-build-logs() {
    [ -f "$_VB_LOG_FILE" ] || { print -r -- "(log not yet created)"; return 1; }
    tail -F "$_VB_LOG_FILE"
}

vllm-build-clear() {
    [ -f "$_VB_LOG_FILE" ] || { print -r -- "(no log to truncate)"; return; }
    tail -n 200 "$_VB_LOG_FILE" > "$_VB_LOG_FILE.tmp" \
        && mv "$_VB_LOG_FILE.tmp" "$_VB_LOG_FILE"
    print -r -- "✓ log truncated to last 200 lines (state preserved)"
}

vllm-build-reset() {
    [ "${1:-}" = "--force" ] && { print "2" > "$_VB_STATE_FILE" && print "✓ state reset to 2"; return; }
    print -rn "Reset state to Step 2? Existing build/ kept, all 8 steps rerun. [y/N] "
    read -r ans
    case "$ans" in
        y|Y|yes|YES) print "2" > "$_VB_STATE_FILE" && print "✓ state reset to 2";;
        *) print "(cancelled)";;
    esac
}

# ─── REBUILD (reset + restart daemon) ────────────────────────
vllm-build-rebuild() {
    print -r -- "Full rebuild: stop → reset to Step 2 → restart"
    systemctl --user stop "$_VB_SVC" 2>/dev/null
    vllm-build-reset --force
    systemctl --user start "$_VB_SVC"
    print -r -- "✓ daemon rebuilt from Step 2"
    vllm-build-status
}

# ─── MANUAL-mode commands (per-step foreground) ─────────────
vllm-build-steps() {
    print -r -- "═══════════════════════════════════════════════════════════════"
    print -r -- "vLLM Incremental Compile — Per-Step Reference"
    print -r -- "═══════════════════════════════════════════════════════════════"
    for n in 2 3 4 5 6 7 8; do
        print -r -- "Step $n/8: $(_VB_STEP_LABEL $n)"
    done
    print -r -- "═══════════════════════════════════════════════════════════════"
    print -r -- "Run one step:        vllm-build-step N"
    print -r -- "Run N → end (fg):    vllm-build-from N"
    print -r -- "Run all (bg daemon): vllm-build-start"
    print -r -- "Rebuild from Step 2: vllm-build-reset"
}

vllm-build-step() {
    # Usage: vllm-build-step <N>     # N in 2..8
    local n="${1:?Usage: vllm-build-step <N  where N is 2..8>}"
    if ! [[ "$n" =~ ^[2-8]$ ]]; then
        print -r -- "✗ step must be 2..8, got '$n'"
        return 1
    fi
    local act
    act=$(systemctl --user is-active "$_VB_SVC" 2>/dev/null)
    if [ "$act" = "active" ]; then
        print -r -- "⚠ daemon is active. Stop first with vllm-build-stop (or accept concurrent state writes)."
        if ! read -q "REPLY?Continue anyway? [y/N] "; then
            print "(cancelled)"
            return 1
        fi
    fi
    print -r -- "▶ Now running Step $n (foreground) — output → $_VB_LOG_FILE"
    bash "$_VB_SCRIPT" "step-$n"
}

vllm-build-from() {
    # Usage: vllm-build-from <N>     # N in 2..8
    local n="${1:?Usage: vllm-build-from <N  where N is 2..8>}"
    if ! [[ "$n" =~ ^[2-8]$ ]]; then
        print -r -- "✗ N must be 2..8, got '$n'"
        return 1
    fi
    local act
    act=$(systemctl --user is-active "$_VB_SVC" 2>/dev/null)
    if [ "$act" = "active" ]; then
        print -r -- "⚠ daemon is active. Stop first with vllm-build-stop."
        return 1
    fi
    print -r -- "▶ Now running Steps ${n}..8 (foreground)"
    bash "$_VB_SCRIPT" "from-$n"
}

# ─── STATUS (works in BOTH modes) ────────────────────────────
vllm-build-status() {
    local state active since next_step
    state=$(cat "$_VB_STATE_FILE" 2>/dev/null || echo "?")
    active=$(systemctl --user is-active "$_VB_SVC" 2>/dev/null || echo "inactive")
    since=$(systemctl --user show "$_VB_SVC" -p ActiveEnterTimestamp --value 2>/dev/null)

    print -r -- "═══════════════════════════════════════════════════════════════"
    print -r -- "vLLM Build Daemon / Manual Step CLI"
    print -r -- "═══════════════════════════════════════════════════════════════"
    print -r -- "Daemon state   : $active"
    print -r -- "Daemon started : ${since:-never}"
    print -r -- "State file     : $state"
    case "$state" in
        DONE)
            print -r -- "Status         : ✓ all 8 steps complete (~$HOME/deploy/vllm-next/.venv has vllm)";;
        "")
            print -r -- "Status         : ? never started";;
        2)
            print -r -- "Status         : Step 1 (env prep) done previously. About to run Step 2 (cmake configure).";;
        *)
            # state = next_step_to_run => last completed = state-1
            local completed=$((state - 1))
            print -r -- "Last completed : Step $completed — $(_VB_STEP_LABEL $completed)"
            print -r -- "Next step      : Step $state   — $(_VB_STEP_LABEL $state)"
            print -r -- "Manual options : vllm-build-step $state    or    vllm-build-from $state";;
    esac
    print -r -- "Log file       : $_VB_LOG_FILE"
    print -r -- "═══════════════════════════════════════════════════════════════"
    if [ -f "$_VB_LOG_FILE" ]; then
        print -r -- "─── last 8 log lines ───────────────────────────────────────────"
        tail -n 8 "$_VB_LOG_FILE" | sed 's/^/  /'
    fi
}

# ─── Tab completion overrides (best-effort) ─────────────────
# compdef first arg MUST be a function name, not a command string.
# Real completion needs _service helper; this is best-effort.
compdef vllm-build-step  2>/dev/null
compdef vllm-build-from  2>/dev/null
