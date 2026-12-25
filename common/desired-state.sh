#!/usr/bin/env bash
# desired-state.sh — Shared state management for deploy topology
#
# Source this from CLI scripts to signal the watchdog about
# intentional stops vs. unexpected crashes.
#
# Usage:
#   source ~/deploy/common/desired-state.sh
#   set_desired_state "stopped"    # before intentional stop
#   set_desired_state "running"    # after successful start
#   set_desired_state "offloaded"  # after offload (GPU freed)
#
# 副作用（2026-10-20 起）：`set_desired_state running` 是"引擎已经起来了"的
# 唯一信号 —— 每个 CLI wrapper 都在 wait_for_ready 之后调它。所以 agent 侧的
# 上下文窗口就在这里对齐到**当前这条链路**：切到哪条链路，6 个 agent 的配置
# 就跟到哪条链路的窗口，不需要人再记得去敲 `deploy ctx sync`。
#
#   策略来源：model-deploy/models/<profile>.yaml 的 context_length/max_model_len
#             （能力）+ agent_ctx_cap（策略，可省）
#   实测优先：引擎活着时以 GET /v1/models 的 max_model_len 为准
#   失败不致命：模型已经起来了，配置没对齐只是"窗口可能越界"，不该阻断启动

DESIRED_STATE_FILE="${DESIRED_STATE_FILE:-/tmp/.deploy-desired-state}"

# 链路刚起来时对齐 agent 窗口。DEPLOY_CTX_SYNC=0 可关。
sync_agent_windows() {
    local py="${DEPLOY_ROOT:-$HOME/deploy}/model-deploy/ctx_sync.py"
    local log="${CTX_SYNC_LOG:-/tmp/ctx-sync-last.log}"
    [[ "${DEPLOY_CTX_SYNC:-1}" == "0" ]] && return 0
    # CI 里起的往往是测试链路（小窗口/一次性模型），不该把用户的 agent 配置文件
    # 改成测试值后就不管了。显式开关，不做魔法。
    [[ -n "${CI:-}" ]] && return 0
    [[ -f "$py" ]] || return 0
    command -v python3 >/dev/null 2>&1 || return 0

    if timeout 90 python3 "$py" --auto --yes >"$log" 2>&1; then
        local n
        n=$(grep -c "已改:" "$log" 2>/dev/null || true)
        echo "  agent 窗口 : 已对齐到当前链路（${n:-0} 条改动，详见 $log）"
    else
        echo "  agent 窗口 : 未对齐（$log）——不影响模型启动"
    fi
    return 0
}

set_desired_state() {
    local prev=""
    [[ -f "$DESIRED_STATE_FILE" ]] && prev=$(cat "$DESIRED_STATE_FILE" 2>/dev/null || true)
    echo "$1" > "$DESIRED_STATE_FILE" 2>/dev/null || true
    # 只在"非 running → running"这个跳变上做，避免重复启动/轮询重复写配置
    if [[ "$1" == "running" && "$prev" != "running" ]]; then
        sync_agent_windows
    fi
}

get_desired_state() {
    if [[ -f "$DESIRED_STATE_FILE" ]]; then
        cat "$DESIRED_STATE_FILE"
    else
        echo "running"
    fi
}
