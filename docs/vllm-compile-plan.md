# vLLM 源码编译方案 — vllm-next

> 目标：将 `~/3rd/llm_inference/vllm/` 本地源码编译安装到 `~/deploy/vllm-next/.venv/`，支持 NVFP4、Blackwell (sm_120)、CUDA 13.2

---

## 1. 源码状态评估

| 项目 | 状态 |
|------|------|
| 当前分支 | `0703`（昨天新建，和 `learning-journal-2026-05-07` 同一 commit） |
| 最近 commit | `2b802ad5b` — Merge origin/main into learning-journal-2026-05-07 (Jul 3) |
| NVFP4/modelopt 支持 | ✅ **有** — `vllm/model_executor/kernels/linear/nvfp4/` 目录存在，30+ 文件引用 |
| 能否拉取最新代码 | ❌ 网络问题（`gnutls_handshake()` failed），待修复 |
| 子模块 `.deps/` | ✅ 已存在（cutlass, deepgemm, flashmla 等） |
| 之前编译过的产物 | ❌ 无 — `build/` 空，`CMakeCache.txt` 不存在 |
| 当前 Python 环境是否已安装 vLLM | ❌ 否 |

**结论：源码已包含 NVFP4 支持。** 既然无法拉取最新，当前代码也完全可用（昨天刚 merge 了 upstream main）。

---

## 2. 硬件环境

| 资源 | 值 | 编译影响 |
|------|-----|---------|
| **GPU** | RTX PRO 6000 Blackwell (sm_120) | 需要 CUDA >= 12.0，已满足 |
| **CUDA** | **13.2** (`nvcc` release 13.2, V13.2.78) | ✅ 最新，完全支持 Blackwell |
| **PyTorch** | 2.11.0+cu130 | 注意：PyTorch 编译于 CUDA 13.0，但 nvcc 13.2 兼容 |
| **CPU** | **8 cores** | ⚠️ 默认 -j8 会导致 OOM |
| **系统内存** | ~**23 GB 可用** | ⚠️ 编译 CUDA kernel 时每个文件可能消耗 2-3 GB |
| **ccache** | **❌ 未安装** | 需要先安装，增量编译必备 |

---

## 3. 编译 OOM 根因分析

vLLM 的 CUDA kernel 大量使用 C++ 模板元编程。编译时，编译器需要将模板实例化为具体的 CUDA 设备代码（PTX/SASS），这个过程：

1. **单个 .cu 文件可能消耗 2-3 GB 内存** — 因为模板展开后产生大量设备代码
2. **Ninja 默认启动 N 个并行编译任务**（N = CPU core 数）
3. 在 8 core 机器上，`-j8` 意味着 **最多同时 8 × 3GB = 24 GB** 内存需求
4. 系统只有 ~23 GB 可用 → **必然 OOM**

### 解决方案

**核心原则：限制并行度 + ccache 增量缓存**

| 措施 | 说明 |
|------|------|
| `MAX_JOBS=2` 或 `-j2` | 把并行编译任务限制为 2，内存需求降至 4-6 GB |
| 安装 ccache | 增量编译时缓存已编译对象，二次编译只需几秒 |
| 分步编译 | 将 build 拆成 8 个独立步骤，每步可单独重试 |

---

## 4. 完整编译步骤

### 步骤 0：准备环境

```bash
# 1. 安装 ccache（增量编译缓存）
sudo apt install ccache -y
ccache --version  # 确认安装成功
ccache --max-size=10G  # 设置缓存上限 10GB

# 2. 检查 vllm-next venv 是否存在，创建 if needed
cd ~/deploy/vllm-next
uv sync  # 安装基础依赖（包含 PyTorch 2.11.0+cu130）
```

### 步骤 1：安装编译依赖

```bash
cd ~/3rd/llm_inference/vllm

# 激活 vllm-next 的 venv
source ~/deploy/vllm-next/.venv/bin/activate

# 安装编译依赖（来自 vLLM 官方）
pip install -r requirements/build/cuda.txt

# 确认关键工具可用
which cmake && cmake --version | head -1
which ninja && ninja --version
nvcc --version | tail -1
```

### 步骤 2：CMake 配置

```bash
# 生成 CMake presets（自动检测系统信息）
python tools/generate_cmake_presets.py

# 配置为 Release 模式，限制并行度
CMAKE_BUILD_PARALLEL_LEVEL=2 cmake --preset release \
  -DCMAKE_CUDA_ARCHITECTURES="120" \
  -DVLLM_ATTENTION_BACKEND=FLASHINFER

# 验证配置成功
grep -E "CMAKE_BUILD_PARALLEL_LEVEL|MAX_JOBS" build/CMakeCache.txt
```

> **VLLM_ATTENTION_BACKEND 选择**：官方文档说 flashinfer 对纯文本模型快 10-20%。NVFP4 模型（Qwen3.6-27B/35B）是纯文本的，所以用 `FLASHINFER`。如果需要跑多模态模型（如 DeepSeek V4 Flash），可以用 `TRITON_ATTN`。

### 步骤 3-8：分步编译（核心）

按以下顺序分步编译，每步完成后**确认没有 OOM** 再继续：

```bash
# 限制并行度的关键：在每步前设置 MAX_JOBS
export MAX_JOBS=2

# ── Step 3: 核心 _C 库（最耗内存！） ──
echo "Step 3: Compiling _C core library..."
MAX_JOBS=2 cmake --build build --target _C -j2
# 预计耗时：15-30 分钟
# 预期内存：4-6 GB

# ── Step 4: Stable libtorch ──
echo "Step 4: Compiling _C_stable_libtorch..."
MAX_JOBS=2 cmake --build build --target _C_stable_libtorch -j2

# ── Step 5: MoE kernels（NVFP4 需要） ──
echo "Step 5: Compiling _moe_C..."
MAX_JOBS=2 cmake --build build --target _moe_C -j2

# ── Step 6: CUDA memory allocator ──
echo "Step 6: Compiling cumem_allocator..."
MAX_JOBS=2 cmake --build build --target cumem_allocator -j2

# ── Step 7: 安装编译产物到源码目录 ──
echo "Step 7: Installing compiled libs..."
cmake --build build --target install -j2

# ── Step 8: Python editable install ──
echo "Step 8: Installing vLLM as editable package..."
VLLM_USE_PRECOMPILED=1 pip install -e . --no-build-isolation
```

### 步骤 9：验证

```bash
# 验证安装
python -c "import vllm; print(f'vLLM version: {vllm.__version__}')"
python -c "from vllm.model_executor.kernels.linear.nvfp4 import *; print('NVFP4 kernels: OK')"
vllm serve --help | grep -i modelopt  # 确认 --quantization modelopt 参数存在
```

---

## 5. 如果编译到某一步失败了怎么办

增量编译的优势在这里：

| 失败场景 | 处理方式 |
|----------|----------|
| Step 3 OOM | 设置 `MAX_JOBS=1` 重试（更慢但不会 OOM） |
| Step 3-6 某步失败 | 修复错误后直接重跑那一步，之前的编译产物仍在 |
| 改了源码 | 从 Step 7 重跑（`cmake --build build --target install`）+ Step 8 |
| 想从头重编 | `rm -rf build/`，从 Step 2 重新开始 |

---

## 6. 关于源代码是否需要更新

当前无法拉取 GitHub（`gnutls_handshake()` 失败）。

不过对于你的需求：

| 模型 | 当前源码 (Jul 3) 是否够 |
|------|----------------------|
| Qwen2.5-14B-1M | ✅ **够** — `layer_idx` 参数在 main 分支已有 |
| Qwen3.5-9B-DeepSeek-V4-Flash | ✅ **大概率够** — vision encoder 实现已完善 |
| NVFP4 (27B / 35B-A3B) | ✅ **够** — `nvfp4/` 目录 + `modelopt` 路径都在 |

如果需要拉取最新代码，先把网络问题修了（可能是 DNS 或证书问题）：
```bash
# 临时方案：用 https 替代 git 协议
git config --global url."https://github.com/".insteadOf git@github.com:
# 或者检查证书
sudo update-ca-certificates
```

---

## 7. 编译后部署计划

编译完成后，`vllm-next` 就可以启动 NVFP4 模型了：

### NVFP4 部署命令（来自 HF 官方）

```bash
# Qwen3.6-27B-NVFP4
vllm serve /home/xuefeiz2/models/Qwen3.6-27B-NVFP4 \
  --port 9070 \
  --quantization modelopt \
  --max-model-len 262144 \
  --kv-cache-dtype fp8 \
  --reasoning-parser qwen3 \
  --trust-remote-code

# Qwen3.6-35B-A3B-NVFP4（高级配置）
vllm serve /home/xuefeiz2/models/Qwen3.6-35B-A3B-NVFP4 \
  --port 9070 \
  --quantization modelopt \
  --max-model-len 262144 \
  --attention-backend flashinfer \
  --moe-backend marlin \
  --kv-cache-dtype fp8 \
  --reasoning-parser qwen3 \
  --trust-remote-code
```

---

## 8. 显存预期

| 模型 | 量化 | 理论权重大小 | 预期实际占用 |
|------|------|-------------|-------------|
| Qwen3.6-27B-FP8 | FP8 (当前) | ~27 GB | ~30-35 GB |
| **Qwen3.6-27B-NVFP4** | **W4A16** | **~10 GB** | **~15-20 GB** |
| Qwen3.6-35B-A3B-NVFP4 | W4A16 + MoE | ~7 GB (active) | ~12-18 GB |

NVFP4 相比当前 FP8 部署，显存降低约 **40-50%**，可以空出更多显存给 KV cache 和更大 batch size。

---

## 参考文档

- 现有编译指南（你昨天生成的）：`~/3rd/llm_inference/vllm/vllm-compilation-guide.html`
- vLLM 官方增量构建文档：`~/3rd/llm_inference/vllm/docs/contributing/incremental_build.md`
- NVIDIA HF 模型页：
  - https://huggingface.co/nvidia/Qwen3.6-27B-NVFP4
  - https://huggingface.co/nvidia/Qwen3.6-35B-A3B-NVFP4
