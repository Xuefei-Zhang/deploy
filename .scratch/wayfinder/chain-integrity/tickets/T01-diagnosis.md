# T01: 诊断 Claude Code 本机 streaming 断流

> **状态**: 已完成
> **完成日期**: 2026-07-21
> **提交**: 791d554 + 3eb798c

## 症状

本地 Claude Code（Linux, loopback 127.0.0.1:15721）在执行 tool_use 任务时，约 50% 概率出现 streaming 静默终止：LLM 表示要调用工具，然后流结束，无错误信息。Mac 通过 Tailscale 连接同一链路不受影响。

## 诊断过程

### 1. 排除 Mac vs Linux 差异

Mac 通过 Tailscale TCP 连接到同一台机器的 proxy (15721) → vLLM (9070) 链路工作正常。问题仅出现在本地 loopback 路径。

### 2. 分析 SSE 事件流

直接通过 curl 测试 Anthropic API 流式请求，分析 SSE 事件：

```bash
curl -s -H "Authorization: Bearer sk-litellm-proxy" -H "Content-Type: application/json" \
  http://localhost:15721/v1/messages \
  -d '{"model":"claude-sonnet-4-0","max_tokens":50,"stream":true,...}' \
  | grep -oP '"type"\s*:\s*"[^"]*"' | sort | uniq -c
```

**使用 `openai/` 前缀时**：
- `message_start` 出现 **2 次**（重复）
- 根因：LiteLLM 收到 Anthropic API 格式的请求，通过 `openai/` 前缀路由到 vLLM 的 OpenAI 端点，然后将响应从 OpenAI 格式转换回 Anthropic 格式。这个转换过程中，LiteLLM 会自己生成一个 `message_start` 事件，而 vLLM 的响应中也可能包含 `message_start`，导致重复。

**使用 `anthropic/` 前缀时**：
- `message_start` 出现 **1 次**
- `anthropic/` 前缀让 LiteLLM 直连 vLLM 的 `/v1/messages` 端点（vLLM 0.21.0 原生支持 Anthropic Messages API），无格式转换层，无重复事件。

### 3. 根因确认

**根因**: LiteLLM 的 `openai/` 前缀触发了 OpenAI→Anthropic 格式转换，在 SSE 流中生成了重复的 `message_start` 事件。Anthropic SDK（Claude Code 使用）对重复的 `message_start` 处理不当，导致流静默终止。

**为什么 loopback 受影响而 Tailscale 不受影响**: Loopback TCP 的 chunk 边界和时序与 Tailscale 不同，导致重复 `message_start` 在 loopback 路径上更容易触发 SDK 的边界条件。

## 修复方案

将 LiteLLM proxy 配置中的 `model` 前缀从 `openai/` 改为 `anthropic/`，同时去掉 `api_base` 尾部的 `/v1`（因为 LiteLLM 的 anthropic handler 会自动 append `/v1/messages`）。

## 验证

- `message_start` 计数从 2 降为 1 ✅
- 全部 8 个测试通过（4 Anthropic + 4 OpenAI）✅
- 新增 `start_event_count` 断言防止回归 ✅
