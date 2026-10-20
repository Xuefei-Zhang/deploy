#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# sglang-coder390-1m-prod e2e-test wrapper — generated from model.yaml, do not edit
# ──────────────────────────────────────────────────────────────
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
E2E_FRAMEWORK="$HOME/deploy/model-deploy/e2e-test.py"

if [ ! -f "$E2E_FRAMEWORK" ]; then
    echo "ERROR: E2E test framework not found at $E2E_FRAMEWORK"
    exit 1
fi

# 长上下文 profile: e2e 框架自己拉起进程，不经过 start.sh，所以影子模型目录
# 必须在这里先建好（完整 config + symlink），否则被测进程用原生 config 起，
# context-length 超原生 max 时位置编码仍是 native。
python3 "$SCRIPT_DIR/../scripts/make_longctx_config.py" \
    --base "/home/xuefeiz2/models/Qwen3.8-27B-Coder390-EfficientThink-Opus5.5-GPT6Astra-Grok4.7-DSV4Pro-K3-SFT-RLOO-MTP-DFlash2/NVFP4/W4A4-W8A8/config.json" \
    --out "/home/xuefeiz2/deploy/sglang-coder390-1m-prod/model-1m/config.json" \
    --context-length 1048576 \
    --shadow-from "/home/xuefeiz2/models/Qwen3.8-27B-Coder390-EfficientThink-Opus5.5-GPT6Astra-Grok4.7-DSV4Pro-K3-SFT-RLOO-MTP-DFlash2/NVFP4/W4A4-W8A8"
exec python3 "$E2E_FRAMEWORK" --profile sglang-coder390-1m-prod "$@"
