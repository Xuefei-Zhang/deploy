# vLLM Build Domain Model

## 领域概念

### 1. 构建产物 (Build Artifacts)

| 产物 | 类型 | 用途 |
|------|------|------|
| `_C_stable_libtorch.abi3.so` | CUDA kernel 扩展 | vLLM 核心 CUDA kernel |
| `_moe_C_stable_libtorch.abi3.so` | CUDA kernel 扩展 | Mixture-of-Experts kernel |
| `_deep_gemm_C.abi3.so` | CUDA kernel 扩展 | DeepGEMM matrix multiplication |
| `cumem_allocator.abi3.so` | CUDA kernel 扩展 | CUDA memory allocator |
| `vllm/third_party/triton_kernels/` | Python 模块 | Triton kernel 运行时 |

### 2. 外部依赖 (External Dependencies)

| 依赖 | 来源 | MLIR 需求 |
|------|------|----------|
| triton_kernels (v3.5.1) | OpenAI triton 仓库 | **是** (编译 MLIR dialect) |
| cutlass | NVIDIA CUTLASS | 否 |
| deepgemm | vLLM 项目 | 否 |
| flashmla | vLLM 项目 | 否 |
| qutlass | IST-DASLab | 否 |
| fmha_sm100 | vLLM 项目 (MSA) | 否 |
| vllm-flash-attn | vLLM 项目 | 否 |

### 3. 构建阶段 (Build Phases)

```
CMake Configure (Step 2)
    ↓
    ┌─────────────────────────────────────────────┐
    │  CMake Build (Steps 3-6, per target)        │
    │  _C_stable_libtorch → 15-30 min             │
    │  _moe_C_stable_libtorch → 5-10 min          │
    │  _deep_gemm_C → 2-5 min                     │
    │  cumem_allocator → 1-2 min                  │
    └─────────────────────────────────────────────┘
    ↓
CMake Install (Step 7) → 拷贝产物到 vllm/ 源码树
    ↓
Pip Install (Step 8) → editable install 到 .venv
```

### 4. 状态管理 (State Management)

| 状态 | 位置 | 内容 |
|------|------|------|
| `next_step` | `~/.local/state/vllm-build/next_step` | 下一步要执行的 step 编号 (2-8 或 "DONE") |
| `build.log` | `~/.local/state/vllm-build/build.log` | 构建日志 |
| CMakeCache.txt | `~/3rd/llm_inference/vllm/cmake-build-release/CMakeCache.txt` | CMake 缓存（路径、版本） |

### 5. 环境变量

| 变量 | 用途 |
|------|------|
| `TRITON_KERNELS_SRC_DIR` | 指向本地 triton_kernels 源码 |
| `MLIR_DIR` | 覆盖 CMake 自动检测的 MLIR 路径 |
| `TORCH_CUDA_ARCH_LIST` | CUDA 架构列表 (12.0 for Blackwell) |
| `VLLM_USE_PRECOMPILED` | 使用预编译 wheel 而不是从源码编译 |
| `CMAKE_BUILD_PARALLEL_LEVEL` | 并行构建数量 |

### 6. 关键路径

```
~/3rd/llm_inference/vllm/                    # vLLM 源码根目录
├── .deps/                                   # 本地依赖源码
│   ├── triton_kernels-src/                 # Triton kernels (需要 MLIR)
│   ├── cutlass-src/                        # CUTLASS
│   ├── deepgemm-src/                       # DeepGEMM
│   ├── flashmla-src/                       # FlashMLA
│   ├── qutlass-src/                        # QUTLASS
│   └── vllm-flash-attn-src/               # vLLM Flash Attention
├── cmake-build-release/                    # CMake 构建输出
│   ├── _deps/                              # FetchContent 的 build output
│   ├── *.so                                # 编译产物
│   └── CMakeCache.txt                      # 缓存
└── cmake/external_projects/                # CMake 外部项目定义

~/deploy/vllm-next/                         # 部署目录
├── vllm-build.sh                           # 构建脚本
├── vllm-build.zsh                          # ZSH wrapper
├── services/vllm-builder.service           # systemd 服务
├── .venv/                                  # Python 虚拟环境
└── start.sh                                # 启动脚本
```

### 7. 决策记录 (ADRs)

| 决策 | 日期 | 原因 |
|------|------|------|
| MLIR 锁定到 20 | 2026-07-06 | 唯一可用版本，triton_kernels v3.5.1 必须依赖 |
| triton_kernels 降级到 v3.5.1 | vLLM 上游 | gpt-oss 性能优化 |
| 使用 CMake 而不是 pip 编译 | vLLM 官方 | 增量编译支持 |
| 不删除 cmake-build-release/ | 2026-07-06 | 避免重新下载 FetchContent 依赖 |
