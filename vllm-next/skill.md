# vLLM-NEXT Build Lessons Learned

## 1. triton_kernels v3.5.1 的 MLIR 20 双重不兼容

**2026-07-06**

triton_kernels v3.5.1 存在**双重不兼容**，导致它既不能在 MLIR 18/19 下编译，也不能在 MLIR 20.1.2 下编译：

### 第一层：TableGen 需要 MLIR 20

`TritonDialect.td` 使用了 `discardableAttrs`，这是 LLVM 20 才有的特性。
MLIR 18/19 的 TableGen 无法解析，所以必须用 MLIR 20。

### 第二层：C++ API 不匹配 MLIR 20.1.2

triton_kernels v3.5.1 的 llvm-hash 指向 LLVM 20 分支的早期提交（`7d5de3...`，2025-08-20），
但系统上的 MLIR 20.1.2（Ubuntu 24.04）已经是发布版，C++ API 有变化：

| API | triton v3.5.1 (LLVM 20 早期) | MLIR 20.1.2 (Ubuntu 发布版) |
|-----|-----|-----|
| `addArgAndResultAttrs` | `call_interface_impl::` | `function_interface_impl::` |
| `EquivalenceClasses::iterator` | `(*it)->isLeader()` | `it->isLeader()` |
| `member_begin` | `member_begin(**it)` | `member_begin(it)` |
| `ConstantIntOp::build` | `build(type, value)` | `build(value, type)` |

### 已应用的补丁

| 文件 | 修改 |
|------|------|
| `Ops.cpp:1054` | `call_interface_impl` → `function_interface_impl` |
| `LoopAwareCSE.cpp:128,131` | 迭代器 API 更新 |
| `RewriteTensorPointer.cpp:137-138` | ConstantIntOp 参数顺序交换 |
| `RewriteTensorDescriptorToPointer.cpp:171-172` | 同上 |

### 结论

**MLIR 版本不再有选择空间**：系统上只有 MLIR 20 有完整 CMake config。
triton_kernels v3.5.1 需要通过 patch 适配 MLIR 20.1.2。
如果遇到新的编译错误，按照同模式修复。

---

## 2. 删除等于自我伤害

**核心教训：`rm -rf cmake-build-release/` 等于自杀。别干。**

### 正确做法

**方案 A — 只清缓存文件（推荐）**

```bash
rm ~/3rd/llm_inference/vllm/cmake-build-release/CMakeCache.txt
```

**方案 B — 传变量覆盖（最优）**

```bash
MLIR_DIR=/usr/lib/llvm-20/lib/cmake/mlir cmake --preset release
```

| 操作 | 影响范围 | 流量 | 时间 | 推荐 |
|------|---------|------|------|------|
| `rm CMakeCache.txt` | 只清路径缓存 | 无 | 秒级 | 推荐 |
| `MLIR_DIR=xxx cmake` | 完全绕过检测 | 无 | 秒级 | **最优** |
| `rm -rf cmake-build-release/` | **全删** | 几百 MB | 几十分钟 | **禁止** |

**原则：能传变量就传变量，能删文件就不删目录，能保留依赖就保留依赖。**

---

## 3. 依赖源码架构

用户提到的"两套源码"实际上只有一套：

| 位置 | 说明 |
|------|------|
| `~/.deps/` (vLLM 根目录下) | 唯一源码。通过环境变量传递给 CMake |
| `cmake-build-release/_deps/` | CMake FetchContent 的 build output |

当设置了环境变量（如 `TRITON_KERNELS_SRC_DIR`），CMake 会使用 `.deps/` 下的本地源码，不会重复下载。
