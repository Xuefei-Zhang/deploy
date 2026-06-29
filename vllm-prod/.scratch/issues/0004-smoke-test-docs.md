## Parent

P0 — proxy-tool 统一代理管理器

## What to build

写一段自动化 smoke test 脚本验证两种模式都能用，更新 `~/deploy/vllm-prod/` 下的 README 记录用法。

### Smoke Test 脚本

创建一个简单脚本 `~/deploy/vllm-prod/smoke-test.sh`：

```bash
#!/bin/bash
# 在两种模式下各发一个请求，验证响应
for mode in litellm cc-switch; do
    proxy-tool switch $mode
    sleep 2
    response=$(curl -s http://localhost:15721/v1/messages \
      -H "Content-Type: application/json" \
      -H "x-api-key: PROXY_MANAGED" \
      -d '{"model":"claude-sonnet-4-6","messages":[{"role":"user","content":"say ok"}]}')
    if echo "$response" | grep -q "ok"; then
        echo "✓ $mode mode: OK"
    else
        echo "✗ $mode mode: FAIL"
        echo "$response"
    fi
done
```

### README 内容

更新 `~/deploy/vllm-prod/README.md`：
- proxy-tool 安装与用法
- 两种模式的差异对比
- 故障排查指南（journalctl 查日志等）

## Acceptance criteria

- [ ] `smoke-test.sh` 存在且可执行
- [ ] 自动化脚本在两种模式下各发一个请求并验证响应
- [ ] `~/deploy/vllm-prod/README.md` 更新，记录 proxy-tool 用法
- [ ] 文档说明两种模式的差异和使用场景

## Blocked by

- [ ] #3: 验证 LiteLLM 模式端到端工作
