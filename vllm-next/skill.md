# vLLM-NEXT Build Lessons Learned

## 1. MLIR 版本震荡问题

**2026-07-06**

### 问题

triton_kernels v3.5.1 需要 **MLIR 20**（使用了 `discardableAttrs`，这是 MLIR 20 才有的特性），但系统中同时安装了 MLIR 18、19、20 三个版本。构建脚本自动检测 MLIR 时用 `find | head -1`，取到的是 MLIR 18，导致 CMake 配置通过但编译到一半报错：

```
discardableAttrs is an MLIR 20 feature
```

### 第一次修复 — 不充分

脚本中 `find` + `head -1` 不区分版本：

```bash
# 错误写法
mlir_cfg=$(find /usr /usr/local -name MLIRConfig.cmake -type f 2>/dev/null | head -1)
```

`find` 返回顺序取决于文件系统，`head -1` 盲取第一条，经常拿到 MLIR 18。

### 修复方案

```bash
# 正确写法 — 按版本号倒序排列，取最高版本
mlir_cfg=$(find /usr /usr/local -name MLIRConfig.cmake -type f 2>/dev/null | sort -V -r | head -1)
```

已合并到 `vllm-build.sh` 第 52 行。

---

## 2. 删除等于自我伤害

**核心教训：`rm -rf cmake-build-release/` 等于自杀。别干。**

### 问题

要清除 CMake 记住的 MLIR 18 路径，直接:

```bash
rm -rf ~/3rd/llm_inference/vllm/cmake-build-release/
```

这导致：
- **FetchContent 依赖全没了** — CUTLASS、deep-gemm、triton_kernels 等全部都是 `git clone`，得重新拉
- **流量浪费** — 几百 MB 的下载白跑了
- **时间浪费** — 总共只有 2 个构建 slot，拉依赖占了大量时间
- **实际上只需要清一个文件** — `CMakeCache.txt`

### 正确做法

**方案 A — 只清缓存文件**

```bash
rm ~/3rd/llm_inference/vllm/cmake-build-release/CMakeCache.txt
```

这只会删除路径缓存，`_deps/` 下的所有依赖原封不动保留。重新 cmake 时 FetchContent 检测到已有仓库不会重新下载。

**方案 B — 传变量覆盖，连缓存都不用清**

```bash
MLIR_DIR=/usr/lib/llvm-20/lib/cmake/mlir cmake --preset release
```

方案 B 更优雅——直接告诉 CMake 用哪个 MLIR，绕开检测逻辑。

### 结论

| 操作 | 影响范围 | 流量 | 时间 | 推荐 |
|------|---------|------|------|------|
| `rm CMakeCache.txt` | 只清路径缓存 | 无 | 秒级 | 推荐 |
| `MLIR_DIR=xxx cmake` | 完全绕过检测 | 无 | 秒级 | **最优** |
| `rm -rf cmake-build-release/` | **全删** | 几百 MB | 几十分钟 | **禁止** |

**原则：能传变量就传变量，能删文件就不删目录，能保留依赖就保留依赖。**
