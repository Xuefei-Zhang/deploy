# SGLang 部署构建报告

> 日期: 2026-08-17 | 机器: xuefeiz2-server | GPU: RTX PRO 6000 Blackwell (96GB)

## 1. 环境概览

| 组件 | 版本 |
|------|------|
| SGLang | `0.0.0.dev100+gace731417` |
| Git Commit | `ace731417` — Add bit-exact guard for extra_buffer_lazy (#35030) |
| FlashInfer | 0.6.17 |
| Triton | 3.7.1 |
| PyTorch | 2.13.0+cu130 |
| xgrammar | 0.2.1 |
| CUDA | 13.2 (driver 595.71.05) |
| GPU | NVIDIA RTX PRO 6000 Blackwell (96GB VRAM) |
| Python | 3.12.3 (`~/.venv`) |

## 2. 安装过程

### 2.1 代码获取

```bash
cd ~/3rd/llm_inference/sglang
git pull origin main  # 通过 WARP 代理
```

### 2.2 可编辑安装

```bash
cd ~/3rd/llm_inference/sglang/python
uv pip install -e . --python ~/.venv/bin/python
```

耗时约 **74 分钟**（含依赖解析和编译）。关键包变更：
- torch: 2.11.0 → 2.13.0
- triton: 3.6.0 → 3.7.1
- transformers: 5.13.0 → 5.12.1
- flashinfer-python: 已安装 0.6.17

## 3. 冒烟测试

### 3.1 测试模型: Qwen2.5-0.5B-Instruct

| 步骤 | 结果 |
|------|------|
| 启动服务器 (port 9071) | ✅ 正常启动 |
| CUDA graph capture (prefill) | ✅ 29.63s, 58 batch sizes |
| CUDA graph capture (decode) | ✅ 1.49s, 36 batch sizes |
| KV cache 分配 | ✅ 574,558 tokens, bf16 |
| `/generate` 请求 | ✅ 200 OK |
| `/v1/models` 请求 | ✅ 200 OK |
| `/v1/chat/completions` 请求 | ✅ 200 OK |
| 停止服务器 | ✅ 正常退出 |
| vLLM 恢复 | ✅ port 9070 正常服务 |

### 3.2 启动日志关键指标

```
Load weight:       1.45s (Qwen2ForCausalLM, 0.94 GB)
KV Cache:          574,558 tokens, K 3.29 GB + V 3.29 GB
Prefill CUDA graph: 29.63s
Decode CUDA graph:  1.49s
Total scheduler:    34.71s
Available GPU mem:  15.31 GB (after init)
```

## 4. 部署配置

### 4.1 SGLang + Qwen3.8-27B (hybrid GDN)

**模型路径:** `/home/xuefeiz2/models/Qwen3.8-27B` (BF16)
**FP8 版本:** `/home/xuefeiz2/models/Qwen3.8-27B-FP8` (下载中 via msdl)

**启动命令:**
```bash
sglang serve \
  --model-path "/home/xuefeiz2/models/Qwen3.8-27B" \
  --host 0.0.0.0 --port 9070 \
  --tp-size 1 --mem-fraction-static 0.75 \
  --context-length 262144 --trust-remote-code \
  --served-model-name Qwen3.6-27B-FP8 \
  --attention-backend flashinfer \
  --tool-call-parser qwen3_coder --reasoning-parser qwen3 \
  --schedule-policy fcfs --max-running-requests 8 \
  --chunked-prefill-size 2048 \
  --mamba-full-memory-ratio 0.8 \
  --mamba-radix-cache-strategy extra_buffer_lazy \
  --mamba-ssm-dtype float32 \
  --enable-metrics
```

**关键参数说明:**

| 参数 | 值 | 原因 |
|------|-----|------|
| `chunked_prefill_size` | 2048 | 混合 GDN 模型: 8192 导致 decode 停滞 ~600ms |
| `mamba_full_memory_ratio` | 0.8 | 平衡: state pool vs KV cache |
| `mamba_radix_cache_strategy` | extra_buffer_lazy | S=4 slots (vs 默认 S=5)，降低每请求 state 开销 |
| `mamba_ssm_dtype` | float32 | 模型 config.json 声明的精度 |
| `attention_backend` | flashinfer | SM120 推荐后端 |

### 4.2 文件清单

| 文件 | 路径 |
|------|------|
| 模型配置 | `model-deploy/models/sglang-qwen38-prod.yaml` |
| 启动脚本 | `sglang-qwen38-prod/start.sh` |
| Systemd 单元 | `sglang-qwen38-prod/services/sglang-qwen38.service` |
| E2E 测试 | `sglang-qwen38-prod/e2e-test.sh` |
| E2E 配置 | `model-deploy/e2e-test-config/sglang-qwen38-prod.yaml` |
| Proxy Profile | `proxy-switch/profiles/sglang-qwen38-prod.json` |
| CLI 命令 | `~/.local/bin/sglang_qwen38` |

### 4.3 Deploy-TUI Profile 列表

| Profile | 引擎 | 端口 | 模型 |
|---------|------|------|------|
| `sglang-qwen38-prod` | **sglang** | 9070 | Qwen3.8-27B |
| `qwen38-prod` | vllm | 9070 | Qwen3.8-27B |
| `vllm-prod` | vllm | 9070 | Qwen3.6-27B-FP8 |
| `qwopus` | vllm | 9070 | Qwopus3.6-27B-v2-FP8 |
| `qwen35b` | llama-server | 9070 | Qwen3.6-35B-A3B |

## 5. 模板变更

### `start.sh.j2` 扩展

新增 SGLang Mamba/GDN 参数支持:
- `--mamba-full-memory-ratio`
- `--mamba-radix-cache-strategy`
- `--mamba-ssm-dtype`

## 6. 待办

- [ ] **FP8 模型下载完成** — Qwen3.8-27B-FP8 仍在下载 (msdl)
- [ ] **实际冒烟测试** — 用 Qwen3.8-27B 真实模型在 deploy-tui 中切换验证
- [ ] **Proxy 重启** — `~/deploy/proxy-switch/start-litellm.sh` 不可用，需手动修复

## 7. 注意事项

1. **CuPy 冲突警告** — `cupy-cuda12x` 和 `cupy-cuda13x` 同时存在，建议清理
2. **served_name 别名** — SGLang 和 vLLM 均使用 `Qwen3.6-27B-FP8`，Agent 侧无感知
3. **HF 警告** — `HF_HUB_ENABLE_HF_TRANSFER` 已废弃，应使用 `HF_XET_HIGH_PERFORMANCE`
