# 部署新模型操作指南

> 从声明式 `model.yaml` 到可运行的一整套部署代码
> 当前版本: 2026-07-20 | 使用 Jinja2 模板生成

---

## 快速流程（TL;DR）

```bash
# 1. 写 model.yaml（~15 lines）
vim model-deploy/models/my-model-prod.yaml

# 2. 生成部署文件
python3 model-deploy/generate-artifacts.py my-model-prod --dry-run  # 预览
python3 model-deploy/generate-artifacts.py my-model-prod            # 生成

# 3. 手动补两件（生成器不覆盖的）
mkdir -p my-model-prod/services                     # 创建目录结构
vim my-model-prod/my_model_cli                      # 写 CLI 脚本

# 4. 启动
./my-model-prod/my_model_cli start
```

---

## 第一步：写 model.yaml

在 `model-deploy/models/` 下新增一个 YAML 文件，比如 `my-model-prod.yaml`。

### vLLM 引擎示例

```yaml
id: my-model-prod
folder: my-model-prod
description: vLLM with My-Model-14B-FP8

model:
  display_name: My-Model-14B-FP8
  path: /home/xuefeiz2/models/My-Model-14B-FP8
  served_name: My-Model-14B-FP8
  # ⚠️ 必须引擎锚定 + 尾部边界，避免误匹配同前缀的兄弟模型（见下）
  pgrep_pattern: "vllm serve /home/xuefeiz2/models/My-Model-14B-FP8 "

service:
  name: my-model
  cli_name: my_model

engine:
  type: vllm
  venv: ~/deploy/vllm-prod/.venv
  env:
    VLLM_USE_PRECOMPILED_FUSED_MOE: "1"
    VLLM_ALLOW_LONG_MAX_MODEL_LEN: "1"

network:
  port: 9070
  host: 0.0.0.0

vllm:
  attention_backend: TRITON_ATTN   # 见 AGENTS.md — 不要用 FLEX/FLASHINFER
  tokenizer_mode: auto
  tensor_parallel_size: 1
  max_model_len: 200000
  gpu_memory_utilization: 0.7
  quantization: fp8
  kv_cache_dtype: fp8
  enable_auto_tool_choice: true
  tool_call_parser: qwen3_coder
  enable_chunked_prefill: true
  enable_prefix_caching: true
  max_num_seqs: 8
  max_num_batched_tokens: 16384
  disable_custom_all_reduce: true
  async_scheduling: true
```

### LlamaServer 引擎示例

```yaml
id: my-model-prod
folder: my-model-prod
description: llama.cpp with My-Model-GGUF

model:
  display_name: My-Model-GGUF
  path: /home/xuefeiz2/models/My-Model.Q4_K_M.gguf
  served_name: my-model
  pgrep_pattern: "My-Model.Q4_K_M"

service:
  name: my-model
  cli_name: my_model

engine:
  type: llama-server
  venv: null
  env: {}

network:
  port: 9070
  host: 127.0.0.1

llama_server:
  threads: 16
  n_gpu_layers: 160
  flash_attn: true
  mmap: true
  mlock: false
  sampling_top: 0.95
  n_ctx: 8192
```

### ⚠️ pgrep_pattern 必须引擎锚定（防假绿）

`pgrep -f` / `/proc` 扫描把 `pgrep_pattern` 当作**普通子串**匹配。如果两个模型共用
模型路径前缀（例如 `Qwen3.8-27B` 与 `Qwen3.8-27B-FP8`，或同目录的 vllm 与 sglang 部署），
短前缀会**同时匹配两个进程**，导致 `deploy status` / TUI 假双绿（历史 bug，已由
`generate-artifacts.py` 的 **pgrep 冲突门禁**强制拦截）。

规则：**引擎名 + 完整路径 + 尾部边界**，让模式不可能成为兄弟模型 cmdline 的子串。

```yaml
# vLLM：模型目录是 `vllm serve` 的第一个参数
pgrep_pattern: "vllm serve /home/xuefeiz2/models/My-Model "

# SGLang：模型经 `--model-path` 传入
pgrep_pattern: "sglang serve --model-path /home/xuefeiz2/models/My-Model "

# llama.cpp：模型经 `--model` 传入（GGUF 文件名唯一时可用短模式）
pgrep_pattern: "llama-server --model /home/xuefeiz2/models/My-Model.gguf"
```

尾部空格是关键：`...My-Model ` 不匹配 `...My-Model-FP8`。生成器会在 CI 里跑
`generate-artifacts.py --check`，任何会误匹配兄弟 cmdline 的模式直接变红。

### model.yaml 字段说明

| 路径 | 必需 | 说明 |
|------|------|------|
| `id` | Y | 配置文件 ID（文件名对应），如 `my-model-prod` |
| `folder` | Y | 部署目录名（deploy/ 下），一般与 id 相同 |
| `model.display_name` | Y | 模型可读名 |
| `model.path` | Y | 模型本地路径 |
| `model.served_name` | Y | 对外暴露的模型名（`/v1/models` 里看到的） |
| `model.pgrep_pattern` | Y | pgrep 匹配字符串（**必须引擎锚定**，见下） |
| `service.name` | Y | systemd 服务名（不含 .service 后缀） |
| `service.cli_name` | Y | CLI 脚本名（symlink 到 ~/.local/bin/） |
| `engine.type` | Y | 引擎类型：`vllm` 或 `llama-server` |
| `engine.venv` | O | Python venv 路径，llama-server 为 null |
| `engine.env` | O | 传给 systemd 的环境变量 |
| `network.port` | Y | 监听端口 |
| `network.host` | Y | 监听地址 |
| `vllm.*` | O | vLLM 引擎参数（仅 `engine.type=vllm` 时生效） |
| `llama_server.*` | O | llama.cpp 引擎参数（仅 `engine.type=llama-server` 时生效） |

---

## 第二步：生成部署文件

### 先预览（dry-run）

```bash
python3 model-deploy/generate-artifacts.py my-model-prod --dry-run
```

这会显示将要写入的文件和 diff（如果目标文件已存在）。**这一步是 REQUIRED 的**——确认生成的内容正确再写盘。

### 确认无误后，生成

```bash
python3 model-deploy/generate-artifacts.py my-model-prod
```

### 验证

生成后再次 dry-run，应该显示 "unchanged"（幂等）：

```bash
python3 model-deploy/generate-artifacts.py my-model-prod --dry-run
# 期望: 所有文件都显示 (unchanged)
```

### 重新生成

如果修改了 `model.yaml` 后，直接重新运行生成器即可——它会覆盖旧文件（幂等）。

### 批量操作

不指定 profile，会为所有 `model-deploy/models/*.yaml` 生成：

```bash
python3 model-deploy/generate-artifacts.py --dry-run   # 预览全部
python3 model-deploy/generate-artifacts.py             # 生成全部
```

---

## 第三步：手动补齐全局文件（生成器不覆盖的）

截至当前版本，生成器输出 5 种文件类型：

| 文件 | 生成? | 位置 |
|------|------|------|
| `start.sh` | Y | `{folder}/start.sh` |
| systemd 服务 | Y | `{folder}/services/{name}.service` |
| `e2e-test.sh` | Y | `{folder}/e2e-test.sh` |
| e2e-test-config | Y | `model-deploy/e2e-test-config/{id}.yaml` |
| proxy profile | Y | `proxy-switch/profiles/{id}.json` |
| CLI 脚本 | **N** | `{folder}/{cli_name}` |
| README | **N** | `{folder}/README.md` |

### 创建目录结构

```bash
mkdir -p my-model-prod/services
```

> **注意**: 生成器会创建 `services/` 目录（见 `out_path.parent.mkdir(parents=True)`），但如果其他工具需要 `docs/` 或 `patches/` 等目录，需要手动创建。

### 编写 CLI 脚本

CLI 脚本是整个部署的入口，生成器**不生成它**，因为每个模型的 CLI 逻辑差异太大。通用框架如下：

```bash
#!/usr/bin/env bash
# CLI script for my-model-prod
set -euo pipefail

PROFILE="my-model-prod"
SERVICE="my-model"
START_SCRIPT="~/deploy/my-model-prod/start.sh"

case "${1:-}" in
  start)
    systemctl --user start "${SERVICE}"
    echo "my-model started"
    ;;
  stop)
    systemctl --user stop "${SERVICE}"
    echo "my-model stopped"
    ;;
  status)
    systemctl --user status "${SERVICE}" --no-pager -l
    ;;
  restart)
    systemctl --user restart "${SERVICE}"
    ;;
  *)
    echo "Usage: $0 {start|stop|status|restart}"
    exit 1
    ;;
esac
```

然后 symlink 到 shell PATH：

```bash
ln -sf ~/deploy/my-model-prod/my_model ~/deploy/my-model-prod/my_model  # 如果还没在 PATH
ln -sf ~/deploy/my-model-prod/my_model ~/.local/bin/my_model             # 加入 PATH
```

---

## 第四步：启动和验证

```bash
# 1. 确认端口可用
ss -tlnp | grep 9070   # 应无输出

# 2. 启动（通过 CLI 触发 systemd）
my_model start

# 3. 等待模型加载，检查 health
sleep 120   # 或等待日志确认 started
curl http://localhost:9070/v1/models

# 4. 检查 systemd
systemctl --user status my-model --no-pager
```

---

## 当前架构现状

### 已完成的自动化

- ✅ 从 `model.yaml` 生成 `start.sh`（含引擎检测逻辑）
- ✅ 从 `model.yaml` 生成 systemd service unit
- ✅ 从 `model.yaml` 生成 `e2e-test.sh`
- ✅ 从 `model.yaml` 生成 e2e 测试配置
- ✅ 从 `model.yaml` 生成 proxy profile JSON
- ✅ 生成器是幂等的（secondary run = unchanged）

### 尚未自动化的

- ❌ **目录结构未统一**：模型目录散落在顶层，`vllm-prod/`, `qwopus-prod/`, `qwen35b-prod/` 等
  — 没有统一的 `deploy/models/` 层级
- ❌ **CLI 脚本**：仍需手写（虽然逻辑类似，但尚未模板化）
- ❌ **config.yaml 入口**：`model-deploy/config.yaml` 中的旧式 profile 条目仍未自动生成
  —— 仍需手写一条（engine / model / port / systemd_service / start_script /
  pgrep_pattern），否则 deploy-tui 与 `deploy` 看不到新链路。写完由
  `tests/test_config_registry.py` 校验（条目齐备 + pattern 能匹配自己的真实 cmdline）
- ❌ **环境搭建**：`requirements.lock`、venv 等需手动

---

## 修改已有模型的配置

如果已存在的模型需要修改参数（比如增加 `gpu_memory_utilization`）：

```bash
# 1. 编辑 model.yaml
vim model-deploy/models/vllm-prod.yaml

# 2. 预览变更
python3 model-deploy/generate-artifacts.py vllm-prod --dry-run

# 3. 确认无问题后，应用
python3 model-deploy/generate-artifacts.py vllm-prod

# 4. 重启服务
vllm_fp8 restart
```

生成的文件**不应手动修改**——修改 `model.yaml` 后重新生成即可覆盖。如果需要在生成的文件中做定制化改动，应该先改模板（`model-deploy/templates/*.j2`），再重新生成。

---

## 架构参考

```
model-deploy/
├── models/                          ← 声明式配置（你写的）
│   ├── vllm-prod.yaml              ← 15-30 lines 的 model.yaml
│   ├── qwopus-prod.yaml
│   └── my-model-prod.yaml          ← 新增的文件
│
├── templates/                       ← Jinja2 模板
│   ├── start.sh.j2                 ← 引擎入口脚本
│   ├── service.j2                  ← systemd unit
│   ├── e2e-test.sh.j2              ← E2E 测试脚本
│   ├── e2e-test-config.j2          ← E2E 配置
│   └── proxy-profile.j2           ← proxy profile JSON
│
├── generate-artifacts.py            ← 生成器
├── config.yaml                      ← 旧式配置（config.yaml 条目未接入生成器）
└── e2e-test-config/                 ← 生成的 e2e 配置
```

生成数据流：

```
model.yaml → generate-artifacts.py → 5 artifacts
   │
   ├── {folder}/start.sh                  ← 引擎入口
   ├── {folder}/services/{name}.service   ← systemd unit
   ├── {folder}/e2e-test.sh               ← E2E 测试
   ├── model-deploy/e2e-test-config/{id}.yaml  ← E2E 配置
   └── proxy-switch/profiles/{id}.json   ← proxy profile
```
