# PRD: LiteLLM Advanced Proxy — 从透传到调度

| 字段 | 值 |
|------|-----|
| **状态** | Draft v0.1 |
| **作者** | xuefeiz2 |
| **日期** | 2026-07-02 |
| **仓库** | `~/deploy/proxy-switch/` |
| **关联** | [proxy-ops-guide.html](../docs/proxy-ops-guide.html) · [litellm-feature-report.html](../docs/litellm-feature-report.html) |

---

## 1. 背景

### 1.1 当前架构

```
Claude Code / Agent
       │
       ▼
  port 15721 (proxy layer)
       │
       ├── cc-switch-proxy.py  ← 默认路径（200 行 aiohttp，纯透传）
       │
       └── LiteLLM Proxy       ← 可切换路径（已安装，仅做别名映射）
              │
              ▼
       port 9070 (vLLM / llama-server)
```

**cc-switch-proxy.py** 是一个 200 行 aiohttp 脚本：收到 HTTP 请求 → resolve model name → 直接 `session.post(upstream)` → 返回结果。**零队列、零并发控制、零缓冲**。所有 Agent 的请求以完全相同的速率涌向 vLLM。

**LiteLLM** 已安装并通过 `litellm-proxy-config.yaml` 配置了 6 个别名映射到 `Qwen3.6-27B-FP8`，但仅使用了一个最基本的转发子集。其余功能（并发限制、请求队列、Token 追踪、响应缓存、可观测性……）全部未启用。

### 1.2 问题

当多个 Agent Session 同时工作时：

1. **GPU 满载但有效吞吐低** — GPU 利用率始终 99%+，但 token 生成速度随 session 数量增加而下降
2. **Prefill Thrashing** — vLLM scheduler 被大量新请求的 context prefill 占据，decode 被挤到后面；GPU 在重复计算 KV cache 而非生成有用 token
3. **无缓冲层** — cc-switch 直接把所有请求原样转发给 vLLM，没有平滑 burst，没有优先级，没有限流
4. **不可观测** — 无法追踪哪个 session 消耗了多少 token、花了多少钱、延迟多长

### 1.3 核心假设

> **vLLM 内部的 async scheduler 有自己的队列和调度逻辑，但它不是为「Agent 模式」设计的。** vLLM 的 scheduler 假设请求来自稳定的 API 客户端，而 Agent（Claude Code / Codex）的行为是：
> - 高频小请求（tool call → response → tool call → response）
> - 突发 burst（多个 session 几乎同时发 request）
> - 长上下文累积（对话越长，prefill 成本越高）
>
> **LiteLLM 在 proxy 层做第一道缓冲，把 Agent 的 burst 平滑后送给 vLLM。vLLM 的 scheduler 做第二道调度。** 两层配合才能最大化 GPU 有效利用。

---

## 2. 目标与范围

### 2.1 目标

将 LiteLLM 从一个「简单的别名映射转发器」升级为一个 **完整的 LLM 请求调度与治理平台**，使其作为 proxy 层（port 15721）的 Advanced Option，解决多 Agent 并发场景下的性能问题。

### 2.2 范围

| 在范围内 | 在范围外 |
|---------|---------|
| Proxy 层：LiteLLM 的并发控制、队列、缓存、追踪 | vLLM 参数调优（可关联但不做） |
| 配置化：支持按 Agent 类型/项目设置不同策略 | 模型切换 / 路由到不同模型（当前不需要） |
| 可观测性：Dashboard、/logs、Prometheus metrics | 多租户 / RBAC / JWT（Phase 3 再考虑） |
| 响应缓存：减少重复请求的 GPU 压力 | 多模型 fallback（当前单模型部署） |
| | 预算 / 花费限制（个人部署暂不需要） |

### 2.3 成功指标

| 指标 | 当前基线 | 目标 | 测量方式 |
|------|---------|------|---------|
| 多 session（5+）时平均 token/s | < 20（退化） | ≥ 30（稳定） | vLLM `/metrics` |
| Prefill / Decode 比例 | 未知（高） | 可观测 + 降低 | vLLM prometheus metrics |
| 重复请求率（相同 prompt） | 未知 | 通过缓存降低 20%+ | LiteLLM `/logs` |
| 请求延迟 P99 | 未知 | 可观测 | LiteLLM proxy logs |

---

## 3. 架构设计

### 3.1 目标架构

```
Claude Code / Agent A
Claude Code / Agent B        ← 多个并发 session
Claude Code / Agent C        ← 高频小请求，长上下文
       │
       │  (HTTP, SSE stream)
       ▼
┌─────────────────────────────────────────────────────┐
│  LiteLLM Advanced Proxy (port 15721)                │
│                                                     │
│  ┌─────────────┐  ┌──────────────┐  ┌───────────┐ │
│  │ Concurrency │  │  Request     │  │  Response │ │
│  │ Limiter     │→ │  Queue       │→ │  Cache    │ │
│  │ (per-model) │  │  (FIFO)      │  │  (Redis)  │ │
│  └─────────────┘  └──────────────┘  └───────────┘ │
│                                                     │
│  ┌─────────────┐  ┌──────────────┐                 │
│  │ Rate Limit  │  │  Token       │                 │
│  │ (smooth)    │  │  Tracking    │                 │
│  └─────────────┘  └──────────────┘                 │
│                                                     │
│  ┌───────────────────────────────────────┐         │
│  │  /logs  │  /dashboard  │ /metrics     │         │
│  └───────────────────────────────────────┘         │
└─────────────────────────────────────────────────────┘
       │
       ▼
  port 9070 (vLLM / llama-server)
```

### 3.2 关键设计决策

**决策 1：保持 cc-switch 为默认，LiteLLM 为 Advanced Option**

- cc-switch 轻量稳定，适合单 session 场景
- LiteLLM Advanced 通过 `pt switch litellm-advanced` 切换
- 切换失败自动回滚到 cc-switch（已有 e2e 脚本支持）

**决策 2：LiteLLM 做「平滑」而非「排队」**

- 不长时间阻塞请求（Agent 需要低延迟反馈）
- 通过并发限制 + 速率限制把 burst 平滑为稳定流量
- 超并发上限的请求短暂等待（≤5s），超时则快速失败

**决策 3：缓存层独立配置**

- 响应缓存作为可选模块，通过配置开关
- 默认关闭，按需启用
- 缓存仅命中确定性请求（相同 model + params + input）

---

## 4. 功能需求

### Phase 1: 缓冲与调度（P0 — 解决核心问题）

#### FR-1.1 并发限制

在 LiteLLM config 中设置 per-model 的并发上限，限制同时发给 vLLM 的请求数。

```yaml
# litellm-proxy-config.yaml
litellm_settings:
  model_concurrency:
    openai/Qwen3.6-27B-FP8: 10    # 同时最多 10 个请求发往 vLLM
  queue_timeout: 5                 # 超上限时等待最多 5 秒
```

**优先级逻辑**：vLLM 的 `max-num-seqs: 8` 意味着它一次最多处理 8 个 sequence。Proxy 层的并发上限设为 10-12 是合理的——略高于 vLLM 的消化能力，避免排队过深。

**验收标准**：
- 5 个 Agent 同时请求时，GPU 利用率稳定，token/s 不随 session 数下降
- 超过并发上限的请求进入队列等待（而非全部立即发送）

#### FR-1.2 速率限制

平滑请求发送速率，防止瞬时 burst。

```yaml
litellm_settings:
  rate_limit:
    openai/Qwen3.6-27B-FP8: 60rpm  # 60 requests/minute per model
```

#### FR-1.3 vLLM 参数联动

调整 vLLM 配置使其与 LiteLLM 的调度策略匹配。

```yaml
# vLLM 启动参数（通过 vllm-prod/start.sh 配置）
max-num-seqs: 16              # 从 8 提升到 16（如果 GPU 内存允许）
max-num-batched-tokens: 32768  # 从 16384 提升
enable-prefix-caching: true    # 已有，保持
enable-chunked-prefill: true   # 已有，保持
async-scheduling: true         # 已有，保持
```

### Phase 2: 可观测性（P1 — 看得见的调度）

#### FR-2.1 Proxy Logs

启用 LiteLLM 的代理日志，记录每个请求的完整元数据。

```yaml
litellm_settings:
  store_api_calls: true          # 启用日志存储
  store_params:
    model: true
    prompt: true                 # 可选，日志量大时关闭
    input_tokens: true
    output_tokens: true
    total_tokens: true
    latency: true
    status: true
    user: true
    api_key_id: true
```

**数据存储**：先用 SQLite 或内存存储（轻量），后续可升级到 Postgres。

**验收标准**：
- 访问 `/logs` 端点可看到请求日志 Web UI
- 日志包含 model、token 消耗、延迟、状态、调用者身份

#### FR-2.2 Token 追踪

通过 `/spend` 端点追踪每个 key/user 的 token 消耗。

```bash
# CLI 查询
litellm --get_spend_history --days 1
litellm --spend

# API 查询
curl http://localhost:15721/spend/users?user_id=agent-01
curl http://localhost:15721/spend/keys?api_key_id=sk-agent-01
```

#### FR-2.3 Prometheus Metrics

暴露 metrics 端点供 Grafana 监控。

```yaml
litellm_settings:
  prometheus:
    enabled: true
    port: 9604                   # 与 proxy 端口分离
```

**关键指标**：
- `litellm_model_request_count` — 按 model 的请求计数
- `litellm_model_latency` — 按 model 的延迟
- `litellm_model_input_tokens` / `output_tokens` — token 消耗
- `litellm_model_success_count` / `failure_count` — 成功/失败率

#### FR-2.4 Dashboard

直接通过 `/dashboard` 端点访问管理面板，查看花费总览、模型使用排行、key 管理。

### Phase 3: 高级特性（P2 — 锦上添花）

#### FR-3.1 响应缓存

对确定性请求启用代理层缓存，减少重复 GPU 计算。

```yaml
litellm_settings:
  cache: true
  cache_params:
    type: redis                  # 或 file, dynamodb
    host: localhost
    port: 6379
    ttl: 3600                    # 缓存 1 小时
    max_size: 10000              # 最多缓存 10000 条
```

**命中场景**：
- 相同的 system prompt + 相同的 user message
- 工具调用 schema 重复时
- 代码补全的相同文件前缀

**未命中场景**：
- 对话上下文已变化的请求
- 每个 session 的 system prompt 不同时

#### FR-3.2 请求/响应转换

通过 transformation rules 在代理层修改请求参数。

```yaml
litellm_settings:
  transformation_rules:
    - rule: override_max_tokens
      condition:
        model: openai/Qwen3.6-27B-FP8
      transform:
        max_tokens: 4096         # 强制限制单次输出长度
    - rule: strip_cache_header
      condition: {}
      transform:
        request_headers:
          - remove: "X-Request-Id"
```

#### FR-3.3 健康检查端点

```yaml
litellm_settings:
  health_check: true
```

暴露 `/health` 和 `/health/model` 端点。

### Phase 4: 企业级（P3 — 未来规划）

#### FR-4.1 API Key 管理

为不同 Agent 创建独立 API key，实现隔离追踪。

```bash
# 创建 key
litellm --add_key \
  --key sk-agent-01 \
  --models "openai/Qwen3.6-27B-FP8" \
  --user "agent-01" \
  --metadata '{"project": "my-project"}'
```

#### FR-4.2 模型路由

当后端有多个模型时，根据条件自动路由。

```yaml
model_list:
  - model_name: fast
    litellm_params:
      model: openai/Qwen3.6-27B-FP8
      model_info:
        pricing: {input: 0.00001, output: 0.00002}
  - model_name: smart
    litellm_params:
      model: openai/Qwen3.6-27B-FP8
      model_info:
        pricing: {input: 0.00002, output: 0.00004}
```

（当前单模型部署不适用，留作未来扩展）

---

## 5. 配置对比

### 5.1 当前配置（仅转发）

```yaml
model_list:
  - model_name: claude-opus-4-8
    litellm_params:
      model: openai/Qwen3.6-27B-FP8
      api_base: http://localhost:9070/v1
      api_key: sk-vllm-local
  # ... 5 个别名

litellm_master_key: sk-litellm-proxy
```

### 5.2 目标配置（Advanced）

```yaml
model_list:
  - model_name: claude-opus-4-8
    litellm_params:
      model: openai/Qwen3.6-27B-FP8
      api_base: http://localhost:9070/v1
      api_key: sk-vllm-local
  # ... 全部别名保持

litellm_master_key: sk-litellm-proxy

# ─── 调度层配置 ───
litellm_settings:
  # 并发控制
  model_concurrency:
    openai/Qwen3.6-27B-FP8: 10
  queue_timeout: 5

  # 速率限制
  rate_limit:
    openai/Qwen3.6-27B-FP8: 60rpm

  # 日志与追踪
  store_api_calls: true

  # Prometheus
  prometheus:
    enabled: true
    port: 9604

  # 健康检查
  health_check: true

  # 响应缓存（可选）
  # cache: true
  # cache_params:
  #   type: redis
  #   ttl: 3600

  # 转换规则（可选）
  # transformation_rules: [...]
```

---

## 6. 实现计划

### Phase 1: 缓冲层（预计 1-2 小时）

| 步骤 | 操作 | 文件 |
|------|------|------|
| 1 | 在 `litellm-proxy-config.yaml` 添加 `litellm_settings` | `proxy-switch/litellm-proxy-config.yaml` |
| 2 | 修改 systemd 服务使用新的 config | `~/.config/systemd/user/cc-switch-proxy.service` |
| 3 | 重启 LiteLLM proxy | `systemctl --user restart cc-switch-proxy` |
| 4 | 验证 `pt switch litellm` 可用 | `~/deploy/proxy-switch/e2e-claude-test.sh` |
| 5 | 压测验证：5+ session 并发 | 手动测试 |

### Phase 2: 可观测性（预计 1 小时）

| 步骤 | 操作 | 文件 |
|------|------|------|
| 1 | 添加 `store_api_calls: true` + 存储后端 | `proxy-switch/litellm-proxy-config.yaml` |
| 2 | 添加 Prometheus 配置 | 同上 |
| 3 | 重启 proxy，验证 `/logs`、`/metrics`、`/dashboard` | — |
| 4 | （可选）配置 Grafana dashboard | `vllm-grafana/` |

### Phase 3: 高级特性（预计 2-3 小时）

| 步骤 | 操作 | 文件 |
|------|------|------|
| 1 | 安装/配置 Redis（如需缓存） | — |
| 2 | 启用 `cache` 和 `transformation_rules` | `proxy-switch/litellm-proxy-config.yaml` |
| 3 | 配置 API key 隔离（可选） | — |

### Phase 4: 文档化（预计 30 分钟）

| 步骤 | 操作 | 文件 |
|------|------|------|
| 1 | 更新 proxy-ops-guide | `docs/proxy-ops-guide.html` |
| 2 | 添加 LiteLLM Advanced 使用文档 | `proxy-switch/CLAUDE.md` |
| 3 | 记录性能对比数据 | `docs/` |

---

## 7. 风险与缓解

| 风险 | 影响 | 缓解 |
|------|------|------|
| LiteLLM 增加延迟（队列等待） | Agent 响应变慢 | 队列超时 5s，超时快速失败 |
| Redis 缓存增加复杂度 | 运维负担 | 默认关闭，按需启用 |
| Proxy logs 存储增长 | 磁盘占用 | 定期清理，限制日志保留天数 |
| 并发限制过低 | 请求排队 | 根据 vLLM 的 `max-num-seqs` 动态调整 |
| 配置变更导致 proxy 启动失败 | 链路中断 | e2e 测试自动回滚到 cc-switch |

---

## 8. 与 vLLM 参数的关系

LiteLLM 的调度能力与 vLLM 的调度能力是**互补**的，不是替代的：

| 层面 | 组件 | 职责 |
|------|------|------|
| **Proxy 层** | LiteLLM | 控制「多少个请求同时发到 vLLM」，平滑 burst |
| **引擎层** | vLLM Scheduler | 控制「哪些 sequence 在 GPU 上执行」，优化 decode |

两层都设了限制时，**Proxy 层是上游阀门，vLLM 是下游执行器**。Proxy 层的并发上限应略高于 vLLM 的 `max-num-seqs`，形成阶梯式缓冲：

```
Agent burst → LiteLLM (max 10 concurrent) → vLLM (max 8 seqs) → GPU
```

如果 LiteLLM 设为 10、vLLM 设为 8，多余的 2 个请求在 LiteLLM 层排队。这 2 个的排队时间 ≈ 1-2 秒（vLLM 处理 8 个 sequence 的时间），对用户不可感知。

---

## 9. 待决策事项

| # | 问题 | 选项 | 建议 |
|---|------|------|------|
| 1 | 存储后端 | SQLite（轻量） vs Postgres（生产） vs 内存 | Phase 1 用内存或 SQLite，Phase 3 考虑 Postgres |
| 2 | 缓存是否启用 | Redis vs file-based vs 不启用 | 先不启用，观察实际重复请求率再决定 |
| 3 | Prometheus 端口 | 9604（新端口） vs 15721（复用） | 新端口，避免与 proxy 争用 |
| 4 | vLLM max-num-seqs 是否调高 | 8→16 vs 保持 8 | 取决于 GPU 内存余量，需实测 |
| 5 | 切换方式 | 手动 `pt switch` vs 自动负载感知 | 先手动，后续可扩展自动切换 |

---

*Last updated: 2026-07-02 · Draft for review*
