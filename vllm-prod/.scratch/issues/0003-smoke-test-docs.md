## Parent

P0 — proxy-tool 统一代理管理器

## What to build

编写回归测试脚本，验证两种模式都能稳定工作，并更新文档。

### Smoke Test 脚本

文件: `~/deploy/vllm-prod/smoke-test.sh`

在两种模式下各发一个请求，验证响应：

```bash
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
    fi
done
```

### README 更新

更新 `~/deploy/vllm-prod/README.md`：
- proxy-tool 安装与用法
- 两种模式的差异对比
- 故障排查指南（journalctl 查日志等）

## Acceptance criteria

- [ ] smoke-test.sh 存在且可执行
- [ ] 两种模式下各发一个请求并验证响应通过
- [ ] README.md 更新，记录 proxy-tool 用法
- [ ] 文档说明两种模式的差异和使用场景

## Blocked by

- [ ] #2: deploy-guide 自动化部署验证
