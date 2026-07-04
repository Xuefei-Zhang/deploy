#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# vllm-prod e2e-test wrapper
# 从当前目录调用集中的 E2E 测试框架
# ──────────────────────────────────────────────────────────────
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
E2E_FRAMEWORK="$HOME/deploy/model-deploy/e2e-test.py"

if [ ! -f "$E2E_FRAMEWORK" ]; then
    echo "ERROR: E2E test framework not found at $E2E_FRAMEWORK"
    echo "Make sure model-deploy is at ~/deploy/model-deploy/"
    exit 1
fi

exec python3 "$E2E_FRAMEWORK" --profile vllm-prod "$@"
