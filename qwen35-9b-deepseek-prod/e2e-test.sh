#!/usr/bin/env bash
set -eu
E2E_FRAMEWORK="$HOME/deploy/model-deploy/e2e-test.py"
if [ ! -f "$E2E_FRAMEWORK" ]; then
    echo "ERROR: E2E test framework not found at $E2E_FRAMEWORK"
    exit 1
fi
exec python3 "$E2E_FRAMEWORK" --profile qwen35-9b-deepseek-prod "$@"
