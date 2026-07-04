## LiteLLM Advanced Proxy — 速率限制（P0 核心）

## What to build

在 LiteLLM proxy 上加上 per-model 的速率限制，控制每秒/每分钟发送给后端的请求数，防止瞬时 burst 压垮后端。与 #1 并发限制配合，形成两层缓冲。

## Acceptance criteria

- [ ] 在 `litellm-proxy-config.yaml` 的 `litellm_settings` 中添加 `rate_limit` 配置（60rpm per model）
- [ ] 重启后 rate limit 生效，短时间内大量请求被平滑
- [ ] 超出速率限制的请求排队等待或返回 429
- [ ] 正常单 session 请求不受影响（60rpm 对个人开发足够）

## Blocked by

None - can start immediately (or parallel with #1)
