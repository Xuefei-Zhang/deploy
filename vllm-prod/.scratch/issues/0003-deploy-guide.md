## Parent

P0 — proxy-tool 统一代理管理器

## What to build

创建 `deploy-guide.sh` 自动化部署验证脚本，由 Main Claude Code Session 通过 tool call 触发，完成端到端验证。

### 核心问题

Claude Code 修改自己的代理链路，一旦断联就无法自救。deploy-guide.sh 必须保证：**即使链路断联，也能自动回滚到 cc-switch-proxy，主链路不断。**

### 执行流程

```
Main Claude Code Session
    │
    ├── 已完成 Issue #1-#2 (config + CLI)
    │
    └── 调用: bash ~/deploy/vllm-prod/deploy-guide.sh
              │
              ├── Path A: 部署脚本 (内部函数)
              │   1. proxy-tool switch litellm
              │   2. 开始监控 15721 → 9070 流量
              │   3. 轮询: 每 10s 检测一次, 最多 10 次 (~120s 含延迟)
              │   4a. 检测到 vLLM 有活跃请求 → 成功, 等待 Path B 结果
              │   4b. 10 次超时 → proxy-tool switch cc-switch (回滚) → 失败
              │   5. 收集诊断信息 → 写入 .scratch/diagnostics/
              │
              └── Path B: Claude Code Sub-Agent (并发启动)
                  1. 启动新的 Claude Code 进程
                  2. 环境变量: ANTHROPIC_BASE_URL=http://127.0.0.1:15721
                  3. 下发测试任务: "写一个 hello world C++ 程序并编译运行"
                  4. 超时: 3min
                  5. 完成/超时 → 捕获输出
                  │
              └── 汇总:
                  ├── Path A 成功 AND Path B 成功 → exit 0
                  ├── Path A 失败 → 已回滚 → exit 1 + 诊断
                  └── Path B 超时 → exit 1 + 日志
                  │
    └── 主 Session 拿到结果:
        ├── 成功 → Issue #3 通过, 继续 #4
        └── 失败 → 读取 .scratch/diagnostics/ → 分析修复 → 再次调用 deploy-guide.sh
```

### 监控逻辑

```bash
monitor_traffic() {
    local max_retries=10
    local check_interval=10  # 秒

    for (( i=0; i<max_retries; i++ )); do
        sleep $check_interval

        # 检测 vLLM 是否有新增请求
        local metrics=$(curl -sf http://localhost:9070/metrics 2>/dev/null)
        local running=$(echo "$metrics" | grep "vllm:num_requests_running" | tail -1 | awk '{print $2}')

        echo "  [monitor] 第 $((i+1))/$max_retries 次: running=$running"

        if [ -n "$running" ] && [ "$running" -gt 0 ] 2>/dev/null; then
            echo "  ✓ 检测到 vLLM 活跃请求，链路通畅"
            return 0
        fi

        local proxy_conns=$(ss -tn state established | grep ":15721" | wc -l)
        if [ "$proxy_conns" -gt 0 ]; then
            echo "  ✓ 检测到 15721 端口活跃连接 ($proxy_conns)"
        fi
    done

    echo "  ✗ 10 次检测均无流量，判定链路断联"
    return 1
}
```

### Sub-Agent 启动

```bash
launch_sub_agent() {
    local test_dir=$(mktemp -d)
    local timeout_seconds=180  # 3min

    ANTHROPIC_BASE_URL=http://127.0.0.1:15721 \
    ANTHROPIC_API_KEY=PROXY_MANAGED \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
        timeout $timeout_seconds claude \
            --print \
            "写一个 hello world C++ 程序到 $test_dir/hello.cpp，然后编译运行它，只输出编译和运行结果" \
            > "$test_dir/sub-agent-output.log" 2>&1 &

    local sub_pid=$!
    wait $sub_pid
    local exit_code=$?

    if [ -f "$test_dir/hello.cpp" ]; then
        echo "  ✓ 测试文件生成成功"
        return 0
    else
        echo "  ✗ 测试文件未生成 (exit code: $exit_code)"
        return 1
    fi
}
```

### 诊断信息收集

```json
{
  "timestamp": "2026-06-27T18:30:00+08:00",
  "path_a_result": "success|failure",
  "path_b_result": "success|timeout|failure",
  "proxy_mode_after": "litellm|cc-switch",
  "vllm_metrics_snippet": "...",
  "proxy_logs_last_100_lines": "...",
  "sub_agent_output_last_50_lines": "...",
  "litellm_config_valid": true,
  "error_details": "..."
}
```

### 设计要点

- deploy-guide.sh **最后必须回滚到 cc-switch-proxy**，保证主 Claude Code 链路不中断
- Sub-Agent 和部署脚本**并发运行**，Sub-Agent 本身就是流量来源
- 诊断信息写入 `.scratch/diagnostics/`，供主 Claude Code 读取分析
- 脚本返回标准 exit code (0=成功, 1=失败)

## Acceptance criteria

- [ ] deploy-guide.sh 存在且可执行
- [ ] Path A 能正确切换模式、监控流量、超时回滚
- [ ] Path B 能启动 Claude Code sub-agent 并捕获输出
- [ ] 链路通畅时: Path A 检测到流量, Path B 完成测试, 脚本返回 exit 0
- [ ] 链路断联时: Path A 10 次超时后回滚到 cc-switch, 脚本返回 exit 1 + 诊断
- [ ] Sub-Agent 3min 超时后自动 kill, 输出被捕获
- [ ] 诊断信息写入 .scratch/diagnostics/
- [ ] 主 Claude Code 能通过 bash tool call 捕获 exit code 和输出
- [ ] Claude Code 无需修改 settings.json 即可在两种模式下工作（回归验证）
- [ ] 切换模式后 curl 测试 `/v1/messages` 和 `/v1/chat/completions` 都返回有效响应

## Blocked by

- [ ] #2: 实现 proxy-tool CLI 核心逻辑
