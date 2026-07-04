## LiteLLM Advanced Proxy — E2E 测试 + 文档更新（收尾）

## What to build

更新端到端测试脚本 `e2e-claude-test.sh`，覆盖 LiteLLM Advanced proxy 的验证场景。更新 `proxy-ops-guide.html` 和 `proxy-switch/CLAUDE.md` 文档，记录 LiteLLM Advanced 的配置说明、使用方法和性能对比数据。

## Acceptance criteria

- [ ] `e2e-claude-test.sh` 添加 LiteLLM Advanced proxy 切换和验证流程
- [ ] 测试验证：并发限制生效、日志记录正常、metrics 端点可用
- [ ] `proxy-ops-guide.html` 更新 LiteLLM Advanced 章节，包含配置说明和操作命令
- [ ] `proxy-switch/CLAUDE.md` 更新，记录 LiteLLM Advanced 的配置要点和故障排除
- [ ] 所有 issue #1-#5 的功能点都通过 e2e 测试覆盖
- [ ] 性能对比数据记录（单 session vs 多 session 的 token/s 对比）

## Blocked by

- Issue #001-lite-advanced-proxy-concurrency-queue.md
- Issue #002-lite-advanced-proxy-rate-limit.md
- Issue #003-lite-advanced-proxy-logs-tracing.md
- Issue #004-lite-advanced-proxy-prometheus-dashboard.md
- Issue #005-lite-advanced-proxy-response-cache.md (如果启用)
