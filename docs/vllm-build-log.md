# vLLM 编译日志

> 项目：vllm-next (`~/deploy/vllm-next/`)
> 源码：`~/3rd/llm_inference/vllm/` (branch: `0703`)
> GPU：RTX PRO 6000 Blackwell (sm_120)
> 编译日期：2026-07-04

---

## Step 0: 准备环境 ✅

| 项 | 结果 |
|----|------|
| ccache | ✅ 4.9.1，5 GB |
| vllm-next | ✅ 项目存在 |
| vLLM 源码 | ✅ `0703`, commit `2b802ad5b` (Jul 3) |
| 工具链 | ✅ CUDA 13.2 / cmake 4.3.2 / ninja 1.13.0 |

## Step 1: 编译依赖安装 ✅

| 操作 | 结果 |
|------|------|
| pyproject.toml | ✅ 移除 `vllm==0.24.0` |
| uv pip install | ✅ 41 包（PyTorch 2.11.0+cu130, numpy 2.5.0）|

### 输出 Trace
```
$ uv pip install -r requirements/build/cuda.txt
Resolved 202 packages in 0.71ms
Installed 41 packages in 3.42s
  torch==2.11.0+cu130
  ninja==1.13.0
  cmake==4.3.2
  ...
```

## Step 2: CMake 配置

**状态：❌ 首次失败 → 🔧 修复中**

### 第一次尝试（原始命令）

```bash
CMAKE_BUILD_PARALLEL_LEVEL=2 cmake --preset release \
  -DCMAKE_CUDA_ARCHITECTURES='120' \
  -DVLLM_ATTENTION_BACKEND=FLASHINFER
```

### 失败原因：网络不通，无法拉取 triton_kernels

```
FetchContent: Failed to clone https://github.com/triton-lang/triton.git
gnutls_handshake() failed: The TLS connection was non-properly terminated.
```

虽然 `.deps/triton_kernels-src/` 已经存在，但 CMake 的 `FetchContent` 默认去 GitHub 拉取。

### 附加发现

| 发现 | 说明 |
|------|------|
| CUDA arch 自动检测 | 包含 sm_120/120a/121/121a/120f 等 — ✅ sm_120 已识别 |
| cmake 警告 | 需用 `TORCH_CUDA_ARCH_LIST` 而非 `CMAKE_CUDA_ARCHITECTURES` |
| flashinfer | ❌ 未安装在 vllm-next venv 中 |
| triton | ✅ 安装于系统 `.venv/`，但不在 vllm-next venv 中 |

### 修复方案

重新运行 CMake 配置，用以下参数绕过网络问题：

| 环境变量 | 值 | 原因 |
|----------|-----|------|
| `TRITON_KERNELS_SRC_DIR` | `~/.deps/triton_kernels-src/` | 指向本地 triton checkout |
| `TORCH_CUDA_ARCH_LIST` | `12.0` | 仅编译 sm_120，减少编译时间 |
| `CMAKE_BUILD_PARALLEL_LEVEL` | `2` | 防止 OOM |

### 重试命令

```bash
cd ~/3rd/llm_inference/vllm
TRITON_KERNELS_SRC_DIR=$PWD/.deps/triton_kernels-src \
TORCH_CUDA_ARCH_LIST="12.0" \
CMAKE_BUILD_PARALLEL_LEVEL=2 \
cmake --preset release \
  -DVLLM_ATTENTION_BACKEND=FLASHINFER
```
