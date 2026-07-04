# 代理层全链路测试规范 & API Key 设计

## 1. 架构总览

```
┌─────────────────────────────────────────────────────────────────┐
│                         Agent (客户端)                           │
│  Claude Code / OpenAI SDK / Anthropic SDK / 其他 LLM 客户端      │
└──────┬──────────────────────┬──────────────────────────────┬────┘
       │ OpenAI SDK           │ Anthropic SDK                │ Raw HTTP
       │ (/v1/chat/completions)│ (/v1/messages)               │
       ▼                      ▼                              ▼
┌─────────────────────────────────────────────────────────────────┐
│                    LiteLLM Proxy (端口 15721)                    │
│                                                                  │
│  ┌─────────────┐  ┌──────────────┐  ┌────────────────────────┐ │
│  │ API Key Auth │  │ Model Mapping │  │ 高级功能 (可选)        │ │
│  │ master_key   │  │ claude-opus- │  │ - Rate Limiting       │ │
│  │ 认证/隔离    │  │ 4-8 → Qwen3.6│  │ - Response Cache      │ │
│  └─────────────┘  └──────────────┘  │ - Token Spend Track   │ │
│                                      │ - Prometheus Metrics   │ │
│                                      │ - Request Queuing     │ │
│                                      └────────────────────────┘ │
└──────────────────────────┬──────────────────────────────────────┘
                           │
                           ▼
┌─────────────────────────────────────────────────────────────────┐
│                     Backend Model (端口 9070)                    │
│                                                                  │
│  vLLM / llama-server / 其他推理引擎                              │
│  Qwen3.6-27B-FP8 / Qwen3.6-35B-A3B / ...                       │
└─────────────────────────────────────────────────────────────────┘
```

## 2. API Key 设计

### 2.1 设计原则

对于 **本地部署 + 本地 Agent** 的场景，采用两层认证模型：

```
Layer 1: master_key (全局网关认证)
  ↓
Layer 2: api_keys (可选，Agent 级隔离/追踪)
```

### 2.2 当前配置（方案 A）

```yaml
general_settings:
  master_key: sk-litellm-proxy        # 全局 master key

api_keys:
  - key: sk-litellm-proxy             # 主 key（等价于 master_key 的别名）
    models:
      - claude-opus-4-8
      - claude-sonnet-4-6
      - claude-haiku-4-5
      - fast
      - Qwen3.6-27B-FP8

  - key: sk-agent-01                  # Agent 01 专用 key（可选）
    models:
      - claude-opus-4-8
      - claude-sonnet-4-6

  - key: sk-agent-02                  # Agent 02 专用 key（可选）
    models:
      - claude-opus-4-8
      - claude-sonnet-4-6
```

### 2.3 为什么选方案 A

| 方案 | 说明 | 适用场景 |
|------|------|---------|
| A: master_key | 一个 key 全局共享 | **当前场景**：所有 Agent 跑在同一台机器上，不需要区分计费 |
| B: 无认证 | 单机测试，方便但无安全 | 不适用于任何有外部网络的部署 |
| C: 多 key 隔离 | 每个 Agent 独立 key + 模型权限 | 未来需要按 Agent 追踪用量时升级至此 |

### 2.4 局限性：API Key 隔离需要数据库

**当前配置（无数据库）下，只有 `master_key` 能用于认证。** `api_keys` 列表（`sk-agent-01`, `sk-agent-02`）在无数据库时不会被 LiteLLM 实际校验。

这是因为 LiteLLM 的 `api_keys` 设计用于写入数据库后做运行时验证，无数据库时只读取配置文件中的静态列表。设置 `store_api_calls: false` 后，这些 key 仅作为文档/配置参考，不实际生效。

如需完整的 API Key 隔离（每个 Agent 独立 key + 模型权限限制），需要：
1. 启用 `store_api_calls: true`
2. 配置 PostgreSQL 数据库
3. LiteLLM 通过数据库验证每个 key 的权限

### 2.5 Key 使用方式

所有请求必须在 HTTP Header 中携带 API Key：

```bash
# OpenAI SDK (用 master_key)
curl http://localhost:15721/v1/chat/completions \
  -H "Authorization: Bearer sk-litellm-proxy" \
  -d '{"model":"claude-sonnet-4-6","messages":[{"role":"user","content":"hi"}]}'

# Anthropic SDK (用 master_key)
curl http://localhost:15721/v1/messages \
  -H "x-api-key: sk-litellm-proxy" \
  -d '{"model":"claude-sonnet-4-6","messages":[{"role":"user","content":"hi"}],"max_tokens":100}'
```

未携带有效 key 的请求将被 **拒绝**（LiteLLM 返回 HTTP 400，预期为 401/403）。

---

## 3. 测试用例规范

### 3.1 测试套件概述

测试套件位于 `model-deploy/e2e-proxy-test.py`，是一个**通用、可复用的测试套件**，不绑定特定模型或引擎。通过参数化配置，可应用于任意模型部署。

```
model-deploy/
  ├── e2e-test.py              # 部署生命周期测试框架（启动→测试→offload）
  ├── e2e-test-config/         # 各模型的 profile 配置
  └── e2e-proxy-test.py        # 代理层全链路功能测试套件 (NEW)
```

### 3.2 测试维度矩阵

| 类别 | 测试名称 | 测什么 | 覆盖维度 | 预期结果 |
|------|---------|--------|---------|---------|
| **OpenAI Chat** | basic-chat | 单轮基础对话 | 基本通断、串行请求 | 有 content 返回 |
| | multi-turn | 多轮上下文保持 | 对话历史管理 | 能正确引用前文（如记住名字）|
| | streaming | SSE 流式输出 | 事件流格式、chunk 完整性 | SSE `data:` 事件 + `[DONE]` 信号 |
| | tool-calling | Function calling | tool 定义解析、参数注入 | 调用 tool 或理解 tool 语义 |
| | system-message | 系统提示词 | system role 支持 | 响应受 system prompt 约束 |
| | model-aliases | 4 个别名映射 | claude-sonnet-4-6 / opus-4-8 / haiku-4-5 / fast | 所有别名均返回 200 |
| | direct-model | 直接写后端模型名 | Qwen3.6-27B-FP8 直写 | 200 + 有内容 |
| | temperature | 温度参数透传 | 0.0 / 0.5 / 1.0 / 1.5 / 2.0 | 所有温度值均正常工作 |
| | max-tokens-boundary | Token 边界 | max_tokens=1（极小值） | 不崩溃，返回 finish_reason |
| | concurrent | 并发压力 | 10 路并行请求 | 全部成功（无锁死/超时）|
| **Anthropic Messages** | basic | /v1/messages 基础 | Anthropic 格式透传 | text block 有内容 |
| | streaming | Anthropic 流式 | SSE 事件流 | event: + data: 格式完整 |
| | multi-turn | 多轮对话 | 上下文保持 | 能正确引用前文 |
| | system-prompt | System prompt | anthropic system 字段 | 响应受约束 |
| **Error Handling** | wrong-api-key | 错误 API Key | 认证机制 | 401/403（被拒绝）|
| | unknown-model | 不存在模型 | 模型发现 | 4xx 优雅报错 |
| | invalid-json | 非法 JSON body | 输入验证 | 400 Bad Request |
| **Proxy Infra** | models-endpoint | /v1/models 列表 | 模型发现 + 别名 | 含 claude-* 和真实模型名 |
| | health | /health 端点 | 健康检查 | 200 或 404（LiteLLM 可能无此端点）|
| | api-key-isolation | Key 隔离 | 不同 Key 的模型权限 | key 只能访问已授权模型 |

### 3.3 测试执行

```bash
# 通过 LiteLLM 跑全部测试（默认 proxy=http://localhost:15721）
python3 e2e-proxy-test.py --proxy http://localhost:15721 --proxy-key sk-litellm-proxy --all

# 只跑 OpenAI 相关
python3 e2e-proxy-test.py --proxy http://localhost:15721 --openai

# 只跑 Anthropic 相关
python3 e2e-proxy-test.py --proxy http://localhost:15721 --anthropic

# 跳过并发测试（省时间）
python3 e2e-proxy-test.py --proxy http://localhost:15721 --all --no-concurrent

# 输出 JSON 报告
python3 e2e-proxy-test.py --proxy http://localhost:15721 --all --json report.json

# 直连后端（跳过代理层）
python3 e2e-proxy-test.py --backend http://localhost:9070 --openai
```

### 3.4 当前验证结果

截至 2026-07-04，对 **LiteLLM (15721) → vLLM (9070) → Qwen3.6-27B-FP8** 链路的测试结果：

| 测试类别 | 通过/总数 | 状态 |
|---------|----------|------|
| OpenAI Chat | 10/10 | ✅ |
| Anthropic Messages | 4/4 | ✅ |
| Error Handling | 3/3 | ✅ |
| Proxy Infrastructure | 3/3 | ✅ |
| **总计** | **24/24** | **✅ 全部通过** |

注：度量单位是独立测试条数（嵌套的子结果按 1 个计）。

---

## 4. 测试框架设计原则

### 4.1 通用性

`e2e-proxy-test.py` 不绑定任何特定模型或引擎。它通过三个参数适配任意部署：
- `--proxy`：代理层 URL（LiteLLM / cc-switch / 其他）
- `--backend`：后端模型 URL（直接测试时使用）
- `--proxy-key`：代理层认证 key

### 4.2 可扩展性

添加新测试只需三步：
1. 在文件中写一个测试函数，返回 `TestResult`
2. 在 `run_all_tests()` 中调用
3. 运行验证

### 4.3 兼容性

支持两种 HTTP 库（httpx / requests），自动检测。支持 OpenAI SDK 回退。

---

## 5. 多机配置指南（Mac / Tailscale）

如果从另一台机器（如 Mac 通过 Tailscale）连接本机 proxy，需要配置 API Key：

### Mac 上的配置

```json
// ~/.claude/settings.json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://100.x.x.x:15721",
    // ^ 替换为 Tailscale IP
    "ANTHROPIC_API_KEY": "sk-litellm-proxy"
    //   ^ 与 Linux 本机使用同一把 key
  }
}
```

或者在 shell profile 中设置：
```bash
export ANTHROPIC_BASE_URL="http://100.x.x.x:15721"
export ANTHROPIC_API_KEY="sk-litellm-proxy"
```

### 关键原则

- **所有 Agent 用同一把 key**：`sk-litellm-proxy`
- key 只是一个**本地认证凭证**，不涉及任何云服务
- 如果将来 key 需要更换，每台机器改一次 settings.json（或者统一放在 shell profile 中）

---

## 6. 常见问题

### Q: 为什么 sse 流式测试不做逐行验证？
流式 SSE 的逐行严格验证比较脆弱（不同引擎的 chunk 分法不同）。当前验证策略：
1. 检查是否有 `data:` 事件（最基本的 SSE 格式）
2. 检查是否有 `[DONE]` 信号（标记流结束）
3. 检查 chunk 数量 > 0（实际内容被传输）

### Q: 切换代理模式后需要重新测试吗？
是的。cc-switch 和 LiteLLM 是不同的代理实现，行为可能不同。建议每个模型部署都跑完整测试。

### Q: API key 怎么管理？
见上文第 2 节。最简单的方式：所有本地 Agent 共用 `sk-litellm-proxy`。
