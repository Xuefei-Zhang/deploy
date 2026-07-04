## LiteLLM Advanced Proxy — Prometheus Metrics 与 /dashboard（P1 可观测性）

## What to build

在 LiteLLM proxy 上启用 Prometheus metrics 暴露和内置管理 Dashboard。通过 `/metrics` 端点提供 Prometheus scrape 指标（请求计数、延迟、token 消耗），通过 `/dashboard` 端点提供 Web 管理面板查看花费总览和模型使用排行。

## Acceptance criteria

- [ ] 在 `litellm-proxy-config.yaml` 的 `litellm_settings` 中启用 `prometheus` 配置（独立端口 9604）
- [ ] `/metrics` 端点可被 Prometheus scrape，包含 litellm_model_request_count、latency、token 指标
- [ ] `/dashboard` 端点可访问，显示管理面板（花费、模型使用、key 管理）
- [ ] `/health` 和 `/health/model` 端点正常工作
- [ ] Prometheus metrics 不干扰 proxy 主端口的请求处理

## Blocked by

None - can start immediately (parallel with #1-#3)
