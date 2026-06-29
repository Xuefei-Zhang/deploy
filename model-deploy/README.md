# model-deploy — 统一 LLM 部署 CLI

在同级目录 `~/deploy/` 下有多个模型部署项目（qwen35b-prod, vllm-prod, qwopus-prod），
每个项目各有独立的启动脚本和 CLI。`model-deploy` 提供一个统一的命令行工具来管理它们。

## 快速开始

```bash
# 查看所有可用的 profile
deploy list

# 启动一个 profile
deploy start --profile qwen35b

# 带 YaRN 扩展上下文启动
deploy start --profile qwen35b --yarn

# 查看运行状态
deploy status

# 停止
deploy stop --profile qwen35b
```

## 命令参考

### `deploy start`

按预配置的 profile 启动：
```bash
deploy start --profile qwen35b        # llama-server, 256K 上下文
deploy start --profile qwen35b --yarn # YaRN 1M 上下文
deploy start --profile vllm-prod      # vLLM, 200K 上下文
deploy start --profile vllm-prod --yarn # YaRN 384K 上下文
deploy start --profile qwopus         # vLLM, 200K 上下文
deploy start --profile qwopus --yarn  # YaRN 384K 上下文
```

或临时指定引擎和模型（无需配置文件）：
```bash
deploy start --engine llama-server --model /path/to/model.gguf --port 9070
deploy start --engine vllm --model /path/to/model-dir --port 9071
```

### `deploy stop`

```bash
deploy stop --profile qwen35b    # 停止指定 profile
deploy stop                       # 停止所有 model-deploy 服务
```

### `deploy status`

```bash
deploy status                     # 查看所有 profile 状态
deploy status --profile qwen35b   # 查看指定 profile
```

### `deploy list`

列出 config.yaml 中定义的所有 profile。

### `deploy init`

生成默认的 `config.yaml` 配置文件。

## 配置文件

`config.yaml` 定义了所有 profile。

```yaml
profiles:
  my-model:
    engine: llama-server       # 或 vllm
    model: /path/to/model
    port: 9070
    args:
      ctx-size: 262144
      parallel: 4
    yarn:
      enabled: false
      ctx-size: 1048576
```

## 依赖

- Python 3.8+
- PyYAML (`pip install pyyaml`)
- systemd（用户模式）

## 自测指南

### 前置条件

1. **GPU 显存**: 确保有足够显存。vllm-prod 和 qwopus-prod 各需 ~30 GB，测试期间需先停掉其他占用显存的模型。
2. **PyYAML**: `pip install pyyaml`

### 一键测试

```bash
cd ~/deploy/model-deploy
./test-all.sh
```

脚本会依次：
1. 提示停掉 qwen35b（llama-server，占用 port 9070）
2. 测试 vllm-prod (standard) → port 9071
3. 测试 vllm-prod (YaRN 384K) → port 9071
4. 测试 qwopus-prod (standard) → port 9072
5. 测试 qwopus-prod (YaRN 384K) → port 9072
6. 恢复 qwen35b（可选）

### 手动测试步骤

如果一键测试失败，可以逐步手动执行：

```bash
# 1. 停 qwen35b
~/deploy/qwen35b-prod/qwen35b stop

# 2. 测试 vllm-prod
cd ~/deploy/vllm-prod && source .venv/bin/activate
vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
  --host 0.0.0.0 --port 9071 \
  --max-model-len 200000 --gpu-memory-utilization 0.85 \
  --kv-cache-dtype fp8 --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8

# 3. 在另一个终端验证
curl http://localhost:9071/v1/models
curl http://localhost:9071/v1/chat/completions -X POST \
  -H 'Content-Type: application/json' \
  -d '{"model":"Qwen3.6-27B-FP8","messages":[{"role":"user","content":"hi"}],"max_tokens":20}'

# 4. 停掉后测试 YaRN 版本
# 使用 ~/deploy/vllm-prod/start-yarn.sh（自动使用 port 9070）

# 5. 恢复 qwen35b
~/deploy/qwen35b-prod/qwen35b start
```

### 注意事项

- **串行测试**: vLLM 和 qwopus 都是~27B 模型，必须串行测试，不可同时运行
- **显存释放**: 上一个测试结束后，等待 5-10 秒让显存完全释放再启动下一个
- **YaRN 限制**: 27B 密集模型（64 层 × 4 KV head × 256 head_dim）KV cache 较大，最大安全上下文为 ~384K
