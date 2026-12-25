#!/usr/bin/env bash
set -eu
source ~/deploy/common/port9070-guard.sh

source /home/xuefeiz2/3rd/basalt-upstream/.venv/bin/activate


# Basalt's native stdout has no timestamps. Preserve the append-only log while
# adding a timestamp envelope so boot profiling can correlate one load window
# with the systemd start that produced it.
_BASALT_LOG="/home/xuefeiz2/deploy/logs/basalt-qwen4-nvfp4/serve.log"
mkdir -p "$(dirname "$_BASALT_LOG")"
exec > >(while IFS= read -r _line; do
  printf '[%(%Y-%m-%d %H:%M:%S)T] %s\n' -1 "$_line"
done >> "$_BASALT_LOG")
exec 2>&1
echo "Starting Qwen4-35B-A3B-NVFP4..."

guard_port9070 "basalt-qwen4-nvfp4-prod" || exit 1
test -r "/home/xuefeiz2/models/jesdga-Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt" || { echo "Missing model: /home/xuefeiz2/models/jesdga-Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt" >&2; exit 1; }
cd "/home/xuefeiz2/3rd/basalt-upstream"
exec "/home/xuefeiz2/3rd/basalt-upstream/bin/basalt" serve --config "/home/xuefeiz2/deploy/basalt-qwen4-nvfp4-prod/basalt.json"
