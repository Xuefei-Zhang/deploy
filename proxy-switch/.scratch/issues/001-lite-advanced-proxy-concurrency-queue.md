## LiteLLM Advanced Proxy — 并发限制 + 请求队列（P0 核心）

## What to build

把 LiteLLM proxy 从纯转发升级为有并发缓冲的代理层。通过 `model_concurrency` 限制同时发给后端的请求数，超出部分进入 FIFO 队列等待，超时快速失败。这是解决多 Agent 并发时 GPU thrashing 的核心修复。

## Acceptance criteria

- [ ] 修改 `litellm-proxy-config.yaml` 添加 `litellm_settings` 区块，设置 `model_concurrency` 和 `queue_timeout`
- [ ] systemd 服务重启后 LiteLLM proxy 正常启动并监听 15721
- [ ] 5 个并发请求时，proxy 层平滑调度，不全部立即转发给后端
- [ ] 队列超时（5s）的请求返回 429 而非无限等待
- [ ] e2e-claude-test.sh 验证单 session 请求正常通过

## Blocked by

None - can start immediately
