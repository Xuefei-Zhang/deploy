#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# sglang-coder390-combined-prod/start.sh — 门禁参考（gate reference），非真启动
#
# 组合 profile「Coder390-27B(9070) + Embedding-8B(9075)」是**两个现成 CLI 的
# 叠加**，它自己没有独立的 serve 进程。真正的启动入口是同目录的
# `sglang_coder390_mixed_embed` wrapper（config.yaml 的 start_script 指向它）。
#
# 本 start.sh 只服务一件事：让 tests/test_config_registry.py 的
# serve_cmdline() 能反推出「本 profile 的判别进程」。组合 profile 相对
# sglang-coder390-mixed-prod 的**唯一区别**就是多了这个 8B 嵌入 sidecar，
# 所以它的 pgrep_pattern 锚定嵌入进程（--is-embedding --port 9075），
# 本文件里的 serve 段就写这个嵌入启动命令 —— pattern 与它逐字对应。
#
# 27B 主链（shared base）的 serve 命令不写进这里（否则 serve_cmdline 只会
# 返回第一个 serve 段，判别会被 27B 抢走）。它由 sglang-coder390-mixed-prod
# 负责，见那个 profile 的 start.sh。
#
# 显存账（262K 主链在跑时）：27B ≈ 73 GiB + 8B ≈ 19 GiB = 92 GiB 长驻。
# ──────────────────────────────────────────────────────────────
set -eu
source ~/deploy/common/port9070-guard.sh
source ~/.venv/bin/activate

echo "Starting combined profile: Qwen3.8-27B-Coder390 + Qwen3-Embedding-8B (91 GiB) ..."

guard_port 9075 "sglang-coder390-combined-prod" || exit 1

# 嵌入 sidecar 启动命令（组合 profile 的判别子）。
sglang serve \
  --model-path "/home/xuefeiz2/models/Qwen3-Embedding-8B" \
  --host 127.0.0.1 \
  --port 9075 \
  --tp-size 1 \
  --mem-fraction-static 0.9 \
  --context-length 32768 \
  --is-embedding \
  --max-total-tokens 8192 \
  --trust-remote-code \
  --served-model-name qwen3-embedding-8b \
  --disable-cuda-graph \
  --disable-flashinfer-autotune
