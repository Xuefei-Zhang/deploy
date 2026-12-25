#!/usr/bin/env bash
# port9070-guard.sh — mutual exclusion for port 9070
#
# All 4 large-model deployments (nvfp4-prod, vllm-prod, qwopus-prod,
# qwen35b-prod) share port 9070. Only one may run at a time.
#
# Usage: source this file, then call guard_port9070 "$MY_ID"
#   where $MY_ID is a string identifying your deployment (e.g. "nvfp4-prod")
#
# guard_port9070 checks if ANY vllm / llama-server process is already
# listening on :9070. If yes, it prints who occupies it and exits 1.

guard_port9070() {
    local my_id="$1"
    if [ -z "$my_id" ]; then
        echo "FATAL: guard_port9070 called without ID"
        return 1
    fi

    # Is 9070 already occupied?
    local pid
    pid=$(ss -tlnp 2>/dev/null | grep ":9070 " | grep -oP 'pid=\K[0-9]+' | head -1)
    if [ -z "$pid" ]; then
        return 0  # port is free
    fi

    # Try to identify who is occupying it
    local cmdline
    cmdline=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || echo "unknown")

    # Check known deployment patterns — match model PATH, not served-model-name
    # (Qwopus also serves as Qwen3.6-27B-FP8, so check Qwopus first)
    if [[ "$cmdline" == *"/bin/basalt --config "* ]]; then
        echo "BLOCKED: port 9070 is occupied by Basalt (PID $pid)"
    elif echo "$cmdline" | grep -q "Qwen4-35B-A3B-NVFP4"; then
        echo "BLOCKED: port 9070 is occupied by sglang-qwen4-nvfp4-prod (PID $pid)"
    elif echo "$cmdline" | grep -q "Coder390-EfficientThink"; then
        echo "BLOCKED: port 9070 is occupied by sglang-coder390-mixed-prod (PID $pid)"
    elif echo "$cmdline" | grep -q "Qwopus"; then
        echo "BLOCKED: port 9070 is occupied by qwopus-prod (PID $pid)"
    elif echo "$cmdline" | grep -q "nvfp4-prod\|Qwen3.6-27B-NVFP4"; then
        echo "BLOCKED: port 9070 is occupied by nvfp4-prod (PID $pid)"
    elif echo "$cmdline" | grep -q "vllm-prod\|Qwen3.6-27B-FP8"; then
        echo "BLOCKED: port 9070 is occupied by vllm-prod (PID $pid)"
    elif echo "$cmdline" | grep -q "llama-server\|Qwen3.6-35B"; then
        echo "BLOCKED: port 9070 is occupied by qwen35b-prod (PID $pid)"
    else
        echo "BLOCKED: port 9070 is occupied by unknown process (PID $pid)"
        echo "  cmd: $(echo "$cmdline" | head -c 200)"
    fi
    echo "  To switch: stop the current model first, then start $my_id"
    return 1
}

guard_port() {
    # 通用端口互斥（用于 9070 之外的服务，例如 9075 的 RAG 嵌入 sidecar）。
    # 与 guard_port9070 的区别：不假设「同端口只有一个大模型」，
    # 只保证「这个端口上不会出现第二个监听者」。
    local my_port="${1:-}"
    local my_id="${2:-unknown}"
    if [ -z "$my_port" ]; then
        echo "FATAL: guard_port called without PORT"
        return 1
    fi

    local pid
    pid=$(ss -tlnp 2>/dev/null | grep ":${my_port} " | grep -oP 'pid=\K[0-9]+' | head -1)
    if [ -z "$pid" ]; then
        return 0  # port is free
    fi

    local cmdline
    cmdline=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | head -c 200 || echo "unknown")
    echo "BLOCKED: port ${my_port} is occupied (PID $pid) — cannot start $my_id"
    echo "  cmd: ${cmdline}"
    return 1
}
