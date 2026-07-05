# vLLM 编译依赖链完整指引

> 生成日期：2026-07-05
> vLLM 源码版本：`2b802ad5b` (2026-07-03)
> 本文件是编译 vLLM 的 **唯一权威参考**，任何编译失败都应追溯到此文档。

---

## 一、系统环境（本机器）

| 项目 | 版本 | 说明 |
|------|------|------|
| OS | Ubuntu 24.04.4 LTS (Noble Numbat) | 内核 6.17.0-35-generic |
| CPU | Intel Core Ultra 9 285K (Arrow Lake) | 24 核，24 线程 |
| GPU | NVIDIA RTX PRO 6000 Blackwell Workstation | SM 12.0 (sm_120) |
| CUDA | 13.2.78 (`/usr/local/cuda`) | NVCC 13.2 |
| Python | 3.12.3 | 系统 Python |
| PyTorch | 2.11.0+cu130 | venv 中通过 `uv sync` 安装 |
| GCC / C++ | 13.3.0 | 系统默认 |
| CMake | 4.3.2 | |
| Ninja | 1.13.0 (Kitware pipe) | |
| ccache | 4.9.1 | |

---

## 二、vLLM 源码版本

| 项目 | 值 |
|------|-----|
| **Commit** | `2b802ad5b699a4be82627f568e778f35995601e2` |
| **日期** | 2026-07-03 16:29:43 +0800 |
| **消息** | Merge remote-tracking branch 'origin/main' into learning-journal-2026-05-07 |
| **Tag** | `v0.23.1rc0-774-g2b802ad5b` |
| **路径** | `~/3rd/llm_inference/vllm/` |

---

## 三、所有源码依赖（按 vLLM CMake 构建顺序）

vLLM 使用 CMake FetchContent 机制自动拉取以下子项目。**本地 `~/.deps/` 下的源码是预先通过 FetchContent 拉取并缓存的**。

### 3.1 triton_kernels（最关键依赖）

| 项目 | 值 |
|------|-----|
| **vLLM CMake 期望版本** | `v3.5.1` (在 `cmake/external_projects/triton_kernels.cmake` 中定义 `DEFAULT_TRITON_KERNELS_TAG`) |
| **v3.5.1 Commit** | `0add68262ab0a2e33b84524346cb27cbb2787356` |
| **v3.5.1 日期** | 2025-11-11 11:12:26 -0500 |
| **v3.5.1 消息** | Enable release to pypi for release 3.5.1 |
| **v3.5.1 LLVM Hash** | `7d5de3033187c8a3bb4d2e322f5462cdaf49808f` (对应 **LLVM 18.x**) |
| **vLLM 拉取方式** | `FetchContent_Declare(GIT_REPOSITORY https://github.com/triton-lang/triton.git GIT_TAG v3.5.1 SOURCE_SUBDIR python/triton_kernels/triton_kernels)` |
| **本地路径** | `~/3rd/llm_inference/vllm/.deps/triton_kernels-src/` |
| **本地当前版本** | **`v3.5.1`** ✅ (之前误用了 v3.6.0，已修正) |
| **系统需要** | **MLIR 18** (`libmlir-18-dev`) + `mlir-18-tools` + `llvm-18-dev` |

> **⚠️ 核心问题**：vLLM CMake 期望 triton v3.5.1，但本地 `triton_kernels-src` 曾误用了 v3.6.0。
> - v3.6.0 需要 LLVM 19（hash `f6ded0be897e2878612dd903f7e8bb85448269e5`），MLIR 19+ 的 API 与 v3.5.1 代码不兼容
> - **必须使用 v3.5.1**，它对应 MLIR 18 的 `::create()` API

**本地 triton_kernels 已确认：**
```bash
git -C ~/3rd/llm_inference/vllm/.deps/triton_kernels-src log -1 --format="%H %ci %s"
# 输出: 0add68262ab0a2e33b84524346cb27cbb2787356 2025-11-11 11:12:26 -0500 Enable release to pypi for release 3.5.1
```

**triton_kernels 自身 Python 构建依赖：**
| 依赖 | 最低版本 | 本机状态 |
|------|----------|----------|
| setuptools | >= 40.8.0 | ✅ 已安装 (通过 uv sync 安装) |
| wheel | 任意 | ✅ 已安装 |
| cmake | >= 3.20, < 4.0 | ⚠️ 本机 4.3.2（可能需降级） |
| ninja | >= 1.11.1 | ✅ 本机 1.13.0 |
| pybind11 | >= 2.13.1 | ✅ 已安装 |
| lit | 任意 | ✅ 已安装 |

---

### 3.2 cutlass

| 项目 | 值 |
|------|-----|
| **Commit** | `da5e086dab31d63815acafdac9a9c5893b1c69e2` |
| **日期** | 2026-03-17 00:58:41 -0400 |
| **消息** | v4.4.2 update. (#3105) |
| **本地路径** | `~/3rd/llm_inference/vllm/.deps/cutlass-src/` |
| **系统需要** | CUDA 13.2 + nvcc |

---

### 3.3 flashmla

| 项目 | 值 |
|------|-----|
| **Commit** | `a6ec2ba7bd0a7dff98b3f4d3e6b52b159c48d78b` |
| **日期** | 2026-04-20 07:51:03 -0700 |
| **消息** | Optional output buffer for decode and prefill kernel |
| **本地路径** | `~/3rd/llm_inference/vllm/.deps/flashmla-src/` |
| **系统需要** | CUDA 13.2 |

---

### 3.4 deepgemm

| 项目 | 值 |
|------|-----|
| **Commit** | `891d57b4db1071624b5c8fa0d1e51cb317fa709f` |
| **日期** | 2026-04-24 18:41:37 +0800 |
| **消息** | Add various optimizations and Mega MoE benchmarks (#316) |
| **本地路径** | `~/3rd/llm_inference/vllm/.deps/deepgemm-src/` |
| **系统需要** | CUDA 13.2 |

---

### 3.5 qutlass

| 项目 | 值 |
|------|-----|
| **Commit** | `830d2c4537c7396e14a02a46fbddd18b5d107c65` |
| **日期** | 2025-09-08 11:23:22 +0200 |
| **消息** | add sm120 check for ada prototype |
| **本地路径** | `~/3rd/llm_inference/vllm/.deps/qutlass-src/` |
| **系统需要** | CUDA 13.2 |

---

### 3.6 vllm-flash-attn

| 项目 | 值 |
|------|-----|
| **Commit** | `f5bc33cfc02c744d24a2e9d50e6db656de40611c` |
| **日期** | 2026-04-03 18:16:33 -0400 |
| **消息** | Merge pull request #130 from IwakuraRein/enable-hdim-512-sm90-vllm |
| **本地路径** | `~/3rd/llm_inference/vllm/.deps/vllm-flash-attn-src/` |
| **系统需要** | CUDA 13.2 |

---

### 3.7 fmha_sm100

| 项目 | 值 |
|------|-----|
| **Commit** | (未查询到) |
| **本地路径** | `~/3rd/llm_inference/vllm/.deps/fmha_sm100-src/` |
| **系统需要** | CUDA 13.2 (SM100/Blackwell 专用) |

---

## 四、系统软件包依赖（按编译阶段）

### 4.1 CMake 配置阶段 (Step 2)

| 包 | 必需版本 | 本机状态 | 说明 |
|----|----------|----------|------|
| **libmlir-18-dev** | 1:18.1.3 | ❌ **缺失** | 提供 `MLIRConfig.cmake`。当前 MLIR 19 已安装（`libmlir-19-dev`），需要替换为 MLIR 18 |
| **libmlir-18** | 1:18.1.3 | ❌ **缺失** | MLIR 18 runtime（由 -dev 包依赖拉入） |
| **mlir-18-tools** | 1:18.1.3 | ⚠️ 已装 runtime 但缺 dev | 提供 `mlir-pdll`、`mlir-tblgen`、`mlir-opt` 等 13 个工具 |
| **llvm-18-dev** | 1:18.1.3 | ✅ 已安装 | 提供 `LLVMConfig.cmake` |
| **llvm-18** | 1:18.1.3 | ✅ 已安装 | LLVM 18 runtime |
| **llvm-18-tools** | 1:18.1.3 | ✅ 已安装 | |
| **libedit-dev** | 3.1-20230828-1build1 | ✅ 已安装 | triton_kernels 编译需要 `readline.h` |
| **libz3-dev** | 4.8.12-3.1build1 | ✅ 已安装 | |
| **libffi-dev** | 3.4.6-1build1 | ✅ 已安装 | |
| **libxml2-dev** | 2.9.14+dfsg-1.3ubuntu3.8 | ✅ 已安装 | |
| **libncurses-dev** | 6.4+20240113-1ubuntu2.1 | ✅ 已安装 | |

### 4.2 编译阶段 (Step 3-7)

| 包 | 必需版本 | 本机状态 | 说明 |
|----|----------|----------|------|
| **gcc / g++** | 13.3.0 | ✅ 已安装 | C/C++ 编译器 |
| **nvcc** | CUDA 13.2.78 | ✅ 已安装 | CUDA 编译器 |
| **nccl** | 2.30.4-1+cuda13.2 | ✅ 已安装 | `libnccl-dev` + `libnccl2` |
| **cmake** | >= 3.26.1 | ✅ 本机 4.3.2 | |
| **ninja** | 任意 | ✅ 本机 1.13.0 | |
| **ccache** | 任意 | ✅ 本机 4.9.1 | |
| **pybind11** | >= 2.13.1 | ✅ 已安装 (Python 包) | |
| **setuptools** | >= 77.0.3, < 81.0.0 | ✅ 已安装 (Python 包) | |

### 4.3 Python 环境依赖

| 包 | 必需版本 | 本机状态 | 说明 |
|----|----------|----------|------|
| **Python** | 3.12.x | ✅ 本机 3.12.3 | venv: `~/deploy/vllm-next/.venv/` |
| **torch** | 2.11.0 | ✅ 已安装 (通过 uv sync) | CUDA 130 |
| **protobuf** | >= 5.29.6 (排除 6.30+) | ✅ 已安装 (通过 uv sync) | |

---

## 五、缺失项与修复命令

### 5.1 必须安装/替换的软件

| 当前状态 | 需要 | 修复命令 |
|----------|------|----------|
| MLIR 19 已安装（`libmlir-19-dev`） | **MLIR 18**（`libmlir-18-dev`） | `sudo apt-get install -y libmlir-18-dev mlir-18-tools` |
| | | 这会自动卸载 MLIR 19，安装 MLIR 18 |
| triton_kernels 已切回 v3.5.1 ✅ | 无需操作 | |
| llvm-18-dev 已安装 ✅ | 无需操作 | |
| libedit-dev 已安装 ✅ | 无需操作 | |

### 5.2 为什么必须是 MLIR 18

| triton_kernels 版本 | LLVM Hash | 需要 LLVM | 需要 MLIR | API | 本机状态 |
|---------------------|-----------|-----------|-----------|-----|----------|
| v3.5.1 ✅ | `7d5de3033187c8a3bb4d2e322f5462cdaf49808f` | 18.x | 18 | `::create()` (deprecated 但可用) | 需安装 MLIR 18 |
| v3.6.0 ❌ | `f6ded0be897e2878612dd903f7e8bb85448269e5` | 19.1.x | 19+ | `::build()` (MLIR 18 无此 API) | 本机有 MLIR 19 |

> triton_kernels 的 `cmake/llvm-hash.txt` 指定了编译时需要的 LLVM 版本 hash：
> - v3.5.1: `7d5de3033187c8a3bb4d2e322f5462cdaf49808f` → LLVM 18
> - v3.6.0: `f6ded0be897e2878612dd903f7e8bb85448269e5` → LLVM 19
>
> 本机 triton_kernels 已切回 v3.5.1，因此需要 MLIR 18。

---

## 六、执行步骤（按顺序）

### 第 1 步：安装/替换 MLIR 18

```bash
sudo apt-get install -y libmlir-18-dev mlir-18-tools
```

> 此命令会自动移除 MLIR 19。MLIR 18 和 19 在 Ubuntu 24.04 中互斥。

### 第 2 步：验证 MLIR 18 安装

```bash
dpkg -l | grep "^ii" | grep -E "mlir-18|llvm-18" | awk '{print $2, $3}'
```

预期输出应包含：
```
libmlir-18:amd64 1:18.1.3-1ubuntu1
libmlir-18-dev:amd64 1:18.1.3-1ubuntu1
llvm-18:amd64 1:18.1.3-1ubuntu1
llvm-18-dev:amd64 1:18.1.3-1ubuntu1
mlir-18-tools:amd64 1:18.1.3-1ubuntu1
```

### 第 3 步：清理旧 CMake 缓存（MLIR 20/19 的路径）

```bash
rm -rf ~/3rd/llm_inference/vllm/cmake-build-release/CMakeCache.txt
rm -rf ~/3rd/llm_inference/vllm/cmake-build-release/CMakeFiles
```

### 第 4 步：重置状态并重启 daemon

```bash
echo 2 > ~/.local/state/vllm-build/next_step
systemctl --user restart vllm-builder.service
```

### 第 5 步：监控进度

```bash
# 查看当前状态
cat ~/.local/state/vllm-build/next_step

# 实时查看日志
tail -f ~/.local/state/vllm-build/build.log
```

---

## 七、编译步骤时间线（参考）

| Step | 操作 | 预期耗时 | 说明 |
|------|------|----------|------|
| 2 | `cmake --preset release` | ~3 min | 配置 CMake，生成 `cmake-build-release/` |
| 3 | `cmake --build cmake-build-release --target _C_stable_libtorch -j2` | ~6 min | C++ 核心 + libtorch |
| 4 | `cmake --build cmake-build-release --target _moe_C_stable_libtorch -j2` | ~5 min | MoE 路由 |
| 5 | `cmake --build cmake-build-release --target _deep_gemm_C -j2` | ~20 sec | DeepGEMM |
| 6 | `cmake --build cmake-build-release --target cumem_allocator -j2` | ~1 sec | |
| 7 | `cmake --build cmake-build-release --target install -j2` | ~3-5 min | 安装所有产物 |
| 8 | `pip install -e . --no-build-isolation` | ~1 min | Python editable install |

---

## 八、已知脚本改动

`vllm-next/vllm-build.sh` 中有以下改动（与 vLLM 源码无关）：

| 改动 | 原因 |
|------|------|
| `cmake --build build` → `cmake --build cmake-build-release`（3 处） | vLLM CMake 用 Ninja generator，输出目录是 `cmake-build-release` |
| step_3: `_C` → `_C_stable_libtorch` | vLLM 0.23.1 的 target 改名 |
| step_4: `_C_stable_libtorch` → `_moe_C_stable_libtorch` | vLLM 0.23.1 的 target 改名 |
| step_5: `_moe_C` → `_deep_gemm_C` | vLLM 0.23.1 的 target 改名 |

---

## 九、关键文件路径索引

| 文件 | 用途 |
|------|------|
| `~/3rd/llm_inference/vllm/` | vLLM 源码 |
| `~/3rd/llm_inference/vllm/cmake/external_projects/triton_kernels.cmake` | triton_kernels 版本定义 (`v3.5.1`) |
| `~/3rd/llm_inference/vllm/.deps/triton_kernels-src/` | triton_kernels 本地源码 |
| `~/3rd/llm_inference/vllm/.deps/triton_kernels-src/cmake/llvm-hash.txt` | triton_kernels 绑定的 LLVM hash |
| `~/deploy/vllm-next/` | vLLM 编译目标 venv |
| `~/deploy/vllm-next/vllm-build.sh` | 编译脚本 |
| `~/deploy/vllm-next/vllm-build.zsh` | ZSH CLI 封装 |
| `~/.config/systemd/user/vllm-builder.service` | systemd 守护进程 |
| `~/.local/state/vllm-build/` | 状态文件 + 日志 |
