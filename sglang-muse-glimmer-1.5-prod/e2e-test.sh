#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# sglang-muse-glimmer-1.5-prod e2e-test wrapper — generated from model.yaml, do not edit
# ──────────────────────────────────────────────────────────────
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
E2E_FRAMEWORK="$HOME/deploy/model-deploy/e2e-test.py"

if [ ! -f "$E2E_FRAMEWORK" ]; then
    echo "ERROR: E2E test framework not found at $E2E_FRAMEWORK"
    exit 1
fi

exec python3 "$E2E_FRAMEWORK" --profile sglang-muse-glimmer-1.5-prod "$@"
