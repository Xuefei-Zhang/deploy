# E2E 串行部署测试报告 — 2026-07-14

## 执行概要

| 指标 | 值 |
|------|------|
| 总 Profile 数 | 5 |
| 总测试数 | 33 |
| 通过率 | 33/33 (100%) |
| 总耗时 | ~20 分钟 |
| 生产恢复 | ✅ 正常恢复 (12:37:36) |

## Profile 详细结果

### 1. qwen35-9b-prod — ✅ PASS (72.8s)

| 测试 | 状态 | 耗时 |
|------|------|------|
| hardware_check | ✅ PASS | 4.0s |
| model-startup | ✅ PASS | 0.0s |
| basic-chat | ✅ PASS | 4.9s |
| multi-turn | ✅ PASS | 2.0s |
| streaming | ✅ PASS | 1.9s |
| tool-calling | ✅ PASS | 0.9s |
| offload | ✅ PASS | 7.0s |

**配置:** vLLM 0.21.0 + Qwen3.5-9B | GPU: 18GB | 端口: 9070

---

### 2. qwen25-14b-1m-prod — ✅ PASS (70.7s)

| 测试 | 状态 | 耗时 |
|------|------|------|
| hardware_check | ✅ PASS | 4.1s |
| model-startup | ✅ PASS | 0.0s |
| basic-chat | ✅ PASS | 1.0s |
| multi-turn | ✅ PASS | 0.1s |
| streaming | ✅ PASS | 0.3s |
| offload | ✅ PASS | 7.0s |

**配置:** vLLM 0.21.0 + Qwen2.5-14B-1M | GPU: ~28GB | 端口: 9070

---

### 3. qwopus-prod — ✅ PASS (135.8s) ⭐ 修复

| 测试 | 状态 | 耗时 |
|------|------|------|
| hardware_check | ✅ PASS | 9.3s |
| model-startup | ✅ PASS | 0.0s |
| proxy-health-check | ✅ PASS | 0.0s |
| basic-chat | ✅ PASS | 2.6s |
| multi-turn | ✅ PASS | 2.3s |
| streaming | ✅ PASS | 2.2s |
| tool-calling | ✅ PASS | 4.1s |
| proxy-basic-chat | ✅ PASS | 2.4s |
| proxy-multi-turn | ✅ PASS | 2.2s |
| proxy-streaming | ✅ PASS | 2.2s |
| proxy-tool-calling | ✅ PASS | 3.2s |
| offload | ✅ PASS | 13.0s |

**配置:** vLLM 0.21.0 + Qwopus3.6-27B-v2-FP8 | GPU: ~54GB | 端口: 9070
**Proxy:** LiteLLM (15721) ← 从 cc-switch 切换

> **修复前:** proxy-health-check 失败（无代理层运行）
> **修复后:** 10/10 测试通过，包括全部代理链路测试

---

### 4. vllm-prod — ✅ PASS (147.0s)

| 测试 | 状态 | 耗时 |
|------|------|------|
| hardware_check | ✅ PASS | 4.7s |
| model-startup | ✅ PASS | 0.0s |
| proxy-health-check | ✅ PASS | 0.0s |
| basic-chat | ✅ PASS | 10.8s |
| multi-turn | ✅ PASS | 3.9s |
| streaming | ✅ PASS | 4.2s |
| tool-calling | ✅ PASS | 1.6s |
| proxy-basic-chat | ✅ PASS | 10.1s |
| proxy-multi-turn | ✅ PASS | 2.9s |
| proxy-streaming | ✅ PASS | 4.6s |
| proxy-tool-calling | ✅ PASS | 1.7s |
| anthropic-basic | ✅ PASS | 4.3s |
| offload | ✅ PASS | 12.0s |

**配置:** vLLM 0.21.0 + Qwen3.6-27B-FP8 | GPU: ~54GB | 端口: 9070
**Proxy:** cc-switch (15721)
**Anthropic API:** 支持 (via cc-switch 转换)

---

### 5. qwen35b-prod — ✅ PASS (37.6s)

| 测试 | 状态 | 耗时 |
|------|------|------|
| hardware_check | ✅ PASS | 0.0s |
| model-startup | ✅ PASS | 0.0s |
| basic-chat | ✅ PASS | 1.7s |
| multi-turn | ✅ PASS | 0.7s |
| offload | ✅ PASS | 7.0s |

**配置:** llama-server + Qwen3.5-32B | GPU: ~30GB | 端口: 9070

---

## 已排除 Profile

| Profile | 原因 |
|---------|------|
| qwen35-9b-deepseek-prod | vLLM 0.21.0 不支持 Qwen3.5 架构权重格式 (`language_model.layers.*` vs `layers.*`) |
| nvfp4-prod | 独立测试计划，不在当前 E2E 范围内 |

---

## 变更摘要

### Git Commits (2026-07-14)

```
183efc2 Integrate CI workflow with serial E2E pipeline
8c93293 Switch qwopus proxy to LiteLLM and manage proxy lifecycle in E2E tests
3e5ce7a Remove qwen35-9b-deepseek-prod from test pipeline
2002d3a fix: rename test report
aa93747 docs: E2E serial pipeline test report
6e9cc25 feat: E2E serial deployment pipeline
```

### 关键改动

1. **Proxy 生命周期管理** — 测试框架现在管理代理启动/停止（不再依赖外部）
2. **qwopus 切换 LiteLLM** — 从 cc-switch 切换到 LiteLLM 代理层
3. **CI 工作流** — 替换为调用 `run-e2e-all.sh` 串行编排器
4. **排除 DeepSeek** — 移除架构不兼容的 profile

---

## 生成报告

每个 profile 的独立报告位于:
- `/tmp/e2e-reports/qwen35-9b-prod/report.md`
- `/tmp/e2e-reports/qwen25-14b-1m-prod/report.md`
- `/tmp/e2e-reports/qwopus-prod/report.md`
- `/tmp/e2e-reports/vllm-prod/report.md`
- `/tmp/e2e-reports/qwen35b-prod/report.md`

完整编排日志: `/tmp/e2e-orchestrator.log`
