#!/usr/bin/env bash
set -eu
source ~/deploy/common/port9070-guard.sh

source /home/xuefeiz2/3rd/basalt-upstream/.venv/bin/activate


echo "Starting Qwen4-35B-A3B-NVFP4..."

guard_port9070 "basalt-qwen4-nvfp4-prod" || exit 1
test -r "/home/xuefeiz2/models/jesdga-Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt" || { echo "Missing model: /home/xuefeiz2/models/jesdga-Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt" >&2; exit 1; }
cd "/home/xuefeiz2/3rd/basalt-upstream"
exec "/home/xuefeiz2/3rd/basalt-upstream/bin/basalt" serve --config "/home/xuefeiz2/deploy/basalt-qwen4-nvfp4-prod/basalt.json"
