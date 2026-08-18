# Qwen3.8-27B 部署测试报告

**日期**: 2026-08-18
**硬件**: NVIDIA RTX PRO 6000 Blackwell (sm_120, CUDA 13.2)
**vLLM**: 0.21.0 | **SGLang**: (venv: ~/.venv)
**生产模型**: Qwen3.6-27B-FP8 (端口 9070，已恢复运行)

---

## 测试结果

| 模型 | 引擎 | 量化 | 状态 | 加载时间 | GPU 内存 |
|------|------|------|------|---------|---------|
| Qwen3.8-27B-FP8 | vLLM | FP8 (e4m3) | ✅ 通过 | ~10 min | 84.7 GB / 97.9 GB |
| Qwen3.8-27B | SGLang | BF16 | ✅ 通过 | ~10 min | 76.6 GB / 97.9 GB |
| Qwen3.8-27B-FP8 | SGLang | FP8 (e4m3) | ✅ 通过 | ~10 min | 76.5 GB / 97.9 GB |

## 关键发现

### 1. 三个模型都能正常启动

- **vLLM FP8**: 模型路径 `/home/xuefeiz2/models/Qwen3.8-27B-FP8`，使用 `TRITON_ATTN` 后端，`--kv-cache-dtype fp8 --quantization fp8`，GPU 利用率 0.85
- **SGLang BF16**: 模型路径 `/home/xuefeiz2/models/Qwen3.8-27B`，使用 `flashinfer` 后端，`--mem-fraction-static 0.75`，带 mamba 参数
- **SGLang FP8**: 模型路径 `/home/xuefeiz2/models/Qwen3.8-27B-FP8`，使用 `flashinfer` 后端，`--mem-fraction-static 0.75`，带 mamba 参数

### 2. 之前的部署失败原因

之前的手动部署失败**不是因为模型配置问题**，而是因为 **deploy-watchdog 自动重启了旧模型**：

- watchdog 每 30 秒检查端口 9070，发现空闲后自动拉回 `vllm_fp8`
- `KNOWN_MODELS` 列表中缺少 `qwen38_fp8`、`sglang_qwen38`、`sglang_qwen38_fp8`
- `detect_current_model` 的 case 匹配顺序错误——`*Qwen3.8-27B*` 同时匹配 FP8 和 BF16 路径

**已修复**：
- `KNOWN_MODELS` 补全所有模型 CLI
- `detect_current_model` 改为先识别引擎（vllm/sglang/llama），再匹配模型路径
- FP8 路径优先匹配（`*Qwen3.8-27B-FP8*` 排在 `*Qwen3.8-27B*` 之前）

### 3. 守护进程说明

| 守护进程 | 职责 | 是否重启模型 |
|----------|------|-------------|
| **deploy-watchdog** | 监控 9070 + 15721，自动恢复 | ✅ 会重启 |
| **guardian** | GPU 温度/PCIe/crash dump | ❌ 只抓日志 |
| **headroom-proxy** | 8787 端口前置代理 | ❌ 纯转发 |

### 4. Smoke Test 全部通过

三个模型都通过了以下检查：
- `/v1/models` - 模型列表正确返回
- `/health` - 健康检查 OK
- `/metrics` - Prometheus 指标正常
- `/v1/chat/completions` - 真实聊天请求成功

## 部署文件清单

### vLLM FP8 (`qwen38-fp8-prod/`)
| 文件 | 用途 |
|------|------|
| `start.sh` | vLLM 启动入口 |
| `qwen38_fp8` | CLI 工具（start/stop/status/restart） |
| `services/vllm-qwen38-fp8.service` | systemd 服务 |
| `e2e-test.sh` | E2E 测试入口 |

### SGLang BF16 (`sglang-qwen38-prod/`)
| 文件 | 用途 |
|------|------|
| `start.sh` | SGLang 启动入口 |
| `e2e-test.sh` | E2E 测试入口 |
| `services/sglang-qwen38.service` | systemd 服务 |

### SGLang FP8 (`sglang-qwen38-fp8-prod/`)
| 文件 | 用途 |
|------|------|
| `start.sh` | SGLang 启动入口（FP8 模型） |
| `sglang_qwen38_fp8` | CLI 工具（start/stop/status/restart） |
| `services/sglang-qwen38-fp8.service` | systemd 服务 |
| `e2e-test.sh` | E2E 测试入口 |

### 注册点

| 配置文件 | 新增 profile |
|----------|-------------|
| `model-deploy/config.yaml` | `qwen38-fp8-prod`, `sglang-qwen38-fp8-prod` |
| `proxy-switch/profiles/` | `qwen38-fp8-prod.json`, `sglang-qwen38-fp8-prod.json` |
| `~/.local/bin/` | `qwen38_fp8`, `sglang_qwen38_fp8` |
| `scripts/watchdog.sh` | `KNOWN_MODELS` + `detect_current_model` 全面修复 |

## 手动切换模型的正确流程

```bash
# 方法 1: 告诉 watchdog "我有意停掉，别恢复"（推荐）
echo "offloaded" > /tmp/.deploy-desired-state
vllm_fp8 stop
qwen38_fp8 start              # 或 sglang_qwen38_fp8 start 等
# 用完切回
echo "running" > /tmp/.deploy-desired-state

# 方法 2: 临时停 watchdog
systemctl --user stop deploy-watchdog
vllm_fp8 stop && qwen38_fp8 start
systemctl --user start deploy-watchdog
```

## 使用方式

```bash
# vLLM FP8
qwen38_fp8 start       # 启动
qwen38_fp8 status      # 查看状态
qwen38_fp8 stop        # 停止

# SGLang BF16
sglang_qwen38 start
sglang_qwen38 stop

# SGLang FP8
sglang_qwen38_fp8 start
sglang_qwen38_fp8 stop

# 通过 deploy CLI
deploy start --profile qwen38-fp8-prod
deploy start --profile sglang-qwen38-fp8-prod
deploy list            # 查看所有 profile
```

## 注意事项

1. **端口互斥**：端口 9070 独占，同一时间只能跑一个模型
2. **watchdog 已修复**：`KNOWN_MODELS` 和 `detect_current_model` 已覆盖所有模型变体
3. **手动切换**：用 `echo "offloaded" > /tmp/.deploy-desired-state` 防止 watchdog 干预
4. **FP8 vs BF16**：vLLM FP8 GPU 内存占用更高（84.7 vs 76.6 GB），SGLang FP8 与 BF16 接近
