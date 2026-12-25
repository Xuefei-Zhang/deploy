#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# E2E Full Serial Deployment Pipeline
#
# Cycles through model profiles, deploying each to port 9070,
# running the full proxy test suite, and generating per-model reports.
#
# CI tiering — profile selection is read DIRECTLY from
# model-deploy/models/*.yaml (ci_status: active | watch | disabled,
# ci_regular: true). No j2 template plumbing is involved.
#
#   Selection source : first positional argument, else $PROFILES env var.
#   Selection values :
#       (empty/omitted) -> the regular set (ci_regular: true)
#       "all"           -> every profile with ci_status in {active, watch}
#       comma list      -> exactly those profiles, in the given order
#   Selecting a profile whose ci_status is "disabled" is an error (exit 2).
#
# Exit code is determined ONLY by ci_status=active profiles:
#   - an active profile failing/timing out  -> non-zero exit (fail-fast).
#   - a watch profile failing/timing out    -> logged as non-blocking
#     ("watch: <profile> FAILED (non-blocking, known-unstable)"), the run
#     continues, and the overall exit stays 0 if all active profiles passed.
#
# --list: print the resolved profile list (with statuses) and exit 0 WITHOUT
#   touching GPU, vLLM, or any service. This is the only read-only mode.
# ──────────────────────────────────────────────────────────────
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DEPLOY_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
MODELS_DIR="${SCRIPT_DIR}/models"
REPORT_DIR="/tmp/e2e-reports"
LOG_FILE="/tmp/e2e-orchestrator.log"

# Timeout per profile (10 minutes = 600 seconds)
PROFILE_TIMEOUT=600

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

log() {
    local msg="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
    echo -e "$msg" | tee -a "$LOG_FILE"
}

log_success() {
    log "${GREEN}✓ $*${NC}"
}

log_error() {
    log "${RED}✗ $*${NC}"
}

log_warn() {
    log "${YELLOW}⚠ $*${NC}"
}

log_info() {
    log "${BLUE}▸ $*${NC}"
}

# ──────────────────────────────────────────────────────────────
# Profile resolution (CI tiering)
#
# Reads ci_status/ci_regular straight out of model-deploy/models/*.yaml via
# python3 + yaml. On success populates RESOLVED_PROFILES / RESOLVED_STATUS /
# RESOLVED_REGULAR (parallel arrays, in run order). Exits 2 on an invalid
# selection (disabled profile, unknown profile, or nothing to select).
# ──────────────────────────────────────────────────────────────
RESOLVED_PROFILES=()
RESOLVED_STATUS=()
RESOLVED_REGULAR=()

resolve_profiles() {
    local mode="$1" select_arg="$2"
    local out rc
    set +e
    out="$(python3 - "$mode" "$select_arg" "$MODELS_DIR" <<'PY'
import sys
from pathlib import Path
import yaml

mode, select_arg, models_dir = sys.argv[1], sys.argv[2], Path(sys.argv[3])

def fail(msg):
    sys.stderr.write(msg + "\n")
    sys.exit(2)

profiles = {}
for yml in sorted(models_dir.glob("*.yaml")):
    try:
        data = yaml.safe_load(yml.read_text())
    except Exception as e:
        fail("Failed to parse %s: %s" % (yml.name, e))
    if not isinstance(data, dict) or "id" not in data:
        continue
    profiles[data["id"]] = {
        "status": data.get("ci_status"),
        "regular": bool(data.get("ci_regular", False)),
    }

avail = ", ".join(sorted(profiles))

if mode == "explicit":
    names = [n.strip() for n in select_arg.split(",") if n.strip()]
    if not names:
        fail("Error: empty profile list (got: %r)" % select_arg)
    ordered = []
    for n in names:
        if n not in profiles:
            fail("Error: profile '%s' not found. Available: %s" % (n, avail))
        if profiles[n]["status"] == "disabled":
            fail("Error: profile '%s' has ci_status: disabled - it must never run. "
                 "Remove it from the selection." % n)
        ordered.append(n)
elif mode == "all":
    # active + watch: every explicitly-runnable profile. Profiles without a
    # ci_status (e.g. the frozen/untracked nvfp4 profile) are excluded.
    ordered = sorted(
        (p for p in profiles if profiles[p]["status"] in ("active", "watch")),
        key=lambda p: (0 if profiles[p]["status"] == "active" else 1, p),
    )
elif mode == "regular":
    ordered = sorted(p for p in profiles if profiles[p]["regular"])
else:
    fail("internal: bad mode %r" % mode)

if not ordered:
    fail("No profiles selected for mode '%s' (check ci_status/ci_regular in %s)"
         % (mode, models_dir))

for p in ordered:
    print("%s\t%s\t%s" % (p, profiles[p]["status"] or "none",
                          "1" if profiles[p]["regular"] else "0"))
PY
)"
    rc=$?
    set -euo pipefail
    if [ "$rc" -ne 0 ]; then
        # python already printed the specific error to stderr
        exit "$rc"
    fi

    RESOLVED_PROFILES=()
    RESOLVED_STATUS=()
    RESOLVED_REGULAR=()
    local name status regular
    while IFS=$'\t' read -r name status regular; do
        [ -z "$name" ] && continue
        RESOLVED_PROFILES+=("$name")
        RESOLVED_STATUS+=("$status")
        RESOLVED_REGULAR+=("$regular")
    done <<< "$out"
}

# Print the resolved plan for the full run. Called after detect_production,
# so it reports what will be restored at the end.
print_plan() {
    log_info "=== Resolved CI plan ==="
    log_info "Profiles to test (in order):"
    local i n st reg tag
    for i in "${!RESOLVED_PROFILES[@]}"; do
        n="${RESOLVED_PROFILES[$i]}"; st="${RESOLVED_STATUS[$i]}"; reg="${RESOLVED_REGULAR[$i]}"
        tag=""; [ "$reg" = "1" ] && tag=" (regular)"
        log_info "  $((i+1)). ${n} [ci_status=${st}${tag}]"
    done
    log_info "Will restore at end: service=${PRODUCTION_SERVICE:-<none>}  model=${PRODUCTION_MODEL:-<none>}"
}

# --list: print the resolved selection and exit 0. Strictly read-only: no GPU,
# vLLM, or service is touched, and no log/report files are written.
print_list() {
    printf 'Resolved profile selection\n'
    printf '  mode:   %s\n' "$MODE"
    printf '  source: %s\n' "$SELECT_SOURCE"
    printf '\n'
    printf '  %-28s  %-10s  %s\n' "PROFILE" "ci_status" "regular"
    local i n st reg
    for i in "${!RESOLVED_PROFILES[@]}"; do
        n="${RESOLVED_PROFILES[$i]}"; st="${RESOLVED_STATUS[$i]}"; reg="${RESOLVED_REGULAR[$i]}"
        printf '  %-28s  %-10s  %s\n' "$n" "$st" "$([ "$reg" = "1" ] && echo yes || echo no)"
    done
    printf '\n  %d profile(s). Read-only --list: no GPU/vLLM/service touched; production restore target is probed at run time.\n' "${#RESOLVED_PROFILES[@]}"
}

usage() {
    cat <<EOF
Usage: $(basename "$0") [profile-selection] [--list]

Arguments:
  profile-selection   comma-separated list, "all", or omit (-> regular set).
                      Taken from the first positional argument, else \$PROFILES.
  --list              print the resolved profile list + statuses and exit 0.
                      Read-only: touches no GPU/vLLM/service.

Exit code reflects ONLY ci_status=active profiles; watch failures are
non-blocking. Selecting a ci_status:disabled profile exits 2.
EOF
}

# ──────────────────────────────────────────────────────────────
# GPU Reset — nuclear cleanup
# ──────────────────────────────────────────────────────────────
gpu_reset() {
    log_info "Performing GPU reset..."
    nvidia-smi --gpu-reset 2>/dev/null || {
        log_warn "GPU reset failed, trying manual cleanup..."
        # Kill any remaining CUDA processes
        fuser -k /dev/nvidia* 2>/dev/null || true
        sleep 2
    }
    log_success "GPU reset complete"
}

# ──────────────────────────────────────────────────────────────
# Kill processes on a specific port
# ──────────────────────────────────────────────────────────────
kill_port() {
    local port=$1
    local pids
    pids=$(lsof -ti ":${port}" 2>/dev/null || true)
    if [ -n "$pids" ]; then
        log_info "Killing processes on port ${port}: ${pids}"
        echo "$pids" | xargs kill -9 2>/dev/null || true
        sleep 2
    fi
}

# ──────────────────────────────────────────────────────────────
# Wait for port to be free
# ──────────────────────────────────────────────────────────────
wait_port_free() {
    local port=$1
    local timeout=${2:-30}
    local start=$(date +%s)

    while true; do
        if ! lsof -ti ":${port}" >/dev/null 2>&1; then
            return 0
        fi
        if [ $(( $(date +%s) - start )) -gt $timeout ]; then
            return 1
        fi
        sleep 1
    done
}

# ──────────────────────────────────────────────────────────────
# Phase 1: Detect production model
# ──────────────────────────────────────────────────────────────
PRODUCTION_MODEL=""
PRODUCTION_SERVICE=""

detect_production() {
    log_info "=== Phase 1: Detecting production model ==="

    # Try to detect what's running on port 9070
    local response
    if response=$(curl -sf http://localhost:9070/v1/models 2>/dev/null); then
        # Extract model name from response
        PRODUCTION_MODEL=$(echo "$response" | python3 -c "
import sys, json
try:
    data = json.load(sys.stdin)
    if 'data' in data and len(data['data']) > 0:
        print(data['data'][0].get('id', 'unknown'))
    else:
        print('unknown')
except:
    print('unknown')
" 2>/dev/null || echo "unknown")

        # Try to find the systemd service.
        # vllm-qwen38-fp8 is the current production (serves Qwen3.8-27B-FP8 as
        # "Qwen3.6-27B-FP8"); list it first so detection picks it for restore.
        for service in vllm-qwen38-fp8 vllm-fp8 nvfp4 qwopus; do
            if systemctl --user is-active "$service" >/dev/null 2>&1; then
                PRODUCTION_SERVICE="$service"
                break
            fi
        done

        log_success "Production model detected: ${PRODUCTION_MODEL}"
        log_info "Systemd service: ${PRODUCTION_SERVICE:-none found}"
    else
        log_warn "No production model detected on port 9070"
        PRODUCTION_MODEL=""
        PRODUCTION_SERVICE=""
    fi
}

# ──────────────────────────────────────────────────────────────
# Phase 2: Offload production
# ──────────────────────────────────────────────────────────────
offload_production() {
    log_info "=== Phase 2: Offloading production model ==="

    if [ -z "$PRODUCTION_SERVICE" ]; then
        log_info "No systemd service to stop, killing port 9070 directly"
        kill_port 9070
        wait_port_free 9070 30 || {
            log_error "Port 9070 not freed after 30s"
            return 1
        }
    else
        log_info "Stopping service: ${PRODUCTION_SERVICE}"
        systemctl --user stop "$PRODUCTION_SERVICE" 2>/dev/null || true
        wait_port_free 9070 60 || {
            log_error "Port 9070 not freed after 60s"
            return 1
        }
    fi

    gpu_reset
    log_success "Production offloaded"
}

# ──────────────────────────────────────────────────────────────
# Phase 4: Restore production
# ──────────────────────────────────────────────────────────────
# RESTORE_OK tracks whether production was restored (or did not need
# restoring). AGENTS.md Phase 3: regardless of test outcome the system
# MUST be restored and VERIFIED; an unverified restore fails the run
# even when all tests passed ("all green but broken" guard).
RESTORE_OK=true

restore_production() {
    log_info "=== Phase 4: Restoring production model ==="
    RESTORE_OK=true

    if [ -n "$PRODUCTION_SERVICE" ]; then
        log_info "Starting service: ${PRODUCTION_SERVICE}"
        if ! systemctl --user start "$PRODUCTION_SERVICE" 2>/dev/null; then
            log_error "Failed to start service ${PRODUCTION_SERVICE}"
            RESTORE_OK=false
            return 1
        fi

        log_info "Waiting for production model to be ready (max 180s)..."
        local start=$(date +%s)
        while true; do
            if curl -sf http://localhost:9070/v1/models >/dev/null 2>&1; then
                # Verify the RESTORED model is the one we offloaded
                # (AGENTS.md Phase 3.4: verify restored model is healthy).
                local restored
                restored=$(curl -sf http://localhost:9070/v1/models 2>/dev/null | python3 -c "
import sys, json
try:
    data = json.load(sys.stdin)
    print(data['data'][0].get('id', 'unknown') if data.get('data') else 'unknown')
except Exception:
    print('unknown')
" 2>/dev/null || echo "unknown")
                if [ "$restored" = "$PRODUCTION_MODEL" ]; then
                    log_success "Production model restored and verified: ${PRODUCTION_MODEL}"
                    return 0
                fi
                log_error "Port 9070 is up but serves '${restored}', expected '${PRODUCTION_MODEL}'"
                RESTORE_OK=false
                return 1
            fi
            if [ $(( $(date +%s) - start )) -gt 180 ]; then
                log_error "Production model not ready after 180s"
                RESTORE_OK=false
                return 1
            fi
            sleep 5
        done
    else
        log_info "No production service to restore"
        log_warn "NOTE: production was down before the run; 9070 is left as-is. Verify manually."
        RESTORE_OK=false
    fi
    return 0
}

# ──────────────────────────────────────────────────────────────
# Run a single profile
# ──────────────────────────────────────────────────────────────
run_profile() {
    local profile=$1
    local profile_dir="${DEPLOY_DIR}/${profile}"
    local profile_report_dir="${REPORT_DIR}/${profile}"

    mkdir -p "$profile_report_dir"

    log_info "=== Testing profile: ${profile} ==="

    # Check if profile directory exists
    if [ ! -d "$profile_dir" ]; then
        log_error "Profile directory not found: ${profile_dir}"
        return 1
    fi

    # Run the profile's e2e-test.sh with timeout
    local exit_code=0
    timeout ${PROFILE_TIMEOUT} bash "$profile_dir/e2e-test.sh" \
        --json "${profile_report_dir}/report.json" \
        --markdown "${profile_report_dir}/report.md" 2>&1 | tee -a "$LOG_FILE" || exit_code=$?

    if [ $exit_code -eq 124 ]; then
        log_error "Profile ${profile} timed out after ${PROFILE_TIMEOUT}s"
        return 1
    elif [ $exit_code -ne 0 ]; then
        log_error "Profile ${profile} failed with exit code ${exit_code}"
        return 1
    fi

    log_success "Profile ${profile} passed"
    return 0
}

# ──────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────
main() {
    local arg
    local POSITIONAL="" LIST_MODE=0
    for arg in "$@"; do
        case "$arg" in
            --list)
                LIST_MODE=1
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            --*)
                echo "Error: unknown option: $arg" >&2
                usage >&2
                exit 2
                ;;
            *)
                if [ -z "$POSITIONAL" ]; then
                    POSITIONAL="$arg"
                else
                    echo "Error: unexpected extra argument: $arg (expected at most one profile selection)" >&2
                    usage >&2
                    exit 2
                fi
                ;;
        esac
    done

    # Selection source: first positional argument, else $PROFILES env var.
    local SELECT_ARG SELECT_SOURCE MODE
    if [ -n "$POSITIONAL" ]; then
        SELECT_ARG="$POSITIONAL"; SELECT_SOURCE="positional argument"
    elif [ -n "${PROFILES:-}" ]; then
        SELECT_ARG="$PROFILES"; SELECT_SOURCE="PROFILES env var"
    else
        SELECT_ARG=""; SELECT_SOURCE="(none -> default regular set)"
    fi

    if [ -z "$SELECT_ARG" ]; then
        MODE="regular"
    elif [ "$SELECT_ARG" = "all" ]; then
        MODE="all"
    else
        MODE="explicit"
    fi

    resolve_profiles "$MODE" "$SELECT_ARG"

    if [ "$LIST_MODE" -eq 1 ]; then
        print_list
        exit 0
    fi

    # ── Full run ──────────────────────────────────────────────
    echo "╔══════════════════════════════════════════════════════════╗"
    echo "║          E2E Full Serial Deployment Pipeline             ║"
    echo "╚══════════════════════════════════════════════════════════╝"
    echo ""

    log_info "Deploy directory: ${DEPLOY_DIR}"
    log_info "Report directory: ${REPORT_DIR}"
    log_info "Profiles to test: ${RESOLVED_PROFILES[*]}"
    log_info "Timeout per profile: ${PROFILE_TIMEOUT}s"
    echo ""

    # Clean up report directory
    rm -rf "$REPORT_DIR"
    mkdir -p "$REPORT_DIR"

    # Initialize log
    echo "" > "$LOG_FILE"

    # Phase 1: Detect production
    detect_production

    # Print the resolved plan (profiles + statuses + restore target)
    print_plan

    # Phase 2: Offload
    offload_production || {
        log_error "Failed to offload production model"
        exit 1
    }

    # Phase 3: Run profiles (tier-aware; fail-fast on active failure)
    local ACTIVE_FAIL=0 WATCH_FAIL=0
    local i profile st rc
    for i in "${!RESOLVED_PROFILES[@]}"; do
        profile="${RESOLVED_PROFILES[$i]}"
        st="${RESOLVED_STATUS[$i]}"
        rc=0
        run_profile "$profile" || rc=$?

        if [ "$st" = "watch" ]; then
            if [ $rc -ne 0 ]; then
                log_warn "watch: ${profile} FAILED (non-blocking, known-unstable)"
                WATCH_FAIL=1
            else
                log_success "watch: ${profile} passed"
            fi
        else
            # active (or un-tiered): blocking — a failure fails the run
            if [ $rc -ne 0 ]; then
                log_error "Active profile ${profile} FAILED — marking run as failed"
                ACTIVE_FAIL=1
                break  # Fail-fast (preserved from the original pipeline)
            fi
        fi

        # GPU reset between profiles (as in the original)
        gpu_reset
    done

    # Phase 4: Restore production
    restore_production

    # Summary
    echo ""
    log_info "=== Pipeline Summary ==="
    if [ $ACTIVE_FAIL -eq 0 ]; then
        log_success "All active profiles passed!"
    else
        log_error "Run failed: one or more active profiles failed"
    fi
    if [ $WATCH_FAIL -ne 0 ]; then
        log_warn "Watch profile(s) failed (non-blocking, known-unstable)"
    fi
    if [ "$RESTORE_OK" != true ]; then
        log_error "RESTORE FAILED — production was not restored/verified. The machine may be left in a broken state; check 9070 NOW."
    fi
    log_info "Reports saved to: ${REPORT_DIR}"
    log_info "Log file: ${LOG_FILE}"

    if [ $ACTIVE_FAIL -ne 0 ]; then
        exit 1
    fi
    if [ "$RESTORE_OK" != true ]; then
        exit 1
    fi
    exit 0
}

# Run main
main "$@"
