## LiteLLM Advanced Proxy — Proxy Logs 与 /logs UI（P1 可观测性）

## What to build

启用 LiteLLM 的代理日志存储，记录每个请求的完整元数据（model、token 消耗、延迟、状态、调用者身份）。通过 `/logs` 端点提供 Web UI 查看日志，通过 `/spend` 端点查询 token 消耗统计。存储先用内存或 SQLite，零外部依赖。

## Acceptance criteria

- [ ] 在 `litellm-proxy-config.yaml` 的 `litellm_settings` 中设置 `store_api_calls: true`
- [ ] 配置日志存储后端（SQLite 或内存存储）
- [ ] 重启 proxy 后 `/logs` 端点可访问，显示请求日志 Web UI
- [ ] 日志包含 model、input_tokens、output_tokens、total_tokens、latency、status
- [ ] `/spend` 端点可查询 per-key 的 token 消耗统计
- [ ] 单 session 请求正常通过，无额外延迟

## Blocked by

None - can start immediately (parallel with #1, #2)
