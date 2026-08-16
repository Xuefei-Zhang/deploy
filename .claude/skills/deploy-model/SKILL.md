---
name: deploy-model
description: 部署新下载的开源模型到本机推理集群，或在已有模型间切换（端口 9070 独占）。典型场景：用户刚从网络下载了一家新发布的开源模型（如 Qwen3.8），需要生成部署配置、加载、测试、失败则回滚。也覆盖日常模型切换/停止。Use when deploying a newly downloaded open-source model, or switching/stopping models on this machine.
---

# Deploy Model Operator

本机 LLM 推理基础设施的模型部署与切换操作手册。**端口 9070 独占**——同一时间只能有一个 ~27B 模型运行。

**两种任务**：
- **部署新模型**（刚下载的新开源模型）→ 先走下面的"加载全新模型"流程，再走四阶段生命周期做切换测试
- **切换已有模型**（vllm_fp8 ↔ qwen38 等）→ 直接走四阶段生命周期

## 模型注册表

| CLI | 模型 | 引擎 | 备注 |
|-----|------|------|------|
| `vllm_fp8` | Qwen3.6-27B-FP8 | vLLM 0.21.0 | 默认生产模型 |
| `qwopus` | Qwopus3.6-27B-v2-FP8 | vLLM 0.21.0 | Opus 克隆变体 |
| `qwen38` | Qwen3.8-27B (BF16) | vLLM 0.21.0 | GDN 混合注意力，需 0.85 显存利用率 |
| `qwen35b` | Qwen3.6-35B-A3B-GGUF | llama.cpp | MoE 小激活 |

统一 CLI：`deploy list` / `deploy start --profile <name>` / `deploy stop` / `deploy status`

## 铁律（违反任何一条都可能破坏所有 Agent 的 AI 后端）

1. **端口 9070 独占** — 启动前必须确认端口空闲，start 脚本内置 `port9070-guard.sh` 会拒绝双启动
2. **永不信任 PID 文件** — 判断代理是否运行用 `fuser 15721/tcp`，判断后端用 `fuser 9070/tcp`
3. **一切操作必须带硬超时** — 用 `timeout 300 <cmd>`，vLLM 启动可能挂死
4. **任务结束必须恢复原模型** — 无论成功失败超时，都回到 Phase 1 记录的模型
5. **健康检查必须走真实数据路径** — `/health` 返回 200 不代表路由正确，必须发真实 chat 请求验证（历史教训：PID 错配导致代理路由到错误模型，TUI 全绿但实际全错）

## 四阶段生命周期

### Phase 1：记录状态（恢复目标）

```bash
ss -tlnp | grep 9070                          # 谁在占用
curl -s http://localhost:9070/v1/models       # 当前服务哪个模型
```

记录当前模型 = **恢复目标**。没有模型运行则恢复目标为空。

### Phase 2：切换（带硬超时）

```bash
# 停止当前
timeout 60 <current_cli> stop                 # 如 vllm_fp8 stop
fuser -k 9070/tcp 2>/dev/null || true         # 兜底清理
sleep 3

# 启动新模型
timeout 300 <new_cli> start                   # 如 qwen38 start
```

CLI 的 start 已包含：systemd 启动 → 等待就绪 → LiteLLM 注册。

### Phase 3：验证（真实数据路径）

```bash
# 后端直连
curl -sf http://localhost:9070/v1/models

# 推理验证（后端）
curl -sf http://localhost:9070/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"Qwen3.6-27B-FP8","messages":[{"role":"user","content":"Say ok"}],"max_tokens":10}'

# 代理验证（注意：代理 key 是 sk-litellm-proxy，不是 sk-vllm-local）
curl -sf -H "Authorization: Bearer sk-litellm-proxy" http://localhost:15721/health
curl -sf -H "Authorization: Bearer sk-litellm-proxy" \
  -H "Content-Type: application/json" \
  -d '{"model":"Qwen3.6-27B-FP8","messages":[{"role":"user","content":"Say ok"}],"max_tokens":10}' \
  http://localhost:15721/v1/chat/completions
```

**别名策略**：所有模型统一以 `Qwen3.6-27B-FP8` 为 served name，Agent 配置零改动。`/v1/models` 显示的永远是这个名字，判断实际模型看进程（`pgrep -f "models/<ModelDir>"`）和 GPU 足迹。

### Phase 4：恢复

```bash
timeout 60 <new_cli> stop
fuser -k 9070/tcp 2>/dev/null || true
sleep 3
timeout 300 <restore_cli> start               # 恢复 Phase 1 记录的模型
# 重新执行 Phase 3 验证
```

## 已知陷阱（实战踩坑记录）

| 陷阱 | 说明 |
|------|------|
| **BF16 vs FP8 显存** | Qwen3.8 是 BF16（~52GB 权重），`gpu_memory_utilization` 必须 ≥0.85；FP8 模型（~15GB）用 0.60 即可。0.60 跑 BF16 会 KV Cache OOM |
| **两个不同的 API key** | 代理 key = `sk-litellm-proxy`，后端 vLLM key = `sk-vllm-local`。混用会 401 |
| **/metrics 不是 JSON** | Prometheus 纯文本格式，不要 `json.loads()` |
| **模型不认得自己** | 问 Qwen3.8 "你是谁"它不知道自己是 3.8（训练数据不含自身版本号）。判断身份靠进程特征 + GPU 足迹 |
| **代理 401/400 排查** | 401 = key 错误；400 "No connected db" = 代理进程是旧的残留，`fuser -k 15721/tcp` 后重新 `bash deploy-lib/litellm-register.sh http://localhost:9070 true` |
| **anthropic/ 前缀** | 代理配置用 `anthropic/` 前缀 + `api_base` 无 `/v1` 后缀，两者必须一起改。永不改回 `openai/`（会产生重复 SSE message_start 事件，Issue #11） |

## 加载全新模型（onboarding）

已有模型的切换用上面的流程。加载**从未部署过**的模型走完整 pipeline：

```bash
# 1. 写声明式配置
vim model-deploy/models/<name>-prod.yaml      # 参考 qwen38-prod.yaml

# 2. 生成 artifacts（start.sh / systemd / CLI / profile）
python3 model-deploy/generate-artifacts.py --model <name>-prod --apply

# 3. 安装 systemd + symlink
ln -sf ~/deploy/<name>-prod/services/<svc>.service ~/.config/systemd/user/
ln -sf ~/deploy/<name>-prod/<cli> ~/.local/bin/<cli>
systemctl --user daemon-reload

# 4. 在 model-deploy/config.yaml 加 profile

# 5. 用 test-qwen38-switch.py 的模式做切换测试（改常量即可复用）
```

**新模型首次加载必须**：先 `timeout 300` 试启动一次确认不 OOM/不 crash，再进入正式切换测试。BF16 大模型先算显存：权重 GB 数 + KV Cache 需求（262K 上下文约需 16GB）≤ 96 × utilization。

## 快速参考

```bash
# 当前状态一览
ss -tlnp | grep -E '9070|15721'
curl -s http://localhost:9070/v1/models
nvidia-smi --query-gpu=memory.used,memory.free --format=csv,noheader

# 服务日志
journalctl --user -u vllm-fp8 -n 50 --no-pager
journalctl --user -u vllm-qwen38 -n 50 --no-pager
journalctl --user -u cc-switch-proxy -n 50 --no-pager
```
