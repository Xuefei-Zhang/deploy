# E2E Agent 测试问题记录
# 生成时间: 2026-07-02

## 环境状态

| 组件 | 端口 | 状态 | 说明 |
|------|------|------|------|
| LiteLLM | 15721 | ✅ 运行中 | Anthropic + OpenAI 双协议 |
| llama-server (Qwen3.6-35B-A3B-GGUF) | 9070 | ✅ 运行中 | 仅支持 reasoning_content，不支持 content |

## 问题汇总

### 问题 1: OH-My-PI (omp) 源码丢失 ❌

- `~/3rd/oh-my-pi` 不存在
- `~/3rd/pi-mono` 不存在
- `~/3rd/oh-my-pi/packages/coding-agent/dist/omp` 无法找到
- **结论**: 无法测试，需要重新安装源码

### 问题 2: llama-server 的 content 字段为空 🟡

- llama-server 的 response 中只有 `reasoning_content`，`content` 始终为空字符串
- Anthropic 端点返回 `content: []`
- OpenAI 端点返回 `content: ""`
- **影响**: 需要验证 Anthropic 端点返回 `content: []` 是否会导致 Agent 解析失败
- **注意**: llama-server 的 OpenAI 端点返回 `reasoning_content` 有值，Anthropic 端点映射丢失了 reasoning 内容

### 问题 3: opencode 的 anthropic/ 模型在 LiteLLM 上 404 🟡

- opencode `anthropic/claude-opus-4-8` → LiteLLM 返回 404
- opencode `local/Qwen3.6-27B-FP8` → 成功
- 原因: LiteLLM 的 Anthropic 端点不识别 `anthropic/` 前缀的模型名映射
- **影响**: opencode 只能使用 OpenAI 兼容的模型名（如 `local/`、`openai/`）

## 待验证的 API 模式

| API 类型 | 预期行为 | 状态 |
|----------|----------|------|
| 基础 chat | Anthropic 返回 content，OpenAI 返回 content | ✅/🟡 |
| reasoning | Anthropic 返回 thinking，OpenAI 返回 reasoning_content | 🟡 content 为空 |
| system prompt | 两边都应支持 | ✅/🟡 |
| tool call | Anthropic beta，OpenAI tools | ✅/🟡 |
| streaming | 两边都应支持 | 待测 |
| function call | OpenAI functions (deprecated) | 待测 |
