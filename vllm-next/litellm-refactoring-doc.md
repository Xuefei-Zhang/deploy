# LiteLLM 模型路由重构 — 改动说明与开机启动指引

**日期**: 2026-07-07  
**仓库**: `~/deploy/`  
**分支**: `litellm-wildcard-refactor` (已合并到 `main`)

---

## 一、改了啥

### 1. LiteLLM 配置从 22 条 → 3 条通配符

**改之前** — `litellm-proxy-config.yaml` 里 22 条完全重复的配置：

```yaml
- model_name: claude-fable-5
  litellm_params:
    model: openai/Qwen3.6-27B-FP8      # ← 22 次相同的 model
    api_base: http://localhost:9070/v1   # ← 22 次相同的 api_base

- model_name: claude-haiku-4-5
  litellm_params:
    model: openai/Qwen3.6-27B-FP8      # ← 一模一样
    api_base: http://localhost:9070/v1

# ... 中间 19 条完全相同的重复 ...
# (只有 model_name 不同，其他内容完全一样)

- model_name: claude-sonnet-4-6
  litellm_params:
    model: openai/Qwen3.6-27B-FP8
    api_base: http://localhost:9070/v1
```

**改之后** — 用 `claude-*` 通配符匹配所有 claude- 开头的模型名：

```yaml
model_list:
  # 一个通配符匹配所有 22 个 claude-* 模型名
  - model_name: claude-*
    litellm_params:
      model: openai/Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf
      api_base: http://localhost:9070/v1
      api_key: sk-vllm-local
      timeout: 600
      max_retries: 2

  # 后端真实模型名（非 Claude Code 客户端用）
  - model_name: '{{BACKEND_MODEL}}'
    litellm_params:
      model: openai/{{BACKEND_MODEL}}
      api_base: http://localhost:9070/v1

  # 快速测试别名
  - model_name: fast
    litellm_params:
      model: openai/{{BACKEND_MODEL}}
      api_base: http://localhost:9070/v1
```

**核心变化**:
- `model_name: claude-*` — LiteLLM 通配符，匹配所有 `claude-opus-4-8`, `claude-sonnet-4-6` 等
- 后端模型名从 `openai/Qwen3.6-27B-FP8` 改为 `openai/{{BACKEND_MODEL}}`（模板变量）
- 切换后端时，自动重新生成配置即可

### 2. cc-switch-proxy.py 改用共享模块

**改之前**: cc-switch-proxy.py 自己维护了一份 MODEL_MAP（7 个别名）

**改之后**:
- 使用 `core/model_mapping.py` 作为**单一数据源**（22 个别名）
- cc-switch-proxy.py 启动时调用 `model_mapping.update_model_map()` 自动更新所有别名
- cc-switch-proxy.py 不再需要维护自己的 MODEL_MAP

### 3. model_mapping.py 从 7 个别名扩展到 22 个

```python
MODEL_MAP = {
    "claude-fable-5":           DEFAULT_MODEL,
    "claude-haiku-4-5":         DEFAULT_MODEL,
    "claude-haiku-4-5-20251001": DEFAULT_MODEL,
    "claude-opus-4-0":          DEFAULT_MODEL,
    "claude-opus-4-1":          DEFAULT_MODEL,
    # ... 共 22 个别名，全部映射到同一个后端模型
    "claude-sonnet-4-6":        DEFAULT_MODEL,
    "claude-sonnet-5":          DEFAULT_MODEL,
}

def update_model_map(backend_model: str):
    """一键更新所有别名指向新的后端模型"""
    for key in MODEL_MAP:
        MODEL_MAP[key] = backend_model
```

### 4. 自动生成配置脚本

`core/generate-litellm-config.py` — 在以下时机自动调用：

- `proxy-tool switch litellm` — 切换到 LiteLLM 模式时
- `start-litellm.sh` — 手动启动 LiteLLM 时

脚本工作流程：
1. 检测端口 9070 上运行的后端
2. 通过 `/v1/models` 获取后端提供的模型名
3. 用检测到的模型名替换模板中的 `{{BACKEND_MODEL}}`
4. 生成最终的 `litellm-proxy-config.yaml`

---

## 二、文件改动概览

| 文件 | 改动 | 行数变化 |
|------|------|:--------:|
| `proxy-switch/litellm-proxy-config.template.yaml` | 22 条→3 条通配符 | -260 |
| `proxy-switch/litellm-proxy-config.yaml` | 同上（已生成版本） | -270 |
| `proxy-switch/cc-switch-proxy.py` | 改用共享 model_mapping | +22 |
| `proxy-switch/core/model_mapping.py` | 扩展到 22 个别名 | +25 |
| **合计** | **4 个文件** | **-508 +69** |

---

## 三、未来开机启动后应该是什么样的

### 预期链路

```
Claude Code (Agent)
    ↓ model: "claude-opus-4-8"
    ↓ API key: sk-litellm-proxy
    ↓ BASE_URL: http://localhost:15721
    ↓
LiteLLM Proxy (:15721)
    ↓ 收到请求: model=claude-opus-4-8
    ↓ 匹配 model_name: claude-*
    ↓ 替换为: openai/{{BACKEND_MODEL}}
    ↓ 转换格式 (Anthropic ↔ OpenAI)
    ↓
推理引擎 (:9070)
    ↓ vLLM / llama-server / 其他
    ↓ 运行真实模型
```

### 开机启动流程（5 步）

```
1. systemd 启动推理引擎 (vllm-fp8.service / qwen35b.service)
   → 端口 9070 上线

2. systemd 启动 LiteLLM (cc-switch-proxy.service)
   → 端口 15721 上线
   → proxy-tool switch litellm 自动生成配置
   → 检测端口 9070 上的后端模型名
   → 替换模板 {{BACKEND_MODEL}}

3. Agent (Claude Code) 连接
   → ANTHROPIC_BASE_URL=http://localhost:15721
   → 发送请求: model=claude-opus-4-8
   → LiteLLM 路由到实际后端模型

4. 如需切换后端模型：
   → 停止当前模型
   → 启动新模型（端口 9070）
   → 重新生成 LiteLLM 配置: python3 core/generate-litellm-config.py
   → 或重启 LiteLLM: proxy-tool restart

5. 验证链路：
   curl -H 'Authorization: Bearer sk-litellm-proxy' \
        http://localhost:15721/v1/models
   → 应返回 3 个模型: claude-*, 实际模型名, fast
```

### 当前启用的 systemd 服务

```
cc-switch-proxy.service     → LiteLLM (15721)          ✅ 已启用
vllm-fp8.service            → vLLM (9070)              ✅ 已启用
qwen35b.service             → llama-server (9070)      ❌ 已禁用
```

**注意**: 推理引擎 (vLLM / llama-server) 和 LiteLLM 是**独立启动**的。LiteLLM 启动时自动检测后端模型，不需要额外的配置步骤。

---

## 四、常见操作

```bash
# 查看当前代理模式
proxy-tool status

# 切换到 LiteLLM 模式（自动检测后端）
proxy-tool switch litellm

# 切换到 cc-switch 模式
proxy-tool switch cc-switch

# 查看 LiteLLM 日志
proxy-tool logs

# 手动生成 LiteLLM 配置（如果换了后端）
cd ~/deploy/proxy-switch
python3 core/generate-litellm-config.py

# 停止当前推理引擎，启动另一个
vllm_fp8 stop
vllm_fp8 start           # 启动 vLLM + Qwen3.6-27B-FP8
# 然后: proxy-tool switch litellm
```

---

## 五、相关文件

| 文件路径 | 说明 |
|----------|------|
| `proxy-switch/litellm-proxy-config.yaml` | LiteLLM 当前生效配置 |
| `proxy-switch/litellm-proxy-config.template.yaml` | 配置模板 (`{{BACKEND_MODEL}}` 占位符) |
| `proxy-switch/core/model_mapping.py` | 模型映射单一数据源 |
| `proxy-switch/core/generate-litellm-config.py` | 配置自动生成脚本 |
| `proxy-switch/core/backend_detect.py` | 后端自动检测模块 |
| `proxy-switch/cc-switch-proxy.py` | cc-switch 代理 (使用 model_mapping.py) |
| `proxy-switch/proxy-tool/proxy-tool` | 代理模式切换 CLI |
