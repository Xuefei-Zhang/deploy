# E2E Pipeline 测试报告 — 2026-07-14 13:43

## 执行概要

| 指标 | 值 |
|------|------|
| 总 Profile 数 | 1/5 |
| 总测试数 | 4/5 |
| 通过率 | 4/4 (streaming FAIL) |
| 总耗时 | 54.4s |
| 生产恢复 | ❌ 失败 (d-bus error) |

## Profile 详细结果

### qwen35-9b-prod — ❌ FAIL (54.4s)

| 测试 | 状态 | 耗时 |
|------|------|------|
| hardware_check | ✅ PASS | 4.5s |
| model-startup | ✅ PASS | 32s |
| basic-chat | ✅ PASS | 3.6s |
| multi-turn | ✅ PASS | 2.0s |
| streaming | ❌ FAIL | 2.2s |
| tool-calling | ✅ PASS | 0.9s |
| offload | ✅ PASS | 7.0s |

**失败原因:** streaming 测试报 `Response was empty`
**配置:** vLLM 0.21.0 + Qwen3.5-9B | GPU: 18GB | 端口: 9070

### 未执行的 Profile

| Profile | 原因 |
|---------|------|
| qwen25-14b-1m-prod | 编排器在 qwen35-9b 处 fail-fast 后终止 |
| qwopus-prod | 同上 |
| vllm-prod | 同上 |
| qwen35b-prod | 同上 |

## 问题

1. **Streaming 测试失败** — 模型返回空响应，需要排查是 vLLM bug 还是测试框架问题
2. **生产恢复失败** — `systemctl --user start vllm-fp8` 报 `Failed to connect to bus: No medium found`，d-bus session 丢失
3. **备选排除** — qwen35-9b-deepseek-prod 已在之前的 commit 中被排除（vLLM 0.21.0 架构不兼容）

## 数据来源

完整 JSON 报告: `/tmp/e2e-reports/qwen35-9b-prod/report.json`
编排器日志: `/tmp/e2e-orchestrator.log`
