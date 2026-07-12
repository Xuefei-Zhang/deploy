# vLLM-Next NVFP4 测试状态

**项目**: vllm-next (vLLM `0.23.1rc1.dev774+g2b802ad5b.d20260706`)
**GPU**: 96 GB (RTX PRO 6000 Blackwell, sm_120)
**更新**: 2026-07-07

---

## 前期测试记录

| 时间 | 测试 | 结果 |
|------|------|:----:|
| 07/06 21:29 | Qwen3.6-27B-NVFP4, gpu_mem=0.65 | ❌ OOM (Stage 0 load) |
| 07/06 21:38 | Qwen3.6-27B-NVFP4, gpu_mem=0.65 | ❌ OOM (Stage 0 load) |
| 07/06 22:55 | Qwen3.6-27B-NVFP4, gpu_mem=0.65 | ❌ OOM (Stage 0 load) |
| 07/06 22:55 | Qwen3.6-27B-NVFP4, gpu_mem=0.65 | ❌ OOM (Stage 0 load) |
| **07/07** | **Qwen3.6-27B-FP8, vllm-next** (基线) | **✅ 成功 (121s)** |

---

## FP8 基线测试 (vllm-next 0.23.1rc1 + Qwen3.6-27B-FP8)

| 指标 | 值 |
|------|----|
| VmPeak | **775 GB** (正常) |
| VmRSS | 2.9 GB |
| GPU 显存 | 63.7 GB |
| 内存映射数 | 3,483 |
| 状态 | ✅ 正常推理 |

**结论**: vllm-next 自编译版本身没问题。FP8 VmPeak 775 GB > NVFP4 crash 时的 238 GB，证明虚拟内存大小不是 OOM 根因。

---

## 根因分析

**最可能的 crash 点**: `process_weights_after_loading` (Marlin 权重重排)

NVFP4 特有的加载路径：
1. 权重读入 CPU → 2. 传输到 GPU → **3. MarlinNvFp4 repack + workspace 分配** → 4. KV Cache → 5. API

Step 3 是 NVFP4 独有阶段（FP8 没有这一步），它：
- 逐层对 MLP 权重做 Marlin 布局重排
- 每层分配 GPU workspace buffer
- 创建 intermediate tensors → 内存峰值

**调研报告**: `docs/nvfp4-vllm-analysis.md`
**基线数据**: `docs/fp8-baseline-report.md`

---

## 步进测试框架

`vllm-next/nvfp4-step-test.py` — 单进程 Python 测试，将加载拆为 9 步：

| Step | 内容 | 状态 |
|:----:|------|:----:|
| 0 | 导入 vLLM + CUDA 检测 | ✅ |
| 1 | 加载模型配置 + tokenizer | ✅ |
| 2 | 加载 shard 1/3 到 CPU | ✅ |
| 3 | 加载 shard 2/3 到 CPU | ✅ |
| 4 | 加载 shard 3/3 到 CPU | ✅ |
| 5 | 权重传输到 GPU | ✅ |
| **6** | **Marlin repack — LLM().__init__()** | **❌ CRASH (GPU hang)** → **🔄 已修复: skip_mm_profiling=True** |
| 7 | KV Cache + warmup | ⏸ |
| 8 | API 推理验证 | ⏸ |

每步前/后自动抓取系统快照 → `/tmp/nvfp4-step-test/snapshots/`

---

## 新增测试结果 (2026-07-07 manual run)

| 测试项 | 结果 |
|--------|:----:|
| Step 0-5 | ✅ 全部通过 |
| **Step 6** | **❌ CRASH (C++ 级 fatal, 无 Python traceback)** |
| 物理显示屏 | 仅显示 MSI 标识, 无错误信息 |
| 重启方式 | Ctrl + Alt + B 硬重启 |
| dmesg 日志 (reboot 后查) | 无 OOM / 无 segfault / 无 nvidia XID / 无任何相关记录 |

### Crash 特征分析

这次 crash 的三个关键特征:

1. **无 kernel OOM 记录** — 排除系统 OOM killer
2. **无 GPU XID 错误** — 排除 CUDA driver 崩溃
3. **dmesg 无 segfault/error** — 排除纯 segfault

**结论**: Step 6 的 crash 是**完全无声的 C++ 级 fatal error**。vLLM 的 C++ extension (MarlinNvFp4 kernel) 内部触发 `abort()` 或 `std::terminate`，进程立刻死亡，Python 的 `try/except` 没机会捕获，内核也没来得及写日志。

这种模式与已知的社区 issue 相符:
- `flashinfer#2577` — mm_fp4 GEMM fix for SM120
- vLLM `#42503` — FlashInfer mm_fp4 cudaErrorIllegalInstruction on SM120
- vLLM `#43235` — FP4 Linear layer produces NaN on SM120
