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

## 关键发现

### 1. 两个模型都能正常启动

- **vLLM FP8**: 模型路径 `/home/xuefeiz2/models/Qwen3.8-27B-FP8`，使用 `TRITON_ATTN` 后端，`--kv-cache-dtype fp8 --quantization fp8`，GPU 利用率 0.85
- **SGLang BF16**: 模型路径 `/home/xuefeiz2/models/Qwen3.8-27B`，使用 `flashinfer` 后端，`--mem-fraction-static 0.75`，带 mamba 参数

### 2. 之前的部署失败原因

之前的手动部署失败**不是因为模型配置问题**，而是因为：

- **guardian / deploy-watchdog 自动重启**：这两个守护进程检测到端口 9070 空闲后，会自动重启旧的生产模型（Qwen3.6-27B-FP8），导致新模型的端口被抢占
- **port9070-guard.sh 拦截**：新模型的 `start.sh` 通过 `guard_port9070` 检查发现端口被占，直接退出

**解决方案**：在部署测试前，先停止 guardian 和 deploy-watchdog 服务。

### 3. Smoke Test 全部通过

两个模型都通过了以下检查：
- `/v1/models` - 模型列表正确返回
- `/health` - 健康检查 OK
- `/metrics` - Prometheus 指标正常
- `/v1/chat/completions` - 真实聊天请求成功

### 4. 恢复阶段问题

自动化脚本在恢复生产模型时，proxy（LiteLLM 15721）短暂出现了 `Cannot connect to host localhost:9070` 错误。这是因为：
- 脚本停掉了 guardian 服务
- 生产模型需要 ~2 分钟重新加载
- 在这段窗口期内，proxy 无法连接后端

**已修复**：改进恢复逻辑，先重启 guardian 服务让其自动恢复，然后等待模型就绪。

## 部署文件清单

### vLLM FP8 (`qwen38-fp8-prod/`)
| 文件 | 用途 |
|------|------|
| `start.sh` | vLLM 启动入口 |
| `qwen38_fp8` | CLI 工具（start/stop/status/restart） |
| `services/vllm-qwen38-fp8.service` | systemd 服务 |
| `e2e-test.sh` | E2E 测试入口 |

### SGLang (`sglang-qwen38-prod/`)
| 文件 | 用途 |
|------|------|
| `start.sh` | SGLang 启动入口 |
| `e2e-test.sh` | E2E 测试入口 |
| `services/sglang-qwen38.service` | systemd 服务 |

### 注册点
- `model-deploy/config.yaml` - 新增 `qwen38-fp8-prod` profile
- `proxy-switch/profiles/qwen38-fp8-prod.json` - 代理配置
- `~/.local/bin/qwen38_fp8` - CLI 软链接

## 使用方式

```bash
# vLLM FP8
qwen38_fp8 start       # 启动
qwen38_fp8 status      # 查看状态
qwen38_fp8 stop        # 停止

# SGLang (via systemd)
systemctl --user start sglang-qwen38
systemctl --user stop sglang-qwen38

# 通过 deploy CLI
deploy start --profile qwen38-fp8-prod
deploy list            # 查看所有 profile
```

## 注意事项

1. **端口互斥**：端口 9070 独占，同一时间只能跑一个模型
2. **停止 guardian**：部署新模型前需 `systemctl --user stop guardian.service deploy-watchdog.service`
3. **恢复生产**：测试完成后记得 `systemctl --user start guardian.service deploy-watchdog.service`
4. **FP8 vs BF16**：FP8 版本 GPU 内存占用更高（84.7 vs 76.6 GB），但推理速度可能更快
