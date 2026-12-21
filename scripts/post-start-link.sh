#!/usr/bin/env bash
# post-start-link.sh — 开机后置链：等模型**真正可用** → 对齐 agent 窗口 → 重新注册代理
#
# 为什么需要这个脚本
# ──────────────────
# 每次启动模型，CLI wrapper 都会在 wait_for_ready 之后做两件事：
#
#     set_desired_state "running"    → 触发 ctx_sync，6 个 agent 的上下文窗口
#                                      对齐到当前链路的窗口
#     register_litellm <port> true   → 用**当前后端**重新生成代理配置，
#                                      并端到端验证路由（身份 + 出词）
#
# 但**开机这条路径不走 CLI**。systemd 直接拉起 start.sh，而 start.sh 里
# 根本没有这两个调用。于是每次开机：
#
#   · 6 个 agent 的上下文窗口从来没被 sync 过（/tmp/ctx-sync-last.log 根本不存在）
#   · 代理继续用**上一次**写下的配置（实测 mtime 停在开机前一天）
#   · 代理里的 qwen3-embedding-8b → :9075，而 9075 开机根本不启动
#
# docs/deploy-lifecycle.md:223 早就写好了修法（ExecStartPost 调这两个），
# 但那是给旧的 coder390 profile 写的；开机默认换成 sglang-qwen4-nvfp4 时
# 没有迁移 → **在新链路上回归了**。
#
# 为什么是独立的 unit，而不是模型 unit 的 ExecStartPost
# ──────────────────────────────────────────────────
# ExecStartPost 要等 10–12 分钟的加载，会让模型 unit 一直停在
# `activating (start-post)` —— 那个状态下 ActiveEnterTimestamp 还没落，
# 而 watchdog 的 model_unit_loading() 正是拿这个时间戳算"加载了多久"。
# 拿不到时间戳 → watchdog 可能把一个**正在正常加载**的模型判成卡死并回收它
# → 无限重启循环。独立 unit 不碰模型 unit 的生命周期，零这种风险。
#
# 就绪判据：为什么不用"端口开了"
# ──────────────────────────────
# 2026-12-13 实测：端口 09:17:01 开了（Application startup complete），
# 但引擎随后卡在 freeze_gc 上 **105 秒**，期间所有真实请求挂死。
# 同一时刻 e2e 的就绪判据（只看 /v1/models 200）已经判"ready"，于是
# 4 个 agent 全部在这个窗口里测试失败，而且没有任何一层报出"服务是坏的"。
#
# 所以这里用两层判据：
#   1. SGLang 的 `The server is fired up and ready to roll!` —— 引擎自己
#      宣告"我真能干活了"，打在 freeze_gc **之后**（2026-12-13: 09:19:08）
#   2. 真的发一个 chat 请求，按「身份 + 出词」两层确认（AGENTS.md 的规矩）
#
# 用法：
#   post-start-link.sh                     # 自动认开机默认 profile
#   post-start-link.sh <profile-id>        # 指定 profile
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEPLOY_ROOT="$REPO_ROOT"
export DEPLOY_ROOT

LOG=/tmp/deploy-post-start.log
PORT_DEFAULT=9070
READY_TIMEOUT="${READY_TIMEOUT:-1500}"     # 冷启实测 ~720 s，留 2x 余量
MARKER_BUDGET="${MARKER_BUDGET:-900}"      # 等 'fired up' 标记的上限
POLL_INTERVAL=10

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

# ── 认 profile ───────────────────────────────────────────────────────────
PROFILE_ID="${1:-}"
if [[ -z "$PROFILE_ID" ]]; then
    PROFILE_ID=$(python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/deploy-lib')
from deploylib.models import boot_default_profile
print(boot_default_profile() or '')
" 2>/dev/null)
fi
if [[ -z "$PROFILE_ID" ]]; then
    log "FATAL: 认不出开机默认 profile（default.target.wants 里没有模型单元）"
    exit 1
fi

read -r PORT ENGINE SERVE_LOG <<<"$(python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/deploy-lib')
from deploylib.models import load_models, serve_log_path
m = load_models()
p = m.get('$PROFILE_ID') or {}
port = (p.get('network') or {}).get('port') or $PORT_DEFAULT
print(port, (p.get('engine') or {}).get('type') or 'unknown', serve_log_path(p, '$PROFILE_ID') or '')
" 2>/dev/null)"
PORT="${PORT:-$PORT_DEFAULT}"
log "profile=$PROFILE_ID port=$PORT serve_log=${SERVE_LOG:-<none>}"

# ── 就绪判据 1：引擎自己的「我真能干活了」标记 ───────────────────────────
# SGLang 打完这一行，说明 freeze_gc / 预热都结束了（实测打在 freeze_gc 之后）。
#
# 注意：这只是个**提示**，不是判据本身。它有界（MARKER_BUDGET），因为日志可能
# 已经被 logrotate 轮转过（serve.log 被截断，标记进了 .1.gz），这时等下去
# 是白等 —— 真正的判据是下面的数据路径探测。
wait_for_fired_up() {
    # Only SGLang emits this marker. Other engines go directly to the chat probe.
    [[ "$ENGINE" == "sglang" ]] || return 0
    [[ -z "$SERVE_LOG" || ! -f "$SERVE_LOG" ]] && return 0   # 没有日志的引擎跳过
    local deadline=$(( $(date +%s) + MARKER_BUDGET ))
    while (( $(date +%s) < deadline )); do
        if grep -aq "fired up and ready to roll" "$SERVE_LOG" 2>/dev/null; then
            log "就绪标记出现（fired up）"
            return 0
        fi
        sleep "$POLL_INTERVAL"
    done
    log "WARN: ${MARKER_BUDGET}s 内没等到 'fired up' 标记（日志可能被轮转过），改用数据路径判定"
    return 0
}

# ── 就绪判据 2：数据路径（真的出词） ───────────────────────────────────────
# 按 AGENTS.md 的两层判据跑 deploy-lib/verify_routing_check.py：
#   1. 身份：响应自报的 model == 请求的 model
#   2. 出词：content / reasoning_content / thinking_blocks / completion_tokens
#            任一非空 —— 即"后端真的生成了"
#
# 对**裸后端**来说第 1 层是空的：SGLang 会原样回显请求里的 model 名
# （请求 No-Such-Model 它就回 No-Such-Model），所以真正起判别作用的是第 2 层。
# 身份层在**代理层**才有意义 —— 那由 register_litellm 的 verify_routing 负责。
data_path_ok() {
    local model resp verdict
    model=$(curl -sf -m 10 "http://localhost:${PORT}/v1/models" 2>/dev/null | \
        python3 -c "import sys,json; d=json.load(sys.stdin); print((d.get('data') or [{}])[0].get('id',''))" 2>/dev/null) || true
    [[ -z "$model" ]] && return 1
    resp=$(curl -sf -m 60 \
        -H "Content-Type: application/json" \
        -d "{\"model\":\"${model}\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":16}" \
        "http://localhost:${PORT}/v1/chat/completions" 2>/dev/null) || true
    [[ -z "$resp" ]] && return 1
    verdict=$(printf '%s' "$resp" | EXPECTED_MODEL="$model" \
        python3 "${REPO_ROOT}/deploy-lib/verify_routing_check.py" 2>/dev/null) || verdict="PARSE_FAIL"
    [[ "$verdict" == "OK" ]] || { log "  数据路径判定: $verdict (model=$model)"; return 1; }
    return 0
}

wait_for_data_path() {
    local deadline=$(( $(date +%s) + READY_TIMEOUT ))
    local n=0
    while (( $(date +%s) < deadline )); do
        if data_path_ok; then
            log "数据路径就绪（第 $((++n)) 次探测）"
            return 0
        fi
        n=$((n+1))
        sleep "$POLL_INTERVAL"
    done
    log "FATAL: ${READY_TIMEOUT}s 内数据路径始终不通"
    return 1
}

# ── 主流程 ───────────────────────────────────────────────────────────────
wait_for_fired_up
if ! wait_for_data_path; then
    log "后置链放弃：后端不可用"
    exit 1
fi

# 1) 对齐 agent 上下文窗口（只在 非 running → running 的跳变上做）
# shellcheck source=/dev/null
source "${REPO_ROOT}/common/desired-state.sh"
set_desired_state "running"

# 2) 用当前后端重新生成代理配置 + 端到端验证路由
# shellcheck source=/dev/null
source "${REPO_ROOT}/deploy-lib/litellm-register.sh"

for attempt in 1 2 3; do
    if register_litellm "$PORT" true; then
        log "代理已重新注册并通过路由校验（第 $attempt 次）"
        exit 0
    fi
    log "代理注册/路由校验失败（第 $attempt 次），30s 后重试"
    sleep 30
done

log "FATAL: 代理注册连续 3 次失败"
exit 1
