# Proxy-Tool — 统一代理管理器

**目标:** 用 LiteLLM 替换 cc-switch-proxy，同时保留一键切回原始模式的能力。通过自动化部署验证确保链路安全。

## 架构

```
Claude Code Main Session (settings.json, 固定 15721)
    │
    ├── 实现 Issue #1-#2 (config + CLI)
    │
    └── 调用 deploy-guide.sh (tool call, Issue #3)
              │
              ├── Path A: switch 到 LiteLLM → 监控流量 → 超时回滚 cc-switch
              └── Path B: Claude Code Sub-Agent (并发, 发请求触发流量)
              │
              └── 结果: 成功 → 继续 / 失败 → 分析诊断 → 修复 → 重试
```

## Issues (依赖顺序)

| # | Issue | 状态 | Blocked By |
|---|-------|------|------------|
| 1 | [创建 LiteLLM Proxy 配置文件](issues/0001-litellm-proxy-config.yaml) | TODO | None |
| 2 | [实现 proxy-tool CLI 核心逻辑](issues/0002-proxy-tool-cli.md) | TODO | #1 |
| 3 | [实现 deploy-guide 自动化部署验证](issues/0003-deploy-guide.md) | TODO | #2 |
| 4 | [Smoke test + 文档](issues/0004-smoke-test-docs.md) | TODO | #3 |

## 安全设计：自回归部署保护

**核心问题:** Claude Code 修改自己的代理链路，一旦断联就无法自救。

**解决方案:** deploy-guide.sh 是独立 bash 脚本，不依赖 Claude Code：
1. 并发启动部署 + Sub-Agent 发请求
2. 10 次流量检测（每次 10s）超时 → 自动回滚到 cc-switch-proxy
3. 诊断信息写入 `.scratch/diagnostics/` → 主 Claude Code 读取分析 → 修复 → 重试
4. 循环上限 10 次 → 超过后停止，等待人工介入

## 关键决策

| 决策 | 值 | 理由 |
|------|-----|------|
| 端口 | 固定 15721 | Claude Code 零配置改动 |
| 进程管理 | systemd user service | 开机自启 + 崩溃重启 |
| LiteLLM 数据库 | 不配 | 纯代理模式，秒级启动 |
| master_key | PROXY_MANAGED | 匹配 Claude Code settings.json |
| CLI 位置 | ~/deploy/vllm-prod/ | 与现有 cc-switch-proxy.py 同目录 |
| 部署验证 | deploy-guide.sh (独立 bash 脚本) | Claude Code 断联时仍能回滚 |
| 流量触发 | Claude Code Sub-Agent | 自动化，无需人工介入 |
| 回滚保证 | deploy-guide 结束前必须回滚到 cc-switch | 保证主链路不断 |

## 术语

- **cc-switch-proxy**: 现有 aiohttp 轻量代理，202 行 Python，只做 model name mapping + streaming passthrough
- **LiteLLM Proxy**: 全功能 LLM 网关，支持 200+ 模型、计费、缓存、fallback 等
- **proxy-tool**: CLI 工具，统一管理两种模式的 systemd service
- **deploy-guide.sh**: 自动化部署验证脚本，并发执行部署 + 子代理验证
- **vLLM**: 底层推理引擎，端口 9070，模型 Qwen3.6-27B-FP8
