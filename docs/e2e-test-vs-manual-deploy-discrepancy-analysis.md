# E2E 测试通过 vs 人工部署失败 — 根因分析报告

> 生成日期: 2026-07-14
> 基于: `manual_deploy_test_result.log` + 全量代码 trace

---

## 1. 执行摘要

**核心结论**: E2E 测试框架 (`e2e-test.py`) 和人工部署在 **proxy routing 层** 存在根本差异，导致测试通过但实际不可用。

| 维度 | E2E 测试 | 人工部署 |
|------|----------|----------|
| 请求路径 | 直连后端 `:9070/v1` | 经过 LiteLLM `:15721/v1` |
| model 字段 | 测试 config 中指定的名称（如 `Qwen3.5-9B`） | 客户端发送的名称（如 `Qwen3.6-27B-FP8`） |
| model 重写 | **无**（跳过 proxy 层） | LiteLLM catch-all `*` → 重写为 `openai/Qwen3.6-27B-FP8` |
| 后端 served model | `Qwen3.5-9B`（新部署） | 仍然是 `Qwen3.5-9B` |
| 结果 | ✅ 请求中的 model 与后端匹配 | ❌ LiteLLM 重写后的 model 与后端不匹配 |

---

## 2. 三个异常模型的详细分析

### 2.1 千问 35-9B (Qwen3.5-9B) — Claude Code 和 OMP 都不工作

#### 日志证据

```
➜ ~ qwen35-9b start
  [4/5] vLLM ready on :9070 (121s)            ✓
  Qwen3.5-9B is ready!
  vLLM    : http://localhost:9070/v1

   但是用 omp 遇到如下错误:
   Error: 404 The model Qwen3.6-27B-FP8 does not exist.

   用 claudecode 报错:
   > hi
   ● There's an issue with the selected model (Qwen3.6-27B-FP8). It may not exist or you may not have access to it.
```

#### 代码 Trace

**1. 后端部署**: `qwen35-9b-prod/start.sh:63`

```bash
--served-model-name Qwen3.5-9B \
```

后端注册模型名为 `Qwen3.5-9B`。验证: `curl http://localhost:9070/v1/models` 返回的列表中只有 `Qwen3.5-9B`。

**2. E2E 测试路径** (`model-deploy/e2e-test-config/qwen35-9b-prod.yaml:21-52`)

```yaml
proxy:
  enabled: false          # ← 关键: 不启动 proxy 层
tests:
  openai_chat:
    - name: basic-chat
      request:
        model: Qwen3.5-9B  # ← 请求的 model 与后端 served model 一致
```

测试直连 `:9070/v1`，model 字段为 `Qwen3.5-9B`，后端返回正常 → ✅ **测试通过但只验证了后端本身**。

**3. Claude Code 路径** (`~/.claude/settings.json`)

```json
{
  "ANTHROPIC_BASE_URL": "http://127.0.0.1:15721",
  "model": "Qwen3.6-27B-FP8"   ← Claude Code 硬编码的模型名
}
```

Claude Code 发送请求到 `:15721`（LiteLLM），LiteLLM 配置 (`litellm-proxy-config.yaml`)：

```yaml
# Route 3: Catch-all
- model_name: '*'
  litellm_params:
    model: openai/Qwen3.6-27B-FP8    # ← LiteLLM 重写所有未匹配请求
    api_base: http://localhost:9070/v1
```

LiteLLM 收到 `model: Qwen3.6-27B-FP8`（来自 Claude Code 的 `.claude/settings.json`），匹配 `*` 通配符，重写 `litellm_params.model` 为 `openai/Qwen3.6-27B-FP8`，转发到 `:9070/v1`。但后端注册的 model name 是 `Qwen3.5-9B`，不是 `Qwen3.6-27B-FP8` → vLLM 返回 **404 Not Found**。

**5. OMP 路径**: OMP 通过 `:15721` 访问 proxy 层（LiteLLM 或 cc-switch-proxy），同样遭遇 model name 不匹配 → 404。

#### 根因

**E2E 测试完全绕过了 proxy 层**（`proxy.enabled: false`），只验证了后端 vLLM 能否正常启动和响应。但人工部署时，Claude Code / OMP 通过 proxy 层 (`:15721`) 访问，proxy 层将请求重写为 `Qwen3.6-27B-FP8`（fallback 或 catch-all），而当前后端注册的 model name 已变为 `Qwen3.5-9B`。

---

### 2.2 千问 2.5-14B-mini (Qwen2.5-14B-Instruct-1M) — 部署 Timeout

#### 日志证据

```
➜  deploy  qwen25-14b-1m start
  [3/5] systemd start              ✓
  TIMEOUT after 300s - vLLM failed to start
```

用户确认: 启动前 GPU 显存已清空（仅剩 ~600MB），9070 端口空闲。启动过程中显存占到了 **50+ GB**。

#### 代码 Trace

**1. E2E 测试配置** (`model-deploy/e2e-test-config/qwen25-14b-1m-prod.yaml`)

```yaml
deploy:
  gpu-memory-utilization: 0.55      # ← 只分配 ~53 GB (0.55 × 96 GB)
  max-model-len: 131072             # ← 128K context
  kv-cache-dtype: fp8               # ← FP8 KV cache
  timeout_seconds: 300              # ← 300s 超时

offload:
  stop_systemd_service: vllm-fp8    # ← E2E 测试会停掉 vllm-prod 生产服务
```

**2. 手动部署脚本** (`qwen25-14b-1m-prod/start.sh`)

```bash
vllm serve "$MODEL" \
  --gpu-memory-utilization 0.55 \
  --max-model-len 131072 \
  --kv-cache-dtype fp8 \
  --timeout 300 \
  ...
```

**3. 显存分析**

| 项目 | 显存占用 |
|------|----------|
| GPU 总显存 | 96 GB |
| 其他进程 | ~0.6 GB |
| 14B BF16 权重 | ~28 GB |
| KV cache (0.55 利用率预留) | ~24 GB |
| **理论可用** | ~53 GB |
| **实际占用 (timeout 时)** | **50+ GB** |

**关键发现**: 50+ GB 接近 GPU 总显存减去权重的余量。但 vLLM 在启动时还需要加载模型权重到显存、构建 attention 结构、初始化 KV cache pool。**`gpu-memory-utilization=0.55` 在启动过程中可能不够** — vLLM 的 Memory Scheduler 在加载阶段会暂时分配超出 utilization 限制的资源。

**4. 为什么 timeout？**

`qwen25-14b-1m-prod/e2e-test.sh` → 调用 `e2e-test.py --profile qwen25-14b-1m-prod`。

E2E 测试的 `wait_for_model()` (`e2e-test.py:941`) 轮询 `:9070/v1/models`，300s 超时。

从日志看，GPU 显存占到了 50+ GB 但仍然 timeout，说明 **vLLM 加载过程卡在了某个阶段**（可能是 OOM killer 介入导致进程被杀或僵死，也可能是 vLLM 内部锁等待）。

#### 根因

**这不是 E2E 测试与人工部署的差异**，而是一个纯粹的 **资源不足** 问题：

1. 14B BF16 模型 + FP8 KV cache 在 96GB GPU 上需要仔细调配
2. `gpu-memory-utilization=0.55` 可能过高（导致剩余显存不足以完成初始化）或过低（导致 KV cache 容量不够）
3. timeout 300s 可能不足以完成模型加载（取决于磁盘 I/O 速度）
4. 50+ GB 显存占用说明模型已部分加载，但 vLLM 可能在 Memory Allocator 阶段失败

**注意**: E2E 测试可能因为 `fail_safe.stop_systemd_service: vllm-fp8` 停掉了生产服务后释放了更多资源，而人工测试时可能有其他进程占用显存。

---

### 2.3 千问 35B-Claude 3 (Qwen3.6-35B-A3B-GGUF via llama-server) — Claude Code 工作，OMP 不工作

#### 日志证据

```
➜  qwen35b start
  [3/3] llama-server ready on :9070 (33s)  ✓
  Qwen3.6-35B-A3B-GGUF is ready!
  llama : http://localhost:9070/v1
  LiteLLM : http://localhost:15721/v1

  π > ● Qwen3.6-27B (vLLM)  • ● high > ~/deploy > ...
```

**Claude Code 能正常回复**（"Hi! How can you help you today?"），但 OMP 报错。

#### 代码 Trace

**1. 后端部署**: `qwen35b-prod/start.sh` 使用 `llama-server`，没有 `--served-model-name` 参数。

llama-server 的 `/v1/models` 端点返回的 model name 为 GGUF 文件名：`Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf`。

**2. Claude Code 路径**

Claude Code 请求 `:15721`。此时 LiteLLM 可能已运行（通过 `start-litellm.sh` 启动过），也可能只有 cc-switch-proxy。取决于哪个进程占用了 15721 端口。

**3. cc-switch-proxy 路径**

cc-switch-proxy 的 `resolve_model()` (`cc-switch-proxy.py:89`)：

```python
def resolve_model(requested_model):
    return MODEL_MAP.get(requested_model, DEFAULT_MODEL)
```

Claude Code 发送的 model 名来自 `.claude/settings.json`：`Qwen3.6-27B-FP8`。这个名称不在 `MODEL_MAP` 中 → 回退到 `DEFAULT_MODEL`：

```python
# model_mapping.py:11
DEFAULT_MODEL = "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"
```

cc-switch-proxy 将 `Qwen3.6-27B-FP8` 重写为 `Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf`，转发到 `:9070`（llama-server）。

**关键**: llama-server 不校验 model name！它只接受 `/v1/chat/completions` 请求，忽略 `model` 字段（或将其作为日志记录），直接返回推理结果。因此 **Claude Code 正常工作**。

**3. OMP 路径**

OMP 的行为取决于它的模型发现逻辑。OMP 错误提示 `Qwen3.6-27B (vLLM)`，说明 OMP 认为后端是 vLLM 服务。

OMP 可能直接访问 `:9070/v1/models` 获取模型列表，发现 model name 是 `Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf`，与 OMP 内部注册的 `Qwen3.6-27B` 不匹配。

或者 OMP 通过 LiteLLM `:15721` 获取模型列表，LiteLLM 返回 `Qwen3.6-27B-FP8`（因为 LiteLLM 的配置是硬编码的），但实际后端是 llama-server 而非 vLLM → 协议不匹配。

**4. LiteLLM 配置与 llama-server 的后端不兼容**

`litellm-proxy-config.yaml` 中所有路由的 `api_base` 都是 `http://localhost:9070/v1`，`model` 都是 `openai/Qwen3.6-27B-FP8`。但当前 `:9070` 上运行的是 llama-server，不是 vLLM。

LiteLLM 使用 `openai/Qwen3.6-27B-FP8` 格式发送请求给 llama-server。llama-server 的 OpenAI-compatible API 能部分兼容，但 `openai/` 前缀可能被 llama-server 的 tokenizer 处理时引发问题。

#### 根因

1. **cc-switch-proxy 的 fallback 机制** (`DEFAULT_MODEL`) 恰好匹配了 llama-server 的 GGUF 文件名，所以 Claude Code 能通过 proxy 正常工作
2. **LiteLLM 配置是硬编码指向 vLLM 后端的**，没有随 llama-server 部署自动更新
3. OMP 的模型发现逻辑期望 `Qwen3.6-27B`（vLLM 模型名），但实际后端是 llama-server + GGUF 模型名，导致名称不匹配
4. **部署脚本不触发 proxy 层更新**: `qwen35b start` 只启动 llama-server，不通知 proxy 层后端已切换。proxy 层仍保留上次部署（vllm-prod）时的配置。

---

## 3. E2E 测试为何能"通过" — 测试框架的盲区

### 3.1 测试路径与真实路径的根本差异

```
E2E 测试路径:
  e2e-test.py → 直连 http://localhost:{PORT}/v1/chat/completions
                → model: {test_config.model_name}
                → 后端直接处理
                → ✅ 只要后端能启动且接受该 model name，就 PASS

人工部署路径:
  Claude Code/OMP → http://127.0.0.1:15721/v1
                    → LiteLLM/cc-switch-proxy
                      → model 重写 / 路由转发
                    → http://localhost:9070/v1
                    → 后端 (可能已被切换)
                    → ❌ model name 不匹配 → 404
```

### 3.2 E2E 测试配置中的 `proxy.enabled: false`

所有三个异常模型的 e2e 配置都有：

| 模型 | proxy.enabled | 说明 |
|------|---------------|------|
| `qwen35-9b-prod` | `false` | 不启动 proxy，直连后端 |
| `qwen25-14b-1m-prod` | `false` | 同上 |
| `qwen35b-prod` | `false` | 同上 |

这意味着 E2E 测试 **从未验证过 proxy routing 层**。测试只验证了：

1. ✅ 后端进程能启动
2. ✅ `/v1/models` 端点可访问
3. ✅ `/v1/chat/completions` 能返回非空响应
4. ❌ LiteLLM/cc-switch-proxy 能否正确路由到新模型
5. ❌ Claude Code 能否通过 proxy 正常对话
6. ❌ OMP 能否发现新模型
7. ❌ model name 别名映射是否正确

### 3.3 E2E 测试的另一个盲区: 测试的 model name

E2E 测试请求中的 `model` 字段来自 `e2e-test-config/{profile}.yaml`：

```yaml
tests:
  openai_chat:
    - request:
        model: Qwen3.5-9B      # ← 这个名称必须与后端 --served-model-name 一致
```

如果测试 config 中的 model name 与后端的 `--served-model-name` 一致，测试就能通过。但 **这个 model name 与客户端（Claude Code/OMP）实际发送的 model name 完全不同**。

---

## 4. 根因总结

### 🔑 核心发现: 模型部署脚本不触发 LiteLLM 配置更新

**这是最关键的缺失链路**。系统存在两套脚本：

**A. 能正确更新 LiteLLM 的脚本**: `proxy-switch/start-litellm.sh`

```bash
# start-litellm.sh:117
python3 "${SCRIPT_DIR}/core/generate-litellm-config.py" \
  --template "${TEMPLATE}" --output "${CONFIG}"
```

`generate-litellm-config.py` 会：
1. auto-scan 端口 9070-9090，检测后端
2. 查询 `http://localhost:{port}/v1/models` 获取当前 model name
3. 将 `__CURRENT_MODEL__` 替换为实际模型名，`{{BACKEND_PORT}}` 替换为实际端口
4. 生成 `litellm-proxy-config.yaml`

**B. 实际使用的部署脚本**: `qwen35-9b-prod/qwen35-9b`、`qwen35b-prod/qwen35b` 等

```bash
# qwen35-9b-prod/qwen35-9b: start()
# 只做以下事情：
# [1/5] 检查是否已运行
# [2/5] 检查端口
# [3/5] systemd start qwen35-9b
# [4/5] 等待 vLLM 就绪
# [5/5] 打印 "LiteLLM : http://localhost:15721/v1"  ← 只是打印，不启动/更新 LiteLLM
```

**grep 证据**: 所有三个模型部署脚本中，**没有任何一个调用了 `start-litellm.sh` 或 `generate-litellm-config.py`**。

```bash
# 在 qwen35-9b-prod/ 中:
grep -rn "litellm\|generate-litellm\|start-litellm" → 无匹配

# 在 qwen35b-prod/ 中:
grep -rn "litellm\|generate-litellm\|start-litellm" → 无匹配

# 在 qwen25-14b-1m-prod/ 中:
grep -rn "litellm\|generate-litellm\|start-litellm" → 无匹配
```

**结果**: 无论部署什么模型，`litellm-proxy-config.yaml` 永远停留在最后一次 `start-litellm.sh` 运行时的状态（硬编码 `Qwen3.6-27B-FP8`）。

### 问题 1: LiteLLM 配置的模型名与当前后端不匹配（核心问题）

**文件**: `proxy-switch/litellm-proxy-config.yaml`

```yaml
model_list:
  - model_name: 'Qwen3.6-27B-FP8'        # ← 硬编码的模型名
    litellm_params:
      model: openai/Qwen3.6-27B-FP8      # ← 指向 vLLM 后端
      api_base: http://localhost:9070/v1
  - model_name: '*'
    litellm_params:
      model: openai/Qwen3.6-27B-FP8      # ← catch-all 也指向同一模型
```

**问题**: 无论部署什么模型，LiteLLM 配置永远硬编码 `Qwen3.6-27B-FP8`。当后端切换到 Qwen3.5-9B、Qwen3.6-35B-GGUF 等模型时，`--served-model-name` 也随之改变，但 LiteLLM 的 rewrite 规则仍然指向旧的 model name。

### 问题 2: 没有 per-deployment 的 LiteLLM 配置联动

每个模型部署（`qwen35-9b-prod/`, `qwen35b-prod/`, `qwen25-14b-1m-prod/`）都有自己的 start 脚本和 systemd 服务，但 **部署脚本和 LiteLLM 之间没有联动机制**。

- `qwen35-9b-prod/qwen35-9b start` → 只启动 systemd qwen35-9b.service，不更新 LiteLLM
- `qwen35b-prod/qwen35b start` → 只启动 systemd qwen35b.service，不更新 LiteLLM
- 只有手动执行 `./proxy-switch/start-litellm.sh` 才会更新配置并重启 LiteLLM

**vllm-prod 部署是唯一例外**: 因为 vllm-prod 的 systemd service `cc-switch-proxy.service` 直接运行 cc-switch-proxy.py（不是 LiteLLM），而 cc-switch-proxy 的 `DEFAULT_MODEL` 通过 `model_mapping.py` 硬编码为 `Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf`。

### 问题 3: cc-switch-proxy 的 fallback 机制是"侥幸"

`model_mapping.py`:

```python
DEFAULT_MODEL = "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"
```

当 cc-switch-proxy 收到未映射的 model name 时，fallback 到 `DEFAULT_MODEL`。这个值恰好与 llama-server (qwen35b) 的 GGUF 文件名一致，所以 Claude Code 能工作。但对其他模型（如 Qwen3.5-9B），fallback 到的 model name 与后端不匹配 → 404。

### 问题 4: E2E 测试缺少 proxy 层验证

所有 e2e 配置 `proxy.enabled: false`，测试完全跳过 proxy 层。
- qwen35-9b 部署 → 后端 served model 变为 `Qwen3.5-9B`，但 LiteLLM 仍重写为 `Qwen3.6-27B-FP8` ❌
- qwen35b 部署 → 后端变为 llama-server，LiteLLM 配置不变 ❌

### 问题 3: cc-switch-proxy 的 fallback 机制是"侥幸"

`model_mapping.py`:

```python
DEFAULT_MODEL = "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"
```

当 cc-switch-proxy 收到未映射的 model name 时，fallback 到 `DEFAULT_MODEL`。这个值恰好与 llama-server (qwen35b) 的 GGUF 文件名一致，所以 Claude Code 能工作。但对其他模型（如 Qwen3.5-9B），fallback 到的 model name 与后端不匹配 → 404。

### 问题 4: E2E 测试缺少 proxy 层验证

所有 e2e 配置 `proxy.enabled: false`，测试完全跳过 proxy 层。

---

## 5. 修复建议

### 建议 1: 使 LiteLLM 配置动态化（高优先级）

**当前**: `litellm-proxy-config.yaml` 硬编码 `Qwen3.6-27B-FP8`

**应改为**: 每个模型部署对应一份 LiteLLM 配置，或在部署时动态生成

```bash
# qwen35-9b-prod/start.sh 中
# 启动 vLLM 后，更新 LiteLLM 配置
vllm serve ... --served-model-name Qwen3.5-9B
# 然后更新 litellm-proxy-config.yaml 中的 model_name 和 api_base
```

### 建议 2: 每个模型部署的脚本中注册 model alias（中优先级）

在 `qwen35-9b-prod/qwen35-9b` 脚本的 start 流程中，启动 vLLM 后自动向 LiteLLM/cc-switch 注册新的 model alias。

### 建议 3: 增强 E2E 测试覆盖 proxy 层（高优先级）

修改 e2e 测试框架，增加 `proxy.enabled: true` 的测试路径，验证完整链路：

```yaml
# e2e-test-config/qwen35-9b-prod.yaml
proxy:
  enabled: true
  type: cc-switch
  port: 15721
tests:
  # 现有测试: 直连后端
  - request:
      api_base: http://localhost:9070/v1
      model: Qwen3.5-9B
  # 新增测试: 通过 proxy
  - request:
      api_base: http://localhost:15721/v1
      model: Qwen3.6-27B-FP8      # 模拟客户端发送的旧 model name
```

### 建议 4: 标准化 model name 映射（中优先级）

建立 `--served-model-name` 与 `DEFAULT_MODEL` / LiteLLM config 的自动同步机制，避免手动维护多个配置文件。

### 建议 5: qwen25-14b-1m 的 GPU 显存优化（独立问题）

`gpu-memory-utilization` 的取值需要针对 14B BF16 + 1M context 场景重新调优，可能需要 0.70-0.75 的范围，或降低 `max-model-len` 以减少 KV cache 占用。

---

## 6. 附录: 请求链路图

```
┌──────────────────────────────────────────────────────┐
│                    Claude Code / OMP                  │
│              model: "Qwen3.6-27B-FP8" (硬编码)        │
└────────────────────────┬─────────────────────────────┘
                         │ HTTP
                         ▼
┌──────────────────────────────────────────────────────┐
│              LiteLLM (port 15721)                     │
│  litellm-proxy-config.yaml:                           │
│    model_name: 'Qwen3.6-27B-FP8' → model: openai/... │
│    model_name: '*' → model: openai/Qwen3.6-27B-FP8   │
│  ⚠ 重写请求: model → "Qwen3.6-27B-FP8"               │
└────────────────────────┬─────────────────────────────┘
                         │ HTTP, model="Qwen3.6-27B-FP8"
                         ▼
┌──────────────────────────────────────────────────────┐
│              vLLM / llama-server (port 9070)          │
│  --served-model-name Qwen3.5-9B  (新部署)             │
│  ⚠ 后端注册的 model name ≠ LiteLLM 转发过来的 name    │
│  → 404: The model Qwen3.6-27B-FP8 does not exist     │
└──────────────────────────────────────────────────────┘

E2E 测试路径:
  e2e-test.py → 直连 :9070/v1, model="Qwen3.5-9B"
                → 后端直接处理, model 匹配 ✅
                → 不经过 LiteLLM, 不经过 proxy ❌
```
