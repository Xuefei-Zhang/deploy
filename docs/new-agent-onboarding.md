# New Agent Onboarding Guide — 本地 LLM Proxy 配置说明

> 把这个文件的内容（或链接）给任何新 Agent 看，它就能理解本机的 LLM 代理链路并配置自身。

---

## TL;DR — 一句话

```
Proxy: http://<machine-ip>:15721
API Key: sk-litellm-proxy
Model: claude-sonnet-4-6 (自动映射到后端实际模型)
```

### 一键配置（本机 Claude Code）

如果要在这个仓库里启动 Claude Code，把以下写到 `~/deploy/.claude/settings.local.json`（覆盖已存在的文件），新会话就自动走本机 LiteLLM，跳过所有本地 API key 校验：

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:15721",
    "ANTHROPIC_AUTH_TOKEN": "sk-litellm-proxy"
  }
}
```

**为什么这么重要**：LiteLLM proxy 在收到未识别的 token 时会 fallback 到 Prisma DB 查询。本机部署未配置数据库 (`store_api_calls: false` 已关写库，但读库路径默认仍存在)，未识别 token → `№0 connected db` → 4/0/0。所以必须保证从本地发出的请求把 `sk-litellm-proxy` 作为 Bearer / `x-api-key` 发到 proxy。

---

## 1. 架构概览

```
你的 Agent
    │
    ├── http://127.0.0.1:15721   (本机)
    ├── http://<tailscale-ip>:15721  (远程)
    │
    ▼
┌─────────────────────────────────────┐
│         LiteLLM Proxy (15721)       │
│                                     │
│  模型名映射:                         │
│    claude-sonnet-4-6  ──► 后端模型   │
│    claude-opus-4-8    ──► 后端模型   │
│    claude-haiku-4-5   ──► 后端模型   │
│    fast               ──► 后端模型   │
│    Qwen3.6-27B-FP8    ──► 后端模型   │
│                                     │
│  认证: master_key = sk-litellm-proxy│
└────────────────┬────────────────────┘
                 │
                 ▼
┌─────────────────────────────────────┐
│   Backend Model (端口 9070)          │
│                                      │
│  实际运行的模型（以下之一）：          │
│  - Qwen3.6-27B-FP8                  │
│  - Qwen3.6-35B-A3B-GGUF             │
│  - Qwopus3.6-27B-v2-FP8             │
│  - Qwen3.5-9B                       │
│  - 等                               │
│                                      │
│  引擎: vLLM 0.21.0 / llama-server    │
└──────────────────────────────────────┘
```

## 2. 连接方式

### OpenAI SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:15721/v1",   # 本机
    # base_url="http://<tailscale-ip>:15721/v1",  # 远程
    api_key="sk-litellm-proxy",
)

response = client.chat.completions.create(
    model="claude-sonnet-4-6",  # 使用别名，自动映射到后端模型
    messages=[{"role": "user", "content": "Hello"}],
    max_tokens=100,
)
```

### Anthropic SDK

```python
from anthropic import Anthropic

client = Anthropic(
    base_url="http://127.0.0.1:15721",      # NOT /v1 for Anthropic SDK
    api_key="sk-litellm-proxy",
)

response = client.messages.create(
    model="claude-sonnet-4-6",
    messages=[{"role": "user", "content": "Hello"}],
    max_tokens=100,
)
```

### Raw HTTP (OpenAI)

```bash
curl http://127.0.0.1:15721/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-litellm-proxy" \
  -d '{
    "model": "claude-sonnet-4-6",
    "messages": [{"role": "user", "content": "Hello"}],
    "max_tokens": 100
  }'
```

### Raw HTTP (Anthropic)

```bash
curl http://127.0.0.1:15721/v1/messages \
  -H "Content-Type: application/json" \
  -H "x-api-key: sk-litellm-proxy" \
  -H "anthropic-version: 2023-06-01" \
  -d '{
    "model": "claude-sonnet-4-6",
    "messages": [{"role": "user", "content": "Hello"}],
    "max_tokens": 100
  }'
```

## 3. API Key

| 用途 | Key | 说明 |
|------|-----|------|
| **所有 Agent 连接 Proxy** | `sk-litellm-proxy` | 本机 + 远程所有 Agent 共用此 key |
| Proxy 连 Backend | `sk-vllm-local` | **Agent 不需要关心这个** |

认证方式：
- OpenAI 格式：`Authorization: Bearer sk-litellm-proxy`
- Anthropic 格式：`x-api-key: sk-litellm-proxy`

## 4. 可用模型名

### 推荐使用别名（自动映射到当前后端模型）

| 别名 | 适用于 |
|------|--------|
| `claude-sonnet-4-6` | 通用对话 |
| `claude-opus-4-8` | 复杂推理 |
| `claude-haiku-4-5` | 快速响应 |
| `fast` | 测试用 |

### 也可直接写后端模型名

```
curl http://127.0.0.1:15721/v1/chat/completions \
  -H "Authorization: Bearer sk-litellm-proxy" \
  -d '{"model": "Qwen3.6-27B-FP8", "messages": [{"role": "user", "content": "hi"}]}'
```

### 获取当前可用模型列表

```bash
curl -s http://127.0.0.1:15721/v1/models \
  -H "Authorization: Bearer sk-litellm-proxy"
```

## 5. 后端模型自动检测

后端模型是**动态的**——同一时间只有**一个**模型在端口 9070 上运行。
可以订阅后端实际模型名：

```bash
# 通过 proxy 获取（推荐）
curl -s http://127.0.0.1:15721/v1/models \
  -H "Authorization: Bearer sk-litellm-proxy" \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print([m['id'] for m in d['data']])"

# 或直接查后端
curl -s http://localhost:9070/v1/models | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['data'][0]['id'])"
```

## 6. 各模型部署目录

模型通过各子目录下的 `start.sh` 启动，使用 `port9070-guard.sh` 保证互斥：

| 部署 | 引擎 | 启动脚本 |
|------|------|---------|
| `~/deploy/vllm-prod/` | vLLM | `bash start.sh` |
| `~/deploy/qwen35b-prod/` | llama.cpp | `bash start.sh` |
| `~/deploy/qwopus-prod/` | vLLM | `bash start.sh` |
| `~/deploy/qwen35-9b-prod/` | vLLM | `bash start.sh` |
| `~/deploy/qwen35-9b-deepseek-prod/` | vLLM | `bash start.sh` |
| `~/deploy/qwen25-14b-1m-prod/` | vLLM | `bash start.sh` |

## 7. 代理模式切换

```bash
proxy-tool switch litellm      # 切换到 LiteLLM（当前默认）
proxy-tool switch cc-switch    # 切换到 cc-switch（轻量备用）
proxy-tool status              # 查看当前模式
```

切换后所有 Agent 配置**无需改动**——它们都连同一个端口 15721。

## 8. 故障排查

```bash
# 检查 proxy 是否在运行
curl -s -w '\nHTTP:%{http_code}' http://localhost:15721/v1/models \
  -H "Authorization: Bearer sk-litellm-proxy"

# 检查后端模型
curl -s http://localhost:9070/v1/models

# 查看 proxy 日志
proxy-tool logs 50

# 检查 GPU 状态
nvidia-smi

# 检查端口
ss -tlnp | grep -E ':9070|:15721'
```

## 9. 流式（SSE）支持

```python
# OpenAI 流式
response = client.chat.completions.create(
    model="claude-sonnet-4-6",
    messages=[{"role": "user", "content": "Hello"}],
    stream=True,
)
for chunk in response:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")

# Anthropic 流式
with client.messages.stream(
    model="claude-sonnet-4-6",
    messages=[{"role": "user", "content": "Hello"}],
    max_tokens=100,
) as stream:
    for text in stream.text_stream:
        print(text, end="")
```

## 10. Tool Calling / Function Calling

```python
response = client.chat.completions.create(
    model="claude-sonnet-4-6",
    messages=[{"role": "user", "content": "What's the weather in Beijing?"}],
    tools=[{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get weather for a city",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string"}
                },
                "required": ["city"]
            }
        }
    }],
)
if response.choices[0].message.tool_calls:
    # 模型请求调用 tool
    pass
```

---

> **最后更新**: 2026-07-04
> **如果发现文档过时**：运行 `proxy-tool status` 查看当前模式，`curl localhost:9070/v1/models` 查看实际后端模型。

---

## 11. 已知问题 (vLLM 0.21.0 兼容性)

以下模型因 vLLM 0.21.0 本身的 bug 无法启动，需要上游修复或打补丁：

### Qwen3.5-9B-DeepSeek-V4-Flash (`qwen35-9b-deepseek-prod/`)

```
RuntimeError: shape '[40960, -1, 2, 16, 16]' is invalid for input of size 48168960
  at vllm/model_executor/models/qwen3_vl.py:371
```

**根因**: DeepSeek V4 Flash 蒸馏版的 vision encoder 有不同维度，vLLM 0.21.0 的 Qwen3-VL 实现假设了特定的 patch size / temporal patch size 组合。

**待办**: 需要 vLLM 上游 patch 修复 `qwen3_vl.py` 中的 tensor reshape 逻辑。

### Qwen2.5-14B-Instruct-1M (`qwen25-14b-1m-prod/`)

```
TypeError: TritonAttentionImpl.__init__() got an unexpected keyword argument 'layer_idx'
  at vllm/model_executor/layers/attention/attention.py
```

**根因**: Qwen2.5 模型使用 `TritonAttentionImpl` 注意力实现，但该实现类不支持 `layer_idx` 参数。vLLM 0.21.0 对 Qwen2 架构的 attention layer 初始化假设了所有注意力实现都接受 `layer_idx`。

**待办**: 需要 vLLM 上游修复或自定义 attention 层补丁。

### 已确认正常工作的模型

| 模型 | 状态 |
|------|------|
| Qwen3.6-27B-FP8 (`vllm-prod/`) | ✅ E2E 全通过 |
| Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf (`qwen35b-prod/`) | ✅ E2E 全通过 |
| Qwen3.5-9B (`qwen35-9b-prod/`) | ✅ E2E 全通过 |
| Qwopus3.6-27B-v2-FP8 (`qwopus-prod/`) | ✅ E2E 全通过 |
| NVFP4 (`nvfp4-prod/`) | 暂未测试 |
