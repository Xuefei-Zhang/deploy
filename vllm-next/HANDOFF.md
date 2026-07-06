# vLLM Build Handoff — Complete

## Status: ✅ BUILD COMPLETE

**vLLM Version**: `0.23.1rc1.dev774+g2b802ad5b.d20260706`
**Source**: `~/3rd/llm_inference/vllm/`
**Deploy venv**: `~/deploy/vllm-next/.venv/`
**State file**: `DONE`

## What was built

### C++ Extensions (via cmake + ninja, ~55 min)
16 compiled `.so` files in `~/3rd/llm_inference/vllm/vllm/`:
- `_C_stable_libtorch.abi3.so` — Stable Torch C++ bindings
- `_moe_C_stable_libtorch.abi3.so` — Mixture of Experts (stable torch)
- `_qutlass_C.abi3.so` — Qutlass quantization kernel
- `_flashmla_C.abi3.so` — Flash MLA (Multi-Head Latent Attention)
- `_flashmla_extension_C.abi3.so` — Flash MLA extensions
- `_rust_tool_parser.abi3.so` — Rust-based tool parser
- `cumem_allocator.abi3.so` — CUDA memory allocator
- `fs_io_C.abi3.so` — File system I/O
- `spinloop.abi3.so` — Spinlock primitives
- `third_party/deep_gemm/_C.cpython-3{10,11,12,13,14}.so` — Deep Gemm (5 variants)
- `vllm_flash_attn/_vllm_fa2_C.abi3.so` — FlashAttention-2
- `vllm_flash_attn/_vllm_fa3_C.abi3.so` — FlashAttention-3

### Python Package
Installed via `.pth` file pointing to source directory (`~/3rd/llm_inference/vllm`).
Runtime dependencies installed from `requirements/common.txt` + `requirements/cuda.txt`.

## Key decisions

### triton_kernels — 不需要编译 C++ MLIR 代码
triton_kernels v3.5.1 是一个 Python 包，不是 C++ 项目。
它被 `CMakeLists.txt` 通过 `FetchContent` 下载后，仅安装 Python 文件到 `vllm/third_party/triton_kernels/`。
**之前为 triton_kernels 打的 4 个 MLIR 补丁是不需要的**（triton_kernels 的 C++ MLIR 代码只有在构建 triton 编译器时才需要，而 vLLM 不构建 triton 编译器）。

### 依赖架构 — 只有一套源码
`~/.deps/` 是唯一源码，`cmake-build-release/_deps/` 是 build output。

### pip install -e 替代方案
`pip install -e` 在 `prepare_metadata_for_build_editable` 阶段卡住（setup.py 导入 torch 很慢）。
替代方案：
1. 用 `.pth` 文件将 vllm 源码添加到 PYTHONPATH
2. 用 `pip install -r requirements/common.txt` + `requirements/cuda.txt` 安装运行时依赖

## 守护进程 (ZH / vllm-build.zsh)

完整用法：`source ~/deploy/vllm-next/vllm-build.zsh`

| 命令 | 功能 |
|------|------|
| `vllm-build-start` | 启动 daemon（从 state file 恢复） |
| `vllm-build-stop` | 停止 daemon |
| `vllm-build-status` | 显示当前状态 + 最近 8 行日志 |
| `vllm-build-logs` | 实时 tail 日志 |
| `vllm-build-reset` | 重置到 Step 2 |
| `vllm-build-rebuild` | 完整重建：stop → reset → start |
| `vllm-build-step N` | 前台跑 Step N |
| `vllm-build-from N` | 前台跑 Step N..8 |

## 关键路径

- Build script: `~/deploy/vllm-next/vllm-build.sh`
- ZSH wrapper: `~/deploy/vllm-next/vllm-build.zsh`
- Lessons learned: `~/deploy/vllm-next/skill.md`
- Domain model: `~/deploy/vllm-next/domain-model.md`
