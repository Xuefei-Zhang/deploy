## LiteLLM Advanced Proxy — 响应缓存（P2 高级特性）

## What to build

按需启用 LiteLLM 的响应缓存功能，对确定性请求（相同 model + params + input）在代理层缓存响应，减少重复 GPU 计算。存储后端用 Redis（可选）或 file-based。默认关闭，仅在 Phase 1-4 验证重复请求率后有明确收益时启用。

## Acceptance criteria

- [ ] 在 `litellm-proxy-config.yaml` 的 `litellm_settings` 中配置 `cache` 和 `cache_params`
- [ ] 相同请求第二次到达时直接返回缓存响应，不转发给后端
- [ ] 缓存 TTL、最大大小、过期策略正确工作
- [ ] 不同请求不受影响，缓存命中率可观测
- [ ] e2e 测试验证缓存命中时请求更快返回

## Blocked by

Issue #003-lite-advanced-proxy-logs-tracing.md (需要先观察重复请求率)
