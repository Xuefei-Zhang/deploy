# Wayfinder: 链路完整性 — 诊断 Claude Code 断流 + 建立双 API 测试体系

## Destination

为本机三层链路（Agent → LiteLLM:15721 → vLLM:9070）诊断并修复本机 Claude Code streaming 断流问题，同时建立完整的双 API（Anthropic + OpenAI）链路测试体系，覆盖 4 个 Agent，集成进 CI 拦截。

## Notes

- 两条线完全独立，各自一个 worktree，并行推进
- 线 A：诊断 + 修复（聚焦本机 Claude Code loopback 路径）
- 线 B：测试体系（在 e2e-streaming/ 下扩展）
- 不依赖 Mac 端信息
- 现有 e2e-streaming.py 需要先 code review
- 当前版本：vLLM 0.21.0, Qwen3.6-27B-FP8, LiteLLM proxy
- 4 个 Agent CLI：`claude -p`, `omp -p`, `grok -p`, `codex exec`
- CI workflow 已 `.disabled`，防止干扰

## Decisions so far

### T01 — 诊断 (2026-07-21)

- **根因**: `openai/` 前缀触发 LiteLLM OpenAI→Anthropic 格式转换，在 SSE 流中生成重复 `message_start` 事件，Anthropic SDK 处理不当导致流静默终止
- **为什么 loopback 受影响**: TCP chunk 边界和时序差异使重复事件更容易触发 SDK 边界条件
- **验证方法**: `grep -oP '"type"\s*:\s*"[^"]*"' | sort | uniq -c` 统计 SSE 事件类型

### T02 — 修复 (2026-07-21)

- **方案**: 将 `model` 前缀从 `openai/` 改为 `anthropic/`，`api_base` 去掉 `/v1` 尾部
- **约束**: `anthropic/` 前缀 + `api_base` 必须配对修改
- **验证**: `message_start` 从 2 次降为 1 次，全部 8 个测试通过
- **提交**: 791d554 (迁移) + 3eb798c (测试断言)

### T03 — Code Review (2026-07-20)

- **e2e-streaming.py 适合作为扩展基础**: httpx + SSE 解析 + TestResult 模式成熟，Anthropic 测试可直接迁移
- **urllib 不迁移**: `test-cloudcode-simulation.py` 的测试场景有价值（conversation chain, keepalive），但实现留在原处不动；新代码统一用 httpx
- **SSE 解析合并**: 新建 `sse.py` 共享模块，`parse_anthropic_sse()` + `parse_openai_sse()` 对称实现
- **职责边界**: `model-deploy/e2e-test.py` 管部署生命周期（启动→测试→offload），`e2e-streaming/` 管链路完整性（假设服务已运行），互不修改

### T04 — OpenAI API 测试 (2026-07-20)

- **对称结构**: `test_openai.py` 与 `test_anthropic.py` 镜像（basic_stream, long_stream, tool_call, multi_turn）
- **配置外化**: 所有端口、密钥、模型名从 `config.py` 读取，支持环境变量覆盖
- **统一 TestResult**: 所有测试函数返回 `TestResult(name, passed, duration, error, details)`

### T05 — 多 Agent 测试 (2026-07-20)

- **子进程模式**: 沿用 `sub_agent_test.py` 的 `subprocess.run` + 环境变量注入模式
- **3 种 prompt**: standard（精确匹配）、tool_use（工具调用）、long_task（长度验证）
- **独立超时**: Agent 测试 300s 超时（API 测试 120s）
- **CLI 缺失容错**: `FileNotFoundError` → 标记为 error 而非 crash

### T06 — 场景测试 (2026-07-20)

- **多轮短任务**: 10 轮对话，验证上下文保持（Anthropic + OpenAI 对称）
- **长任务边界**: 4096/8192/16384 token 三级测试
- **tool_use 循环**: 5+ 轮 calculator 工具调用，含真实计算结果回传

### T07 — CI 集成 (2026-07-20)

- **新 workflow**: `.github/workflows/chain-test.yml`，不修改已有 `.disabled` 文件
- **轻量级**: 假设服务已运行，只装 httpx 一个依赖
- **默认跑 API 测试**: `--all` 才包含 agents（超时风险）
- **目录重命名**: `e2e-streaming/` → `e2e_streaming/`（Python 包兼容），原路径留 compat shim

## Not yet specified

- CI workflow 是否需要拆分或合并现有 e2e-test.yml 和 proxy-ci.yml（当前三者的触发路径有重叠但不冲突）

## Out of scope

- Mac 端 Claude Code 的任何诊断或配置
- vLLM 软件升级
- 新增模型部署
- 直连 vLLM 的测试（已有 e2e-test.py 覆盖）
- Grok/Codex 的云端 API 路径

## Ticket 阻塞关系

```
线 A:  [T01 诊断] ──▶ [T02 修复]

线 B:  [T03 code review] ──┬──▶ [T04 OpenAI API 测试]
                            ├──▶ [T05 多 Agent 测试]
                            └──▶ [T06 多轮+长任务]
                                       │
                            [T04,T05,T06] ──▶ [T07 CI 集成]
```
