# 代理链路完整分析

> 生成时间: 2026-07-08
> 当前状态: 生产链路已恢复，Agent 可正常使用

---

## 一、当前生产链路（Qwen3.6-27B-FP8）

### 链路拓扑

```
Agent (Claude Code / Cloud Code / Open Code)
    │
    │  ANTHROPIC_BASE_URL=http://127.0.0.1:15721
    │  ANTHROPIC_API_KEY=sk-litellm-proxy
    │  model=Qwen3.6-27B-FP8
    ▼
LiteLLM Proxy (:15721)
    │
    │  model_list 路由规则:
    │  - Qwen3.6-27B-FP8 → openai/Qwen3.6-27B-FP8 @ :9070
    │  - claude-* → openai/Qwen3.6-27B-FP8 @ :9070 (Anthropic→OpenAI 转换)
    │  - fast → openai/Qwen3.6-27B-FP8 @ :9070
    ▼
vLLM Backend (:9070)
    │
    │  Qwen3.6-27B-FP8 (FP8 量化)
    │  vLLM 0.21.0, TRITON_ATTN
    │  ~70 GB GPU 内存
    ▼
NVIDIA RTX PRO 6000 Blackwell (96 GB)
```

### Agent 端配置

**Claude Code** (`~/.claude/settings.json`):
```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:15721",
    "ANTHROPIC_API_KEY": "sk-litellm-proxy"
  },
  "model": "Qwen3.6-27B-FP8"
}
```

**Cloud Code / Open Code**: 相同配置，通过 `ANTHROPIC_BASE_URL` 指向 LiteLLM。

### LiteLLM 端配置

**配置文件**: `~/deploy/proxy-switch/litellm-proxy-config.yaml`（由脚本动态生成）

```yaml
model_list:
  # 固定别名: 兼容 Claude Code settings.json
  - model_name: 'Qwen3.6-27B-FP8'
    litellm_params:
      model: openai/Qwen3.6-27B-FP8
      api_base: http://localhost:9070/v1
      api_key: sk-vllm-local
      timeout: 600
      max_retries: 2

  # Claude 别名 — Anthropic API 格式转换
  - model_name: claude-*
    litellm_params:
      model: openai/Qwen3.6-27B-FP8
      api_base: http://localhost:9070/v1
      api_key: sk-vllm-local
      timeout: 600
      max_retries: 2

  # 快速测试别名
  - model_name: fast
    litellm_params:
      model: openai/Qwen3.6-27B-FP8
      api_base: http://localhost:9070/v1
      api_key: sk-vllm-local
      timeout: 600
      max_retries: 2

  # 动态发现: Qwen3.6-27B-FP8
  - model_name: 'Qwen3.6-27B-FP8'
    litellm_params:
      model: openai/Qwen3.6-27B-FP8
      api_base: http://localhost:9070/v1
      api_key: sk-vllm-local
      timeout: 600
      max_retries: 2
```

**启动命令**: 直接进程启动（非 systemd）
```bash
litellm --config ~/deploy/proxy-switch/litellm-proxy-config.yaml --port 15721 --host 0.0.0.0 --drop_params
```

### vLLM 后端配置

**启动脚本**: `~/deploy/vllm-prod/start.sh`
**服务**: `systemd user vllm-fp8.service`

```bash
vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
  --attention-backend TRITON_ATTN \
  --host 0.0.0.0 \
  --port 9070 \
  --chat-template /home/xuefeiz2/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 262144 \
  --trust-remote-code \
  --gpu-memory-utilization 0.70 \
  --kv-cache-dtype fp8 \
  --quantization fp8 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 8 \
  --max-num-batched-tokens 16384 \
  --disable-custom-all-reduce \
  --async-scheduling
```

### 请求流程

1. Agent 发送 `POST /v1/messages` (Anthropic 格式) 或 `POST /v1/chat/completions` (OpenAI 格式)
2. LiteLLM 接收请求，通过 `model_name` 匹配路由规则
3. LiteLLM 将 Anthropic 格式请求转换为 OpenAI 格式（如需要）
4. LiteLLM 转发到 `http://localhost:9070/v1/chat/completions`
5. vLLM 执行推理，返回流式响应
6. LiteLLM 将响应流式返回给 Agent

---

## 二、测试链路对比（Qwen3.5-9B）

### 链路拓扑

```
Agent (E2E 测试脚本)
    │
    │  ANTHROPIC_BASE_URL=http://127.0.0.1:15721
    │  ANTHROPIC_API_KEY=sk-litellm-proxy
    │  model=Qwen3.5-9B (测试模型名)
    ▼
LiteLLM Proxy (:15721)
    │
    │  路由规则（测试时动态生成）:
    │  - Qwen3.6-27B-FP8 → openai/Qwen3.5-9B @ :9070 (别名固定)
    │  - claude-* → openai/Qwen3.5-9B @ :9070
    │  - fast → openai/Qwen3.5-9B @ :9070
    │  - Qwen3.5-9B → openai/Qwen3.5-9B @ :9070 (动态发现)
    ▼
vLLM Backend (:9070)
    │
    │  Qwen3.5-9B (BF16)
    │  vLLM 0.21.0, TRITON_ATTN
    │  ~28 GB GPU 内存
    ▼
NVIDIA RTX PRO 6000 Blackwell (96 GB)
```

### vLLM 启动配置

**启动脚本**: `~/deploy/qwen35-9b-prod/start.sh`

```bash
vllm serve /home/xuefeiz2/models/Qwen3.5-9B \
  --attention-backend TRITON_ATTN \
  --dtype bfloat16 \
  --host 0.0.0.0 \
  --port 9070 \
  --chat-template /home/xuefeiz2/models/Qwen3.5-9B/chat_template.jinja \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.5-9B \
  --max-model-len 131072 \
  --trust-remote-code \
  --gpu-memory-utilization 0.45 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 8 \
  --max-num-batched-tokens 8192 \
  --disable-custom-all-reduce \
  --async-scheduling
```

### 测试流程

1. **停止生产**: `systemctl --user stop vllm-fp8`
2. **启动测试模型**: `bash ~/deploy/qwen35-9b-prod/start.sh`
3. **等待就绪**: 轮询 `:9070/v1/models` 直到返回 `Qwen3.5-9B`
4. **重启 LiteLLM**: 调用 `start-litellm.sh --force` 重新生成配置
5. **执行测试**: 发送 OpenAI/Anthropic 格式请求，验证路由
6. **恢复生产**: `systemctl --user start vllm-fp8`（失败点：180s 超时）

### 测试结果

| 测试用例 | 结果 | 说明 |
|---------|------|------|
| openai-chat-Qwen3.6-27B-FP8 | ✅ 200 | 别名路由到 Qwen3.5-9B |
| openai-chat-fast | ✅ 200 | 别名路由到 Qwen3.5-9B |
| openai-chat-claude-opus-4-8 | ✅ 200 | Claude 别名路由 |
| anthropic-claude-opus-4-8 | ✅ 200 | Anthropic 格式转换 |
| openai-chat-Qwen3.5-9B | ✅ 200 | 直接模型名路由 |

---

## 三、LiteLLM 实现详解

### 原始软件 vs. 自定义实现

LiteLLM 原始设计是一个通用的 LLM 代理，支持多种后端（OpenAI、Anthropic、本地模型等）。我们的实现在此基础上做了以下定制：

### 1. 动态模型发现

**原始方案**: 在 `litellm-proxy-config.yaml` 中硬编码模型名和后端地址。

**问题**: 每次切换后端模型需要手动修改配置，容易出错。

**自定义实现**: `generate-litellm-config.py`

```python
# 流程:
# 1. 检测后端端口（支持 auto-scan 9070-9090）
# 2. 查询 /v1/models 获取后端模型列表
# 3. 使用模板生成 model_list 条目
# 4. 输出到 litellm-proxy-config.yaml
```

**模板**: `litellm-proxy-config.template.yaml`

```yaml
model_list:
  # 固定别名
  - model_name: 'Qwen3.6-27B-FP8'
    litellm_params:
      model: openai/__DYNAMIC_MODEL__  # 占位符
      api_base: http://localhost:{{BACKEND_PORT}}/v1
      # ...

__DYNAMIC_MODEL_ENTRIES__  # 动态生成的模型条目
```

**生成脚本**: `core/generate-litellm-config.py`

```python
def get_backend_info(port: int = 0):
    """检测后端端口并发现模型名"""
    if port == 0:
        active = scan_active_ports()  # 扫描 9070-9090
        port = active.port
    # 查询 /v1/models
    data = http_get_json(f"http://localhost:{port}/v1/models")
    model_names = [m["id"] for m in data.get("data", [])]
    return port, model_names

def generate_config(template_path, output_path, backend_port, model_names):
    """读取模板，替换占位符，生成配置"""
    content = open(template_path).read()
    content = content.replace("{{BACKEND_PORT}}", str(backend_port))
    content = content.replace("__DYNAMIC_MODEL__", model_names[0])  # 主模型
    # 生成动态条目
    dynamic_entries = []
    for model_name in model_names:
        entry = f"""
  # 动态发现: {model_name}
  - model_name: '{model_name}'
    litellm_params:
      model: openai/{model_name}
      api_base: http://localhost:{backend_port}/v1
      api_key: sk-vllm-local
      timeout: 600
      max_retries: 2
"""
        dynamic_entries.append(entry)
    content = content.replace("__DYNAMIC_MODEL_ENTRIES__", "\n".join(dynamic_entries))
    with open(output_path, "w") as f:
        f.write(content)
```

### 2. 别名系统

**原始方案**: LiteLLM 支持 `model_name` 到 `litellm_params.model` 的映射。

**自定义实现**:

- **`Qwen3.6-27B-FP8`**: 固定别名，始终指向当前后端模型。Agent 端 `settings.json` 配置了这个模型名，无论后端实际运行哪个模型，这个别名始终有效。
- **`claude-*`**: 通配符别名，匹配所有 `claude-` 开头的请求。LiteLLM 自动完成 Anthropic ↔ OpenAI 格式转换。
- **`fast`**: 快速测试别名，指向当前后端模型。
- **动态模型名**: 从 `/v1/models` 发现的模型名直接暴露。

### 3. 启动脚本

**原始方案**: 直接运行 `litellm --config config.yaml`。

**自定义实现**: `start-litellm.sh`

```bash
# 功能:
# 1. 自动检测后端模型并生成配置
# 2. 支持 --force 模式，杀掉旧进程
# 3. 健康检查，验证 LiteLLM 是否正常启动
# 4. 回滚机制，启动失败时尝试恢复 cc-switch

# 流程:
# 1. 检测后端模型
# 2. 生成配置
# 3. 杀掉旧进程（如 --force）
# 4. 启动 LiteLLM
# 5. 健康检查
# 6. 启动失败时回滚
```

### 4. 认证

**原始方案**: LiteLLM 支持 API 密钥认证。

**自定义实现**:

```yaml
api_keys:
  - key: sk-litellm-proxy    # 主密钥，所有 Agent 使用
  - key: sk-vllm-local       # vLLM 后端密钥
  - key: sk-agent-01         # 预留
  - key: sk-agent-02         # 预留
```

Agent 端使用 `sk-litellm-proxy`，LiteLLM 内部使用 `sk-vllm-local` 访问 vLLM。

### 5. 格式转换

**原始方案**: LiteLLM 支持 Anthropic ↔ OpenAI 格式转换。

**自定义实现**:

- Agent 发送 Anthropic 格式请求到 `claude-*` 别名
- LiteLLM 自动转换为 OpenAI 格式，转发给 vLLM
- 响应自动转换回 Anthropic 格式返回给 Agent

---

## 四、问题记录

### 1. 生产恢复超时

**现象**: 测试结束后恢复生产模型（vllm-fp8）超时（180s）。

**根因**: Qwen3.6-27B-FP8 模型加载需要 ~3 分钟，脚本等待时间不足。

**影响**: 生产模型未能自动恢复，Agent 无法工作。

**修复**: 增加等待时间到 300s，或改为轮询 `/v1/models` 直到生产模型就绪。

### 2. 配置残留

**现象**: 测试结束后 LiteLLM 配置仍指向测试模型（Qwen3.5-9B）。

**根因**: 生产恢复后未重新生成 LiteLLM 配置。

**影响**: Agent 请求 `Qwen3.6-27B-FP8` → LiteLLM 路由到 `openai/Qwen3.5-9B` → 404。

**修复**: 生产恢复后重新运行 `generate-litellm-config.py` 并重启 LiteLLM。

### 3. systemd 冲突

**现象**: `proxy-tool switch litellm` 使用 systemd (`cc-switch-proxy.service`)，但 `start-litellm.sh` 直接启动进程，导致端口冲突。

**根因**: 两个启动方式同时存在，端口 15721 被占用。

**修复**: 禁用 `cc-switch-proxy.service`，统一使用 `start-litellm.sh` 直接启动。

---

## 五、关键文件索引

| 文件 | 作用 |
|------|------|
| `~/.claude/settings.json` | Agent 端配置（URL、API Key、模型名） |
| `~/deploy/proxy-switch/litellm-proxy-config.yaml` | LiteLLM 配置（动态生成） |
| `~/deploy/proxy-switch/litellm-proxy-config.template.yaml` | LiteLLM 配置模板 |
| `~/deploy/proxy-switch/core/generate-litellm-config.py` | 动态配置生成脚本 |
| `~/deploy/proxy-switch/start-litellm.sh` | LiteLLM 启动脚本 |
| `~/deploy/vllm-prod/start.sh` | 生产模型启动脚本 |
| `~/deploy/qwen35-9b-prod/start.sh` | 测试模型启动脚本 |
| `~/deploy/vllm-next/model_litellm_e2e_test.py` | E2E 测试脚本 |
| `~/deploy/vllm-next/e2e-reports/` | E2E 测试报告 |

