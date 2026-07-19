# PRD: 模型部署自动注册 — 动态 LiteLLM 路由

> 版本: 1.0
> 日期: 2026-07-14
> 状态: Draft
> 负责人: Xuefei Zhang

---

## 1. 问题陈述

### 1.1 当前行为

用户通过 `qwen35-9b start` 部署新模型后：
- ✅ 后端 vLLM/llama-server 在 `:9070` 上启动
- ✅ E2E 测试通过（直连 `:9070/v1`，model name 匹配）
- ❌ Claude Code 访问 `:15721` → 404 `The model Qwen3.6-27B-FP8 does not exist`
- ❌ OMP 访问 `:15721` → 404 或模型名不匹配

### 1.2 根因

系统存在两条独立链路：

**链路 A（已实现）** — LiteLLM 侧的动态检测与映射：

```
start-litellm.sh:117
  → generate-litellm-config.py
    → auto-scan port 9070-9090
    → query /v1/models → 获取当前 model name
    → 替换 template.yaml 中的 __CURRENT_MODEL__ / {{BACKEND_PORT}}
    → 写入 litellm-proxy-config.yaml
    → 启动 LiteLLM
```

**链路 B（缺失）** — 部署脚本没有触发链路 A：

```bash
# qwen35-9b-prod/qwen35-9b start:
#   [3/5] systemd start qwen35-9b
#   [4/5] 等待 vLLM 就绪
#   [5/5] 打印 "LiteLLM : http://localhost:15721/v1"  ← 只是打印
#   ⚠ 没有调用 start-litellm.sh 或 generate-litellm-config.py
```

### 1.3 影响矩阵

| 部署的模型 | 后端 served model | LiteLLM config 中的 model | 结果 |
|---|---|---|---|
| vllm-prod | `Qwen3.6-27B-FP8` | `Qwen3.6-27B-FP8` | ✅ 匹配 |
| qwen35-9b | `Qwen3.5-9B` | `Qwen3.6-27B-FP8`（未更新） | ❌ 404 |
| qwen35b | `Qwen3.6-35B-GGUF` (llama-server) | `Qwen3.6-27B-FP8`（未更新） | ❌ 404 |
| qwen25-14b-1m | `Qwen2.5-14B-Instruct-1M` | `Qwen3.6-27B-FP8`（未更新） | ❌ 404 |
| qwopus | `Qwen3.6-27B-FP8` (vllm-prod alias) | `Qwen3.6-27B-FP8` | ✅ 匹配 |

---

## 2. 目标

### 2.1 In Scope

1. **部署后自动触发 LiteLLM 配置更新** — 所有模型部署脚本在 `wait-for-ready` 成功后，自动调用 `generate-litellm-config.py` 更新 `litellm-proxy-config.yaml`
2. **动态启动/重启 LiteLLM** — 如果 LiteLLM 未运行则启动；如果已运行且 model name 变更则热重载（或优雅重启）
3. **E2E 测试增加 proxy 层验证** — 在 `e2e-test-config/*.yaml` 中增加 `proxy.enabled: true` 的测试路径，验证完整链路

### 2.2 Out of Scope

- cc-switch-proxy 的重构（作为 v2 处理）
- OMP 模型发现缓存机制（OMP 侧需要独立适配）
- 多后端同时部署（所有模型共享 `:9070`，互斥部署）

---

## 3. 技术设计

### 3.1 新增模块: `deploy-lib/litellm-register.sh`

**位置**: `/home/xuefeiz2/deploy/deploy-lib/litellm-register.sh`

**职责**: 部署后注册模型到 LiteLLM

**接口**:
```bash
# 用法:
#   source deploy-lib/litellm-register.sh
#   register_litellm <backend_port> <restart_litellm_if_needed>

register_litellm <port: int> [restart: bool] → exit 0 on success, exit 1 on failure
```

**行为**:

```
register_litellm(9070, true)
  1. 运行 generate-litellm-config.py --port 9070
     → 从后端 /v1/models 获取 model name
     → 替换 template.yaml 中的 __CURRENT_MODEL__ / {{BACKEND_PORT}}
     → 写入 litellm-proxy-config.yaml
  2. 检查当前 :15721 上的进程类型
     a. 如果是 LiteLLM → 比较 config 是否变更
        - 已变更 → 优雅重启 LiteLLM (SIGTERM → wait → start)
        - 未变更 → 跳过
     b. 如果不是 LiteLLM (或端口空闲) → 启动 LiteLLM
        → start-litellm.sh --force
  3. 验证 /v1/models 端点返回的 model name 与后端一致
     → 不一致 → 记录 warning，返回 exit 0（非致命）
     → 一致 → exit 0
```

**错误处理**:
- `generate-litellm-config.py` 失败 → exit 1（部署失败）
- LiteLLM 启动失败 → exit 1（部署失败）
- 配置变更后 LiteLLM 启动后 model name 不匹配 → exit 0 + warning（非致命，可能 LiteLLM 仍在加载）

### 3.2 部署脚本集成

**修改文件**:
- `/home/xuefeiz2/deploy/qwen35-9b-prod/qwen35-9b`
- `/home/xuefeiz2/deploy/qwen35b-prod/qwen35b`
- `/home/xuefeiz2/deploy/qwen25-14b-1m-prod/qwen25-14b-1m`
- `/home/xuefeiz2/deploy/qwopus-prod/qwopus`
- `/home/xuefeiz2/deploy/nvfp4-prod/nvfp4`
- `/home/xuefeiz2/deploy/vllm-prod/vllm_fp8`

**集成点**: 每个脚本的 `start()` 函数，在 `[4/5] vLLM ready` 成功后：

```bash
# 现有代码:
echo " [4/5] vLLM ready on :${PORT} (${elapsed}s) ✓"

# 新增代码:
echo " [4/5] vLLM ready on :${PORT} (${elapsed}s) ✓"
echo " [5/5] Registering with LiteLLM ..."
source ~/deploy/deploy-lib/litellm-register.sh
register_litellm "$PORT" true
if [ $? -ne 0 ]; then
    echo " [5/5] LiteLLM registration failed (non-fatal) ⚠"
else
    echo " [5/5] LiteLLM registration done ✓"
fi
```

**步骤编号调整**: 原 `[5/5] Done` → `[6/6] Done`（如果 LiteLLM 注册成功），或 `[5/5] Done`（如果非致命失败）。

### 3.3 E2E 测试增强

**修改文件**: `/home/xuefeiz2/deploy/model-deploy/e2e-test-config/*.yaml`

**新增测试路径**: 为每个 profile 增加 proxy 层测试：

```yaml
# 新增字段
deploy:
  proxy:
    enabled: true           # ← 改为 true
    type: litellm
    port: 15721

tests:
  openai_chat:
    # 现有: 直连后端 (Step 2)
    - name: direct-backend
      request:
        api_base: http://localhost:9070/v1
        model: Qwen3.5-9B

    # 新增: 通过 proxy 层
    - name: via-proxy
      request:
        api_base: http://localhost:15721/v1
        api_key: sk-litellm-proxy
        model: Qwen3.6-27B-FP8   # ← 模拟客户端发送的硬编码模型名
```

**修改 `e2e-test.py`**: 当 `proxy.enabled: true` 时：
1. 启动 proxy 层（使用 `start_proxy()`）
2. 等待 proxy 就绪
3. 运行 proxy 路径的测试用例

### 3.4 配置模板修正

**修改文件**: `proxy-switch/litellm-proxy-config.template.yaml`

当前模板使用 `Qwen3.6-27B-FP8` 作为 `model_name`（硬编码的客户端别名），这是正确的。需要确认 `generate-litellm-config.py` 的替换逻辑正确：

```python
# generate-litellm-config.py:81-82
primary_model = model_names[0]
content = content.replace("__CURRENT_MODEL__", primary_model)
```

模板中 `model: openai/__CURRENT_MODEL__` 将被替换为 `model: openai/Qwen3.5-9B` 等实际模型名。

**确认**: 这个替换逻辑是正确的，不需要修改。

---

## 4. 架构变更

### 4.1 部署后数据流

```
部署脚本 start()
  │
  ├── [3/5] systemd start {service}
  ├── [4/5] wait-for-ready :9070/v1/models  ✓
  │
  ▼
register_litellm(9070, true)
  │
  ├── generate-litellm-config.py --port 9070
  │     │
  │     ├── auto-scan 9070-9090
  │     ├── query http://localhost:9070/v1/models
  │     │     → ["Qwen3.5-9B"]  ← 动态获取
  │     ├── replace __CURRENT_MODEL__ → "Qwen3.5-9B"
  │     ├── replace {{BACKEND_PORT}} → "9070"
  │     └── write litellm-proxy-config.yaml
  │
  ├── 检查 :15721 上的 LiteLLM 进程
  │     ├── 未运行 → start-litellm.sh --force
  │     └── 已运行 → 比较 config → 如变更则优雅重启
  │
  ▼
LiteLLM 启动/重载完成
  │
  ▼
验证 /v1/models 返回 Qwen3.5-9B
  │
  ▼
[6/6] Done ✓
```

### 4.2 客户端请求链路（修复后）

```
Claude Code (model: Qwen3.6-27B-FP8)
  │
  │ HTTP POST /v1/messages (Anthropic API)
  ▼
LiteLLM (:15721)
  │
  │ 匹配 model_name: 'Qwen3.6-27B-FP8' (litellm-proxy-config.yaml 中的固定别名)
  │ 重写 model → openai/Qwen3.5-9B  ← 动态获取的实际模型名
  │ api_base → http://localhost:9070/v1
  ▼
vLLM (:9070)
  │
  │ --served-model-name Qwen3.5-9B
  │ 请求中的 model: Qwen3.5-9B
  │ 匹配! → 处理请求 ✓
```

---

## 5. 实现计划

### Phase 1: 共享模块 (1h)

- [ ] 创建 `deploy-lib/litellm-register.sh`
- [ ] 单元测试: mock 后端 + 验证 config 生成
- [ ] 单元测试: mock LiteLLM 已运行 + 验证热重载

### Phase 2: 部署脚本集成 (2h)

- [ ] `qwen35-9b-prod/qwen35-9b start` → 注册 LiteLLM
- [ ] `qwen35b-prod/qwen35b start` → 注册 LiteLLM
- [ ] `qwen25-14b-1m-prod/qwen25-14b-1m start` → 注册 LiteLLM
- [ ] `qwopus-prod/qwopus start` → 注册 LiteLLM
- [ ] `nvfp4-prod/nvfp4 start` → 注册 LiteLLM
- [ ] `vllm-prod/vllm_fp8 start` → 注册 LiteLLM
- [ ] 验证所有脚本的 `start/stop/restart/status` 行为不变

### Phase 3: E2E 测试增强 (2h)

- [ ] `e2e-test.py` 支持 `proxy.enabled: true` 模式
- [ ] 为 `qwen35-9b-prod.yaml` 增加 proxy 路径测试
- [ ] 为 `qwen35b-prod.yaml` 增加 proxy 路径测试
- [ ] 为 `qwen25-14b-1m-prod.yaml` 增加 proxy 路径测试
- [ ] 验证 E2E 测试中 proxy 路径 404 被修复

### Phase 4: 文档 (0.5h)

- [ ] 更新 `deploy/lib/README.md` 说明注册机制
- [ ] 更新 `docs/deploy-ops-guide.md` 说明部署后的验证步骤

---

## 6. 风险和缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| `generate-litellm-config.py` 超时（后端启动慢） | 部署失败 | wait-for-ready 已确认后端就绪，理论上不会超时 |
| LiteLLM 重启导致短暂服务中断 | Claude Code/OMP 请求失败 | RestartSec 3-5s；客户端重试机制 |
| 多个部署脚本同时注册 | config 竞争写入 | 互斥部署（同一端口），串行执行 |
| LiteLLM 启动失败 | 部署成功但客户端不可用 | 非致命错误：exit 0 + warning；不阻断部署 |

---

## 7. 验收标准

1. **功能验收**: 部署任意模型后，Claude Code 和 OMP 都能通过 `:15721` 正常对话
2. **回归验收**: 原有 `vllm-prod` 部署不受影响（向后兼容）
3. **测试验收**: E2E 测试中 `proxy.enabled: true` 路径全部通过
4. **操作验收**: `qwen35-9b restart` → 验证 Claude Code 能正常对话
5. **日志验收**: 部署日志中包含 "LiteLLM registration done ✓" 步骤
