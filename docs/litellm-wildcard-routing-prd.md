# PRD: LiteLLM 路由改造 — 写死前端，灵活后端

## 1. 现状

### 1.1 架构

```
Agent (写死 model=Qwen3.6-27B-FP8)
    ↓ 发请求
LiteLLM Proxy (:15721, 静态配置)
    ↓ 转发 model=Qwen3.6-27B-FP8
vLLM Backend (:9070, 加载 Qwen3.6-27B-FP8)
```

### 1.2 配置链路

三个文件参与配置：
- `litellm-proxy-config.template.yaml` — 模板，含 `__DYNAMIC_MODEL__` 占位符
- `core/generate-litellm-config.py` — 启动时查询 vLLM `/v1/models`，替换占位符
- `start-litellm.sh` — 调用 generate 脚本后启动 proxy

产物 `litellm-proxy-config.yaml` 在进程生命周期内固定。

### 1.3 问题

| 问题 | 说明 |
|------|------|
| 三层硬编码 | Agent settings.json、proxy template、generate 脚本都写了模型名 |
| "动态发现"并非真正动态 | 只在启动时查一次后端，之后不感知变化 |
| `/v1/models` 返回配置别名 | 不是后端真实模型，因为没用 `openai/*` |
| 配置重复条目 | `Qwen3.6-27B-FP8` 出现两次 |
| 通配透传缺失 | Agent 发未知模型名直接 404 |

---

## 2. 目标

### 2.1 核心思路

> **Agent 写死，proxy 灵活，部署脚本兜底。**

- Agent 端不碰 — 继续写死模型名
- LiteLLM 用通配路由 — 任意模型名都能透传到后端
- 换模型时，部署脚本重启 proxy — `generate` 脚本刷新映射

### 2.2 目标配置

```yaml
model_list:
  # ── 固定别名：Agent 写死的模型名 ─────────────────────────
  - model_name: "Qwen3.6-27B-FP8"
    litellm_params:
      model: "openai/__CURRENT_MODEL__"
      api_base: "http://localhost:{{BACKEND_PORT}}/v1"
      api_key: "sk-vllm-local"
      timeout: 600
      max_retries: 2

  # ── Claude 格式转换：Anthropic API → OpenAI API ─────────
  - model_name: "claude-*"
    litellm_params:
      model: "openai/*"
      api_base: "http://localhost:{{BACKEND_PORT}}/v1"
      api_key: "sk-vllm-local"
      timeout: 600
      max_retries: 2

  # ── 兜底通配：任意模型名透传到后端 ──────────────────────
  - model_name: "*"
    litellm_params:
      model: "openai/*"
      api_base: "http://localhost:{{BACKEND_PORT}}/v1"
      api_key: "sk-vllm-local"
      timeout: 600
      max_retries: 2
```

### 2.3 路由匹配规则

LiteLLM 从上到下匹配 `model_name`：

| 优先级 | 匹配 | 出站模型 | 说明 |
|--------|------|----------|------|
| 1 | `Qwen3.6-27B-FP8` | `openai/__CURRENT_MODEL__` | Agent 写死的模型名，强制映射到后端当前模型 |
| 2 | `claude-*` | `openai/*` | Anthropic 格式请求，透传模型名 + 格式转换 |
| 3 | `*` | `openai/*` | 兜底，任何模型名直接透传 |

**关键语义：**
- `openai/__CURRENT_MODEL__` = 启动时替换为后端实际模型名（如 `openai/Qwen3.6-27B-FP8`）
- `openai/*` = 入站模型名原样透传
- `*` 是通配符，匹配一切入站模型名

### 2.4 请求流程

#### 场景 1: Agent 正常请求（固定模型名）
```
Agent → model="Qwen3.6-27B-FP8" → LiteLLM 精确匹配第一条
  → 转发 model="__CURRENT_MODEL__" (启动时替换为实际模型名)
  → vLLM 推理 → 返回
```

#### 场景 2: 通配透传（任意模型名）
```
Agent → model="Llama-3-70B" → LiteLLM 匹配 * (兜底)
  → 透传 model="Llama-3-70B" 给 vLLM
  → vLLM 有该模型 → 推理；无该模型 → 404
```

#### 场景 3: Claude 格式转换
```
Agent → model="claude-3-5-sonnet" → LiteLLM 匹配 claude-*
  → 格式转换 Anthropic → OpenAI
  → 透传 model="claude-3-5-sonnet" 给 vLLM
  → vLLM 推理 → 返回
```

### 2.5 模型发现
使用 `openai/*` 后，LiteLLM 自动触发 Model Discovery：
**注意：** 这只对主动调用 `/v1/models` 的 Agent 有效。Claude Code 等写死模型名的 Agent 不会触发此流程，所以 Model Discovery 对"Agent 自动发现模型"没有实际帮助。它的主要价值是：当你想手动查看后端当前加载了哪些模型时，`curl /v1/models` 能看到真实列表而不是配置别名。
---

## 3. 换模型流程

### 3.1 流程

```
1. 切换 vLLM 后端模型
2. 更新 profiles/ 中对应配置
3. 重启 proxy（deploy 脚本最后一步）
   → generate 脚本查后端 /v1/models
   → __CURRENT_MODEL__ 替换为新模型名
4. Agent 不动，继续发写死的模型名
```

### 3.2 为什么重启 proxy 就够了

- 重启后 `generate-litellm-config.py` 会查后端 `/v1/models`
- `__CURRENT_MODEL__` 被替换为新模型名
- Agent 写的 `Qwen3.6-27B-FP8` 仍然被路由到第一条
- 但实际转发的是后端当前模型（新模型）
- 通配路由 `*` 保证即使发未知模型名也不报错

### 3.3 部署脚本改动

在 `deploy.sh` 末尾加 proxy 重启：

```bash
# 部署新模型后
bash start-litellm.sh --force
```

---

## 4. 改动范围

### 4.1 litellm-proxy-config.template.yaml

简化为三条路由（如上）。占位符：`__CURRENT_MODEL__` + `{{BACKEND_PORT}}`。

### 4.2 generate-litellm-config.py

保留现有逻辑：
1. 健康检查后端
2. 查询 `/v1/models` 取第一个模型名
3. 替换 `__CURRENT_MODEL__` 和 `{{BACKEND_PORT}}`

不再生成动态条目（通配路由已覆盖）。

### 4.3 start-litellm.sh

保留现有流程：generate → start。

### 4.4 deploy.sh

末尾加 proxy 重启：
```bash
bash start-litellm.sh --force
```

### 4.5 Agent 端

不改动。继续写死 `"model": "Qwen3.6-27B-FP8"`。

---

## 5. 风险与边界

| 风险 | 影响 | 缓解 |
|------|------|------|
| 通配路由透传任意模型名 | Agent 发错误模型名 → vLLM 404 | 靠固定别名兜底，通配只是备用 |
| 多后端场景 | 单条通配不够 | 按前缀路由扩展 |
| 丢失 fast 别名 | 测试时多敲几个字 | 可随时在通配前加别名条目 |

**边界条件：**
- `openai/*` 是出站通配，表示透传入站模型名
- `model_name: "*"` 是入站兜底通配
- `claude-*` 必须在 `*` 之前，否则被吃掉
**边界条件：**
## 6. CI 与测试
### 6.1 测试覆盖
| 测试文件 | 类型 | 覆盖内容 |
|----------|------|----------|
| `test_generate_regression.py` | 单元测试 | 占位符替换、模型切换回归、路由优先级 |
| `test_generate_litellm_config.py` | 单元测试 | 配置生成、后端检测 |
| `test_smoke.py` | Smoke 测试 | 完整请求链路（Agent → LiteLLM → vLLM） |
### 6.2 CI Workflow
`.github/workflows/proxy-ci.yml` 定义三个 job：
| Job | 运行环境 | 触发条件 |
|-----|----------|----------|
| `validate` | 云端 (ubuntu-latest) | push/PR，检查 YAML 语法和路由配置 |
| `unit-tests` | 云端 (ubuntu-latest) | push/PR，跑 pytest mock 测试 |
| `smoke-test` | 本地 (self-hosted, gpu) | push/PR，需要 vLLM 后端 |
每日 UTC 6:00 自动跑一次 regression 检测。
### 6.3 本地 Runner
自托管 GitHub Actions runner 已配置：