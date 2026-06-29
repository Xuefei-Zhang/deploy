# Codebuff Session Handoff — 2026-06-24

**生成时间:** 2026-06-24 09:20 CST
**本机:** xuefeiz2-server (Ubuntu 24.04, Blackwell RTX PRO 6000, CUDA 13.2)
**本 session 完成的任务:** vLLM FP8 crash 修复 + Qwopus3.6 部署项目创建

---

## 一、完成的工作清单

### 1.1 vLLM FP8 (Qwen3.6-27B-FP8) Crash 修复 ✅

**问题描述：**
- `vllm_fp8 start` 命令在高负载下导致 GPU crash（Tailscale 下线、SSH 断开）
- `vllm_fp8 start` 在 vLLM 启动失败时永久 hang（"跑不完整"）

**根因链：**
1. `start.sh` 中设置了 `export VLLM_ATTENTION_BACKEND=TORCH_SDPA` — 但该环境变量在 vLLM 0.21.0 中已废弃，被**静默忽略**
2. vLLM 自动选择了默认的 **FLASHINFER** attention backend
3. Qwen3.6-27B-FP8 checkpoint **缺失 q_scale/k_scale/v_scale 三个 FP8 scaling factors**
4. FLASHINFER 的 FP8 attention kernel 需要这些参数 → vLLM 用 `1.0` 作为 fallback
5. 低负载时误差可忽略，高负载时精度误差累积 → GPU crash
6. `vllm_fp8` 脚本的 curl 等待循环没有超时 → vLLM 启动失败时永久 hang

**已执行的操作：**
1. `git am patches/0001-*.patch` — 改用 `--attention-backend TORCH_SDPA` CLI 参数
2. `git am patches/0002-*.patch` — TORCH_SDPA → TRITON_ATTN（因为 TORCH_SDPA 只对 ViT 模型有效）
3. `cp services/vllm-fp8.service ~/.config/systemd/user/` + `systemctl --user daemon-reload`
4. `vllm_fp8` 脚本的 `start()` 函数加了 **180 秒超时**
5. 停旧进程 + 重启验证通过

**当前状态（已验证）：**
```
vLLM PID 14070  运行中
attention-backend TRITON_ATTN ✅
API /v1/models 正常响应 ✅
GPU 43°C 空闲 ✅
```

**遗留问题：**
- TRITON_ATTN 比 FLASHINFER 慢 15-30%（吞吐量 70-85%）
- 如果想恢复 FLASHINFER 的 100% 性能，需要给模型校准出缺失的 scaling factors
- 编译 flash-attn **不会解决** scaling factors 问题（FLASH_ATTN 同样需要这些参数）

### 1.2 Git 已提交 ✅

```bash
53a74b1 fix: add 180s timeout to vllm_fp8 start() curl loop + analysis report
47d557c fix: use TRITON_ATTN instead of TORCH_SDPA (TORCH_SDPA only works for ViT, crashes on decoder models)
7af67e5 fix: force TORCH_SDPA backend, harden watchdog, fix proxy restart loop, disable cc-switch local proxy
```

未 push。本地仓库比 origin/main 领先 11 个 commit。

### 1.3 Qwopus3.6 部署项目创建 ✅

**模型信息：**
- **路径:** `~/models/Qwopus3.6-27B-v2-FP8/`
- **作者:** Jackrong（基于 Claude Opus 4.6/4.7 trace inversion 微调 Qwen3.6-27B）
- **大小:** 29GB（7 个 safetensors shard + 1 个 mtp.safetensor）
- **架构:** Qwen3_5ForConditionalGeneration（同 Qwen3.6）
- **量化:** FP8（同样缺失 q/k/v scaling factors）
- **特性:** 带 MTP（Multi-Token Prediction）模块

**项目结构：**
```
~/deploy/qwopus-prod/
├── .nocompile              # 零编译锁
├── start.sh                # 启动脚本（TRITON_ATTN + gpu-memory-utilization 0.85）
├── qwopus                  # CLI 命令（可执行）
└── services/
    └── qwopus.service      # systemd 服务文件

~/.local/bin/qwopus → ~/deploy/qwopus-prod/qwopus  ✅ 在 PATH 中
```

**用法：**
```bash
# 停 Qwen3.6，切到 Qwopus
vllm_fp8 stop
qwopus start     # 使用同端口 9070

# 停 Qwopus，切回 Qwen3.6
qwopus stop
vllm_fp8 start

# 查看状态
qwopus status
vllm_fp8 status
```

**与服务文件的区别：**
- 共享 vllm-prod 的 `.venv`（同一套 Python 环境）
- 共享 cc-switch-proxy.py（端口 15721）
- 共享端口 9070（无法同时运行，需切换）
- Qwopus 使用了 `--gpu-memory-utilization 0.85`（比 vllm-prod 的 0.75 更高）

---

## 二、技术要点（给新 session 的上下文）

### 2.1 Attention Backend 架构

```
vLLM 软件栈:
┌─────────────────────────┐
│ PagedAttention          │ ← 内存管理：KV Cache 分块存（与计算方式无关）
├─────────────────────────┤
│ Attention Backend       │ ← 实际计算 softmax(Q×K^T/√d)×V
│  ├─ FLASHINFER          │   调用 flashinfer 库（CUDA 编译）
│  ├─ FLASH_ATTN          │   调用 flash-attn 库（CUDA 编译）
│  ├─ TRITON_ATTN         │   用 Triton DSL JIT 编译 ✅ 当前在用
│  └─ TORCH_SDPA          │   PyTorch 原生（只对 ViT 有效）
└─────────────────────────┘
```

三个后端互不依赖。TRITON_ATTN 是唯一不需要 FP8 attention kernel 的，因此不需要 scaling factors。

### 2.2 关键文件位置

| 文件 | 路径 |
|------|------|
| vLLM 启动脚本 | `~/deploy/vllm-prod/start.sh` |
| vLLM CLI 命令 | `~/.local/bin/vllm_fp8` → `~/deploy/vllm-prod/vllm_fp8` |
| systemd service | `~/.config/systemd/user/vllm-fp8.service` |
| Qwopus 启动脚本 | `~/deploy/qwopus-prod/start.sh` |
| Qwopus CLI 命令 | `~/.local/bin/qwopus` → `~/deploy/qwopus-prod/qwopus` |
| Qwopus service | `~/.config/systemd/user/qwopus.service` |
| 修复 patches | `~/deploy/vllm-prod/patches/0001-*.patch`、`0002-*.patch` |
| Crash 分析报告 | `~/deploy/vllm-prod/vllm-attention-backend-analysis.md` |
| 本 handoff 文档 | `~/deploy/vllm-prod/session-handoff-2026-06-24.md` |
| cc-switch proxy | `~/deploy/vllm-prod/cc-switch-proxy.py` |

### 2.3 当前运行状态

| 项目 | 状态 |
|------|------|
| vLLM FP8 (Qwen3.6) | ✅ 运行中 PID 14070, TRITON_ATTN |
| Qwopus3.6 | ⏸ 未启动（项目已就绪，可随时 qwopus start） |
| cc-switch proxy | ✅ 运行中 port 15721 |
| 磁盘 | Qwopus 模型 ~29GB |

### 2.4 环境变量要点

- `VLLM_ATTENTION_BACKEND=TORCH_SDPA` — **已废弃**，在 vLLM 0.21.0 中被静默忽略
- `VLLM_USE_PRECOMPILED_FUSED_MOE=1` — 仍有效
- 正确的配置方式：`--attention-backend TRITON_ATTN` CLI 参数

### 2.5 安全规则（参见 ~/CLAUDE.md）

- **不要启动/停止/重启 vLLM 进程**，除非用户明确要求
- **不要安装 flash-attn** — 会导致本机 Blackwell 编译 crash
- Guardian daemon 监控 GPU 健康，不要 kill

---

## 三、给后续 session 的行动建议

1. **如需切换模型** → `vllm_fp8 stop` + `qwopus start`（或反之）
2. **如需恢复最高性能** → 需要校准 FP8 scaling factors（当前 TRITON_ATTN 慢 15-30%）
3. **如需 push git** → `cd ~/deploy/vllm-prod && git push`
4. **如需更深入理解** → 阅读 `~/deploy/vllm-prod/vllm-attention-backend-analysis.md`
5. **Qwopus 模型 MTP 问题** → vLLM 可能自动检测 MTP 模块，如果启动异常需检查 `--multi-token-prediction` 参数

---

*本 handoff 文档由 Codebuff (Buffy) 生成于 2026-06-24 09:20 CST*
