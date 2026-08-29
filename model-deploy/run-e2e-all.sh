#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# E2E Full Serial Deployment Pipeline
#
# Cycles through model profiles, deploying each to port 9070,
# running the full proxy test suite, and generating per-model reports.
#
# Fail-fast: stops on first failure.
# ──────────────────────────────────────────────────────────────
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DEPLOY_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPORT_DIR="/tmp/e2e-reports"
LOG_FILE="/tmp/e2e-orchestrator.log"

# Profiles to test (lightest to heaviest)
# Note: qwen35b-prod removed — OOM on this machine (35B model > 48GB GPU)
PROFILES=(
    "qwopus-prod"
)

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
restore_production() {
    log_info "=== Phase 4: Restoring production model ==="

    if [ -n "$PRODUCTION_SERVICE" ]; then
        log_info "Starting service: ${PRODUCTION_SERVICE}"
        systemctl --user start "$PRODUCTION_SERVICE" 2>/dev/null || {
            log_warn "Failed to start service ${PRODUCTION_SERVICE}"
            return 0  # Don't fail the whole pipeline for this
        }

        log_info "Waiting for production model to be ready..."
        local timeout=180
        local start=$(date +%s)
        while true; do
            if curl -sf http://localhost:9070/v1/models >/dev/null 2>&1; then
                log_success "Production model restored"
                return 0
            fi
            if [ $(( $(date +%s) - start )) -gt $timeout ]; then
                log_warn "Production model not ready after ${timeout}s"
                return 0
            fi
            sleep 5
        done
    else
        log_info "No production service to restore"
    fi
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
    echo "╔══════════════════════════════════════════════════════════╗"
    echo "║          E2E Full Serial Deployment Pipeline             ║"
    echo "╚══════════════════════════════════════════════════════════╝"
    echo ""

    log_info "Deploy directory: ${DEPLOY_DIR}"
    log_info "Report directory: ${REPORT_DIR}"
    log_info "Profiles to test: ${PROFILES[*]}"
    log_info "Timeout per profile: ${PROFILE_TIMEOUT}s"
    echo ""

    # Clean up report directory
    rm -rf "$REPORT_DIR"
    mkdir -p "$REPORT_DIR"

    # Initialize log
    echo "" > "$LOG_FILE"

    local exit_code=0

    # Phase 1: Detect production
    detect_production

    # Phase 2: Offload
    offload_production || {
        log_error "Failed to offload production model"
        exit 1
    }

    # Phase 3: Run profiles (fail-fast)
    for profile in "${PROFILES[@]}"; do
        if ! run_profile "$profile"; then
            log_error "Pipeline failed at profile: ${profile}"
            exit_code=1
            break  # Fail-fast
        fi

        # GPU reset between profiles
        gpu_reset
    done

    # Phase 4: Restore production
    restore_production

    # Summary
    echo ""
    log_info "=== Pipeline Summary ==="
    if [ $exit_code -eq 0 ]; then
        log_success "All profiles passed!"
    else
        log_error "Pipeline failed"
    fi
    log_info "Reports saved to: ${REPORT_DIR}"
    log_info "Log file: ${LOG_FILE}"

    exit $exit_code
}

# Run main
main "$@"
