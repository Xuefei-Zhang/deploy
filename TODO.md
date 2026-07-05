# Project TODO

> 文件名约定：所有参考文档在 `~/deploy/docs/` 下

---

## 🔴 高优先级

### 1. vLLM 源码编译 (vllm-next)

**目标**：编译 `~/3rd/llm_inference/vllm/` 到 `~/deploy/vllm-next/.venv/`

| Step | 内容 | 状态 | 参考 |
|------|------|------|------|
| 0 | 环境准备 (ccache, venv, 工具链) | ✅ | `docs/vllm-build-log.md` |
| 1 | 编译依赖安装 (41 包) | ✅ | `docs/vllm-build-log.md` |
| **2** | **CMake 配置 (后台 daemon 跑着)** | **🔄** vllm-builder.service active, 2~3min 才能完 | `docs/vllm-build-log.md` |
| 3 | 编译核心 _C 库 (`-j2`) | ⏳ daemon 续跑 | `docs/vllm-compile-plan.md` |
| 4 | 编译 stable_libtorch | ⏳ daemon 续跑 | |
| 5 | 编译 MoE kernels | ⏳ daemon 续跑 | |
| 6 | 编译 cumem_allocator | ⏳ daemon 续跑 | |
| 7 | 安装编译产物 | ⏳ daemon 续跑 | |
| 8 | Python editable install | ⏳ daemon 续跑 | |
| 9 | 验证 + 测试 NVFP4 部署 | ⏳ | |

**Daemon 使用**：
- 后台脚本: `vllm-next/vllm-build.sh`
- systemd: `~/.config/systemd/user/vllm-builder.service` (Type=simple, Restart=on-failure)
- 状态/日志: `~/.local/state/vllm-build/{next_step, build.log}`
- zshrc 接入: `source ~/deploy/vllm-next/vllm-build.zsh`
  - 三个字: `vllm-build {start|stop|restart|status|logs|reset}`
  - `vllm-build-status` 报 Step 进展 + 进度 + 后 8 行 log
- 网络断点重试: 自动指数退避 (2s → 300s 上限); 非网络错退出交给 systemd Restart
- **重要**: Step 8 `pip install -e .` 后不要跑 `uv sync`, uv 会覆盖 editable install

### 2. NVFP4 模型部署

| 模型 | 路径 | 依赖 | 参考 |
|------|------|------|------|
| Qwen3.6-27B-NVFP4 | `~/models/Qwen3.6-27B-NVFP4` | vLLM 编译完成后 | `docs/nvfp4-sm120-analysis.md` |
| Qwen3.6-35B-A3B-NVFP4 | `~/models/Qwen3.6-35B-A3B-NVFP4` | vLLM 编译完成后 | `docs/nvfp4-sm120-analysis.md` |

**需要 sm_120 workaround**：
```bash
export FLASHINFER_CUDA_ARCH_LIST=12.0f
vllm serve ... --quantization modelopt --max-cudagraph-capture-size 64 --cudagraph-mode PIECEWISE
```

### 3. 修复 LiteLLM 代理 ✅

✅ **已修复** (2026-07-05)。LiteLLM 日志报 `No connected db` 错误。根因是 LiteLLM 认证代码路对
未识别 token 会 fallback 到 Prisma DB 查询 (user_api_key_auth.py:1645)，本机未配 DB。本机场景只需让
所有 client 发送 `master_key=sk-litellm-proxy` 走静态路径。

变动:
- `proxy-switch/litellm-proxy-config.template.yaml` — 补充 `sk-vllm-local` 到 api_keys 白名单
  双保险 (master_key 优先级高, 但万一未来 Agent 发别的 token 也能走静态表)。
- `~/.config/systemd/user/headroom-proxy.service` — `Environment=ANTHROPIC_API_KEY=sk-vllm-local`
  改为 `sk-litellm-proxy`，避免 headroom 转发被 LiteLLM 撞该错误。
- `~/.claude/settings.local.json` (用户 HOME) — URL 从 8787 改为 15721，token 从 sk-vllm-local 改为
  sk-litellm-proxy，并同时设 `ANTHROPIC_API_KEY` 和 `ANTHROPIC_AUTH_TOKEN`。
- `deploy/.claude/settings.local.json` (项目) — 同上更新。
- `docs/new-agent-onboarding.md` — 在 TL;DR 后补了"一键配置"示例。

验证: `claude --print --model claude-opus-4-8` 从 /home/xuefeiz2 返回成功，LiteLLM 返回 200 OK。

### 4. 修复 NetTorch / mihomo

- [ ] mihomo API (9097) 不响应，需用户通过 Clash Verge GUI 重启核心
- [ ] TUN 模式未生效（配置有 `tun.enable: true` 但无 TUN 设备）

---

## 🟡 中优先级

### 5. 各模型的 E2E 测试

所有模型部署子目录下的 E2E 测试。框架在 `~/deploy/model-deploy/e2e-test.py`，配置在 `~/deploy/model-deploy/e2e-test-config/`。

| 模型 | 配置 | 状态 |
|------|------|------|
| qwen35-9b-prod | `e2e-test-config/qwen35-9b-prod.yaml` | ✅ 上次通过 |
| qwopus-prod | `e2e-test-config/qwopus-prod.yaml` | ✅ 上次通过 |
| vllm-next (编译后) | `e2e-test-config/vllm-next.yaml` | ⏳ 需要编译完成 |
| qwen35-9b-deepseek | `e2e-test-config/qwen35-9b-deepseek-prod.yaml` | ❌ vLLM bug (vision encoder) |
| qwen25-14b-1m | `e2e-test-config/qwen25-14b-1m-prod.yaml` | ❌ vLLM bug (layer_idx) |

### 6. 更新 vllm-next/start.sh

部署脚本已创建，但需要在编译完成后验证参数是否匹配 NVFP4 模型。

---

## 🔵 低优先级

### 7. 代理环境变量

开机自动设置 `http_proxy=http://127.0.0.1:7897`，方便 CLI 工具走代理。

### 8. 拉取最新 vLLM 源码

修复 GitHub 网络问题后，拉取最新 main 分支确保 NVFP4 fix 最新。

---

## 2026-07-05 执行记录

### 问题 1: daemon 死循环 (Step 2/3 路径不匹配)
- **根因**: vLLM 0.23.1 的 CMake 用 Ninja generator，输出目录是 `cmake-build-release/`
- **脚本硬编码**: `cmake --build build --target X` — 找不到目录
- **修复**: `vllm-build.sh` 中所有 `cmake --build build` → `cmake --build cmake-build-release`
- **状态**: Step 2 的 cmake 配置成功，生成 `cmake-build-release/`

### 问题 2: Step 3/4/5 的 target 名称不匹配
- **根因**: vLLM 0.23.1 的 CMake 结构变了，旧 target 名不存在
  - `_C` → `_C_stable_libtorch`
  - `_C_stable_libtorch` → `_moe_C_stable_libtorch`
  - `_moe_C` → `_deep_gemm_C`
- **修复**: `vllm-build.sh` 中 step_3/4/5 函数改用新 target 名
- **状态**: Step 3/4/5/6 已完成，Step 7 安装失败

### 问题 3: MLIR 版本不兼容
- **根因**: triton v3.6.0（与 vLLM 0.23.1 绑定的 triton_kernels）在 `Membar.cpp` 使用
  `LocalBarrierOp::create()` API。MLIR 18+ 将 `::create()` 替换为 `::build()`，
  MLIR 19/20 彻底移除 `::create()`，导致编译失败：
  ```
  error: 'create' is not a member of 'mlir::triton::gpu::LocalBarrierOp'
  ```
- **版本对应**:
  - triton v3.6.0 要求 MLIR 18（`::create()` deprecated 但可用）
  - 系统原装 MLIR 20（`::create()` 不存在）→ 编译失败
  - MLIR 18 和 MLIR 20 在 Ubuntu 24.04 中互斥
- **安装步骤** (按顺序):
  1. ✅ `sudo apt-get install -y libmlir-18 libmlir-18-dev`（已替换 MLIR 20）
  2. ✅ `sudo apt-get install -y llvm-18 llvm-18-dev`（已存在）
  3. ✅ `sudo apt-get install -y mlir-18-tools`（已安装，含 13 个工具）
  4. ✅ `sudo apt-get install -y libedit-dev`（已安装）
  5. ✅ `sudo apt-get install -y libmlir-19 libmlir-19-dev mlir-19-tools`（已安装，替换 MLIR 18）
  6. ⏳ `sudo apt-get install -y llvm-19-dev`（MLIR 19 需要 `LLVMConfig.cmake`，缺 `llvm-19-dev`）
- **⚠️ 重要**: 安装 MLIR 18 后，CMake 配置（Step 2）需要重新运行
  因为 `cmake-build-release/` 缓存中记录了 MLIR 20 的路径，切换到 MLIR 18 后需要 clean rebuild
- **后续步骤**: 重置到 Step 2 → 重启 daemon → 重新编译

### 当前状态 (2026-07-05 ~14:00)
- MLIR 18 已安装替换 MLIR 20
- 需要: `echo 2 > ~/.local/state/vllm-build/next_step` → `systemctl --user restart vllm-builder.service`
- Step 2 的 cmake-build-release 需要 clean 后重新配置（MLIR 路径已变）

### 修改的文件
| 文件 | 改动 |
|------|------|
| `vllm-next/vllm-build.sh` | `cmake --build build` → `cmake --build cmake-build-release`（3 处） |
| `vllm-next/vllm-build.sh` | step_3: `_C` → `_C_stable_libtorch` |
| `vllm-next/vllm-build.sh` | step_4: `_C_stable_libtorch` → `_moe_C_stable_libtorch` |
| `vllm-next/vllm-build.sh` | step_5: `_moe_C` → `_deep_gemm_C` |

---

## 参考文档索引

| 文档路径 | 内容 |
|----------|------|
| `docs/vllm-compile-plan.md` | 完整编译方案（含 OOM 分析） |
| `docs/vllm-build-log.md` | 编译日志（Step 0-2 已记录） |
| `docs/nvfp4-sm120-analysis.md` | NVFP4 sm_120 bug 分析 + workaround |
| `docs/nvfp4-research-report.html` | NVFP4 完整调研 HTML 报告 |
| `docs/new-agent-onboarding.md` | 新 Agent 配置指南 |
| `docs/agent-chain-topology.md` | Agent 链路拓扑 |
| `/tmp/handoff-vllm-compilation.md` | 上一个 session 的 handoff 文档 |
