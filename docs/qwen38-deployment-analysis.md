# Qwen3.8-27B 部署方案

> 生成时间: 2026-08-16
> 状态: **配置完成，等待部署窗口**
> 模型下载: ✅ 完成 (18 文件, 52GB)
> 配置生成: ✅ 完成
> 干跑验证: ⚠️ 无法与生产并行（显存不足），需停机窗口内验证

---

## 一、调研结论

### 1.1 vLLM 兼容性 — ✅ 已确认支持

**关键发现：** 当前生产环境使用的 vLLM 0.21.0 **已经原生支持** `Qwen3_5ForConditionalGeneration` 架构。

| 证据 | 详情 |
|------|------|
| 模型注册表 | `vllm/model_executor/models/registry.py` 第 550 行：`"Qwen3_5ForConditionalGeneration": ("qwen3_5", "Qwen3_5ForConditionalGeneration")` |
| 模型实现 | `vllm/model_executor/models/qwen3_5.py` — 完整的推理实现 |
| GDN Attention | `vllm/model_executor/layers/mamba/gdn_linear_attn.py` — Gated Delta Net 线性注意力实现 |
| Transformers 配置 | `vllm/transformers_utils/configs/qwen3_5.py` — 原生配置解析 |
| 支持的接口 | `SupportsEagle3`, `SupportsLoRA`, `SupportsPP`, `MultiModalEmbeddings` |

**结论：不需要升级 vLLM，不需要 SGLang，现有 vLLM 0.21.0 可以直接部署。**

### 1.2 SGLang — 暂不需要

项目中 `model.yaml` 的 engine type 注释提到了 `sglang` 作为预留选项，但：
- 模板系统（Jinja2）中没有 SGLang 的实现分支
- 没有 SGLang 相关的 venv 或目录
- vLLM 已经原生支持 Qwen3.8

**决策：本轮部署使用 vLLM 0.21.0，SGLang 作为未来引擎选项保留。**

### 1.3 GPU 内存 — ✅ 够用

| 项目 | 数值 |
|------|------|
| GPU 总显存 | 96 GB (RTX PRO 6000 Blackwell) |
| 模型 BF16 weights | ~54 GB (18 个 safetensors 文件) |
| vLLM gpu_memory_utilization | 0.70 → ~67 GB 可用 |
| KV cache (FP8) | 预留 ~10-15 GB |
| 剩余余量 | ~10-15 GB |

**结论：够用。与 Qwen3.6 最初部署全精度时的情况类似。**

---

## 二、当前架构现状

### 2.1 部署链路

```
Agent (Claude Code / Grok / OMP / OpenCode / Jcode)
    │
    ▼
LiteLLM Proxy (:15721)  ← 路由层，固定别名 "Qwen3.6-27B-FP8"
    │
    ▼
vLLM Backend (:9070)     ← 推理引擎，当前加载 Qwen3.6-27B-FP8
    │
    ▼
GPU (RTX PRO 6000, 96GB)
```

### 2.2 配置文件体系

| 文件 | 用途 | 修改方式 |
|------|------|---------|
| `model-deploy/models/vllm-prod.yaml` | 声明式配置（单一数据源） | 手写 YAML |
| `model-deploy/config.yaml` | 旧式运行时配置 | 应逐步淘汰 |
| `proxy-switch/profiles/vllm-prod.json` | 健康检查 profile | 生成器自动生成 |
| `proxy-switch/litellm-proxy-config.template.yaml` | LiteLLM 配置模板 | 固定别名 |
| `proxy-switch/litellm-proxy-config.yaml` | LiteLLM 实际配置 | 运行时生成 |
| `model-deploy/deploy-tui.py` | TUI 界面 | 直接部署入口 |

### 2.3 部署 TUI 功能

当前 TUI (`deploy-tui.py`) 已具备：
- ✅ Topology 视图（Agent → Proxy → Backend 全链路状态）
- ✅ GPU 实时监控（btop 风格）
- ✅ Profile 选择器（↑↓ 导航 + Enter 部署）
- ✅ 部署进度覆盖层（步骤级进度条）
- ✅ 交互式节点操作菜单
- ✅ 自动停止其他 profile 后启动新 profile

### 2.4 别名映射机制

**核心问题：** Agent → Proxy → Backend 三层中的模型名映射。

当前映射：
```
Agent 请求: "Qwen3.6-27B-FP8"  (写死在 Agent 配置中)
    │
    ▼
LiteLLM 路由: model_name: 'Qwen3.6-27B-FP8' → anthropic/__CURRENT_MODEL__
    │         (固定别名，不变)              (动态替换为后端模型名)
    ▼
vLLM 后端: served-model-name: "Qwen3.6-27B-FP8"
```

**关键规则（AGENTS.md 明确记录）：**
- `model_name: 'Qwen3.6-27B-FP8'` 是固定别名，Agent 用这个名字请求
- `__CURRENT_MODEL__` 是动态占位符，替换为后端 `/v1/models` 返回的模型名
- `anthropic/` 前缀 + `api_base` 无 `/v1` 后缀 = 必须配对修改

---

## 三、方案：Qwen3.8-27B 部署策略

### 3.1 核心决策

| 决策项 | 选择 | 理由 |
|--------|------|------|
| 推理引擎 | vLLM 0.21.0 (现有) | 原生支持 Qwen3_5ForConditionalGeneration |
| 精度 | BF16 (全精度) | 官方只提供 BF16，显存够用 |
| 部署方式 | 新 profile + TUI 切换 | 复用现有基础设施 |
| 别名策略 | **见 3.3 节** | 需要讨论 |
| 多模态 | 初始纯文本，vision 作为 stretch goal | Agent 场景暂不需要 |

### 3.2 部署架构

```
                    ┌─────────────────────────────────────┐
                    │         新 Profile: qwen38-prod      │
                    │                                     │
model-deploy/models/qwen38-prod.yaml  ← 声明式配置
        │
        ▼
generate-artifacts.py  ← 生成:
        ├── qwen38-prod/start.sh           (引擎入口)
        ├── qwen38-prod/services/vllm-qwen38.service  (systemd)
        ├── qwen38-prod/e2e-test.sh        (E2E 测试)
        ├── proxy-switch/profiles/qwen38-prod.json  (健康检查)
        └── model-deploy/config.yaml 条目  (运行时配置)
        │
        ▼
    qwen38-prod/qwen38  ← CLI 脚本 (手写)
        │
        ▼
    vLLM serve ~/models/Qwen3.8-27B  ← 加载 BF16 权重
```

### 3.3 别名策略 — 需要决策

**问题：** 升级后 LiteLLM 中的固定别名 `Qwen3.6-27B-FP8` 是否要改？

**方案 A：保持别名不变（推荐）**

```
Agent 请求: "Qwen3.6-27B-FP8"  (Agent 端无需修改)
    │
    ▼
LiteLLM: model_name: 'Qwen3.6-27B-FP8' → anthropic/Qwen3.8-27B
    │         (别名不变)                (指向新模型)
    ▼
vLLM: served-model-name: "Qwen3.8-27B"
```

优点：
- Agent 端零改动
- 回滚时无需修改别名
- 对 Agent 透明

缺点：
- 别名与实际模型不一致（但这是已有设计模式）

**方案 B：别名跟随升级**

```
Agent 请求: "Qwen3.8-27B"  (所有 Agent 需修改配置)
    │
    ▼
LiteLLM: model_name: 'Qwen3.8-27B' → anthropic/Qwen3.8-27B
    │         (别名更新)              (指向新模型)
    ▼
vLLM: served-model-name: "Qwen3.8-27B"
```

优点：
- 名实相符
- 更清晰

缺点：
- 所有 Agent 配置需同步修改（Claude Code, Grok, OMP, OpenCode, Jcode, broke）
- 回滚时需改回别名
- broke Agent 特别依赖旧模型名

**建议：方案 A**。理由：
1. 现有架构已经采用"固定别名 → 动态路由"模式
2. 回滚时无需改别名，降低回滚复杂度
3. 如果未来确认 3.8 完全替代 3.6，再做一次性别名迁移

### 3.4 模型切换流程（TUI 操作）

```
当前状态: vllm-prod 运行中 (Qwen3.6-27B-FP8)
         LiteLLM 路由: Qwen3.6-27B-FP8 → Qwen3.6-27B-FP8

步骤 1: TUI 中选择 qwen38-prod profile 并部署
        ├── 自动停止 vllm-prod (SIGTERM → SIGKILL)
        ├── 等待 port 9070 释放
        ├── 启动 qwen38-prod (vLLM serve Qwen3.8-27B)
        ├── 等待模型加载 (~60-120s)
        ├── 健康检查 /v1/models 确认
        ├── 重新注册 LiteLLM (generate config + restart)
        └── 路由验证 (发送真实请求)

步骤 2: 基本测试 (5 分钟内)
        ├── 后端健康: curl /v1/models, /metrics
        ├── 代理健康: curl /health, /v1/models
        ├── 基本推理: 发送 "hi" → 确认有回复
        ├── SSE 流式: 确认 stream 不中断
        └── Tool calling: 确认工具调用格式正确

步骤 3: 决策
        ├── 全部通过 → 保持 3.8 运行
        └── 任何失败 → 执行回滚
```

---

## 四、回滚机制

### 4.1 进程级回滚（用户指定）

```
触发条件:
  - 基本测试任何一项失败
  - 5 分钟超时未到但测试全部完成且失败
  - 5 分钟超时到达（不管测试是否完成）

回滚步骤:
  1. kill qwen38 vLLM 进程 (SIGTERM → sleep 2 → SIGKILL)
  2. 等待 port 9070 释放 (最多 10s)
  3. 启动 vllm-fp8 (Qwen3.6-27B-FP8)
  4. 等待模型加载 (~60-120s)
  5. 重新注册 LiteLLM (config 回滚 + restart)
  6. 路由验证
  7. 确认 port 9070 + 15721 均健康
```

### 4.2 超时策略

| 阶段 | 超时 | 行为 |
|------|------|------|
| 基本测试窗口 | 5 分钟 | 超时即触发回滚 |
| 回滚过程 | 5 分钟 | 超时则记录 escalation，不阻塞 |
| 模型加载 | 300s (现有) | vLLM 启动超时 |
| LiteLLM 启动 | 30s (现有) | 已有超时保护 |

**总计最坏情况：** 5min(测试) + 5min(回滚) = **10 分钟最大停机窗口**

### 4.3 回滚实现方式

**选项 1：独立脚本 `model-deploy/test-and-rollback.sh`**

```bash
#!/bin/bash
# test-and-rollback.sh — 带超时和自动回滚的模型测试
# 用法: timeout 300 bash test-and-rollback.sh qwen38-prod vllm-prod

NEW_PROFILE=$1
RESTORE_PROFILE=$2

trap 'rollback_to "$RESTORE_PROFILE"' EXIT INT TERM TIMEOUT

# 1. 基本测试
test_backend_health
test_proxy_health
test_basic_inference
test_streaming
test_tool_calling

# 2. 全部通过 → 成功退出
# 3. 任何失败 → trap 触发回滚
```

**选项 2：扩展现有 `e2e-test.sh` 模板**

在 `model.yaml` 中增加 `test_rollback` 配置段，生成器在 `e2e-test.sh` 中加入回滚逻辑。

**建议：选项 1**。理由：
- 简单、独立、不污染现有测试模板
- 可以在模型下载完成前先写好脚本
- 与现有的 `test-rollback-iterate.sh` 模式一致

---

## 五、测试策略

### 5.1 基本测试（5 分钟窗口内）

| 测试 | 方法 | 预期时间 | 通过标准 |
|------|------|---------|---------|
| 后端健康 | `curl /v1/models` | < 1s | 返回模型列表 |
| 后端 metrics | `curl /metrics` | < 1s | 返回 Prometheus 指标 |
| 代理健康 | `curl /health` (带 auth) | < 1s | 返回 healthy |
| 代理模型列表 | `curl /v1/models` (带 auth) | < 1s | 包含预期模型 |
| 基本推理 | POST `/v1/chat/completions` "hi" | < 30s | 返回非空内容 |
| SSE 流式 | POST stream=true | < 10s | 收到多个 SSE event |
| Tool calling | POST 含 tools 参数 | < 30s | 返回 tool_calls |
| Anthropic 格式 | POST `/v1/messages` | < 30s | 返回 content |

**基本测试总计：约 1-2 分钟（不含模型加载时间）**

### 5.2 完整测试（可选，不在 5 分钟窗口内）

| 测试 | 方法 | 预期时间 |
|------|------|---------|
| 多轮对话 | 3 轮上下文测试 | ~30s |
| Sub-agent 测试 | 启动 claude --print | ~2-3min |
| E2E Agent 测试 | Claude Code 完整流程 | ~5min |
| 各 Agent 兼容性 | Claude/Grok/OMP/OpenCode/Jcode | ~10min |

### 5.3 现有测试参考时间

基于 Qwen3.6 的测试经验：
- 模型加载：~60-120s
- 基本健康检查：~5s
- LiteLLM 注册 + 路由验证：~15s
- 基本推理测试：~30s
- **基本测试全流程：约 2-3 分钟**

---

## 六、实施步骤

### Phase 0: 等待模型下载完成

- 当前进度：~18GB / ~34GB
- 预计完成：今晚或明早
- 验证：`ls ~/models/Qwen3.8-27B/*.safetensors | wc -l` 应为 18

### Phase 1: 配置生成（下载期间可并行）

1. 创建 `model-deploy/models/qwen38-prod.yaml`
2. 运行 `generate-artifacts.py qwen38-prod --dry-run` 预览
3. 运行 `generate-artifacts.py qwen38-prod` 生成
4. 手写 `qwen38-prod/qwen38` CLI 脚本
5. 更新 `model-deploy/config.yaml` 添加新 profile
6. 创建 `model-deploy/test-and-rollback.sh`

### Phase 2: 干跑验证（不干扰生产）

1. 用非生产端口干跑：`vllm serve ~/models/Qwen3.8-27B --port 9071`
2. 验证模型加载成功、无报错
3. 检查显存占用
4. 测试基本推理
5. Kill 进程

### Phase 3: 正式部署（停机窗口）

1. 确认所有 Agent 已停止或可中断
2. 在 TUI 中切换或运行 `test-and-rollback.sh`
3. 5 分钟基本测试
4. 决策：保持 or 回滚

### Phase 4: 完整验证（如果基本测试通过）

1. 各 Agent 逐一测试
2. broke Agent 特别验证
3. 流式测试（SSE 无重复 message_start）
4. 工具调用测试

---

## 七、待确认问题

### 必须回答

1. **别名策略选 A 还是 B？**
   - A: 保持 `Qwen3.6-27B-FP8` 别名不变（推荐）
   - B: 改为 `Qwen3.8-27B`（需修改所有 Agent）

2. **vision 部分处理？**
   - Qwen3.8 是多模态模型，vision tower 会加载 ~2-3GB 显存
   - vLLM 的 `Qwen3_5ForConditionalGeneration` 默认加载 vision
   - 选项：(a) 接受额外显存开销 (b) 尝试 `--disable-multimodal` 参数 (c) 使用 text-only 变体（如果官方提供）

3. **chat_template 使用哪个？**
   - 模型自带 `chat_template.jinja`（包含 vision 处理逻辑）
   - 现有的 `qwen3.6-enhanced.jinja` 是否兼容？
   - 建议：先用模型自带的，测试后再优化

4. **attention_backend 用什么？**
   - Qwen3.8 有 GDN (Gated Delta Net) linear attention 层
   - 现有 Qwen3.6 使用 `TRITON_ATTN`
   - vLLM 0.21.0 的 `qwen3_5.py` 使用了 `GatedDeltaNetAttention`，需要确认 compatible backend
   - 建议：先尝试 `TRITON_ATTN`，如果不行试 `FLEX_ATTENTION`

### 可以后续决定

5. **chat_template 是否需要增强？**
   - 现有 `qwen3.6-enhanced.jinja` 做了 Qwen3 系列的特殊处理
   - Qwen3.8 的模板可能已有这些处理

6. **是否需要 YaRN 扩展？**
   - Qwen3.8 config 中 `max_position_embeddings: 262144`
   - 如果需要 >262K 的上下文，需要 YaRN
   - Qwen3.8 的 `rope_scaling` 为 null，但 `rope_parameters` 中有 `rope_theta: 10000000`

7. **社区量化版本？**
   - 用户提到有社区量化版本但不确定选哪个
   - 建议：先用 BF16，稳定后再评估量化

---

## 八、风险评估

| 风险 | 概率 | 影响 | 缓解措施 |
|------|------|------|---------|
| vLLM 加载失败（架构不兼容） | 低 | 高 | Phase 2 干跑验证 |
| OOM（显存不足） | 中 | 高 | gpu_memory_utilization 调低到 0.60 |
| GDN attention 在 TRITON_ATTN 下 crash | 中 | 高 | 切换到 FLEX_ATTENTION |
| Tool calling 格式变化 | 中 | 中 | 基本测试包含 tool calling |
| SSE 流式异常 | 低 | 中 | 基本测试包含 streaming |
| broke Agent 行为变化 | 中 | 高 | 5 分钟回滚保护 |
| vision tower 导致额外 OOM | 低 | 低 | 96GB 显存余量充足 |
| 模型下载不完整 | 已发生 | 中 | 等待下载完成 |

---

## 九、文件清单

### 需要新建的文件

| 文件 | 生成方式 | 说明 |
|------|---------|------|
| `model-deploy/models/qwen38-prod.yaml` | 手写 | 声明式配置 |
| `qwen38-prod/start.sh` | 生成器 | 引擎入口 |
| `qwen38-prod/services/vllm-qwen38.service` | 生成器 | systemd 服务 |
| `qwen38-prod/e2e-test.sh` | 生成器 | E2E 测试 |
| `proxy-switch/profiles/qwen38-prod.json` | 生成器 | 健康检查 profile |
| `qwen38-prod/qwen38` | 手写 | CLI 脚本 |
| `model-deploy/test-and-rollback.sh` | 手写 | 带回滚的测试脚本 |

### 需要修改的文件

| 文件 | 修改内容 |
|------|---------|
| `model-deploy/config.yaml` | 添加 qwen38 profile |
| `model-deploy/deploy-tui.py` | 可能无需修改（profile 自动加载） |
| `proxy-switch/litellm-proxy-config.template.yaml` | 如果别名策略选 B |

### 不需要修改的文件

| 文件 | 原因 |
|------|------|
| `deploy-lib/litellm-register.sh` | 通用注册脚本，无需修改 |
| `proxy-switch/core/generate-litellm-config.py` | 动态读取 /v1/models |
| `common/port9070-guard.sh` | 通用端口保护 |
| `proxy-switch/core/extract_system.py` | 通用 hook |

---

## 十、下一步

1. **用户确认**上述"待确认问题"中的必须回答项
2. **等待模型下载完成**
3. 起草 `qwen38-prod.yaml` 和 `test-and-rollback.sh`
4. Phase 2 干跑验证
5. Phase 3 正式部署
