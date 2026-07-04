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
    ├── 已完成 Issue #1 (config + CLI)
    │
    └── 调用: bash ~/deploy/vllm-prod/deploy-guide.sh
              │
              ├── Path A: 部署脚本 (内部函数)
              │   1. proxy-tool switch litellm
              │   2. 监控 15721 → 9070 流量
              │   3. 每 10s 检测一次, 最多 10 次 (~120s)
              │   4a. 检测到 vLLM 活跃请求 → 成功
              │   4b. 10 次超时 → proxy-tool switch cc-switch (回滚) → 失败
              │   5. 诊断信息 → .scratch/diagnostics/
              │
              └── Path B: Claude Code Sub-Agent (并发启动)
                  1. 新 Claude Code 进程
                  2. ANTHROPIC_BASE_URL=http://127.0.0.1:15721
                  3. 测试任务: "写一个 hello world C++ 程序并编译运行"
                  4. 超时: 3min
                  │
              └── 汇总:
                  ├── Path A 成功 AND Path B 成功 → exit 0
                  └── 否则 → 已回滚 → exit 1 + 诊断
```

### 监控逻辑

每 10s 检测一次 vLLM metrics：
- 检查 `vllm:num_requests_running` > 0
- 检查 15721 端口 ESTABLISHED 连接数
- 10 次超时 → 判定断联 → 回滚

### Sub-Agent 启动

```bash
ANTHROPIC_BASE_URL=http://127.0.0.1:15721 \
ANTHROPIC_API_KEY=PROXY_MANAGED \
CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    timeout 180 claude --print \
        "写一个 hello world C++ 程序到 $test_dir/hello.cpp，然后编译运行" \
        > $test_dir/output.log 2>&1 &
```

### 设计要点

- deploy-guide.sh **最后必须回滚到 cc-switch-proxy**，保证主链路不中断
- Sub-Agent 和部署脚本**并发运行**，Sub-Agent 是流量来源
- 诊断信息写入 `.scratch/diagnostics/`
- 标准 exit code (0=成功, 1=失败)

## Acceptance criteria

- [ ] deploy-guide.sh 存在且可执行
- [ ] Path A 能正确切换模式、监控流量、超时回滚
- [ ] Path B 能启动 Claude Code sub-agent 并捕获输出
- [ ] 链路通畅: Path A 检测到流量, Path B 完成测试, exit 0
- [ ] 链路断联: Path A 10 次超时后回滚, exit 1 + 诊断
- [ ] Sub-Agent 3min 超时后自动 kill, 输出被捕获
- [ ] 诊断信息写入 .scratch/diagnostics/
- [ ] 主 Claude Code 能捕获 exit code 和输出

## Blocked by

- [ ] #1: 实现 LiteLLM Proxy 配置 + proxy-tool CLI
