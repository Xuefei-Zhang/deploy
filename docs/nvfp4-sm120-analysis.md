# NVFP4 在 Blackwell sm_120 上的完整分析

> 分析日期：2026-07-04
> GPU：NVIDIA RTX PRO 6000 Blackwell Workstation Edition (Compute Capability 12.0)
> vLLM 源码分支：`0703` (merged origin/main Jul 3, 2026)

---

## 1. 背景：Blackwell 的两个子架构

NVIDIA Blackwell GPU 有两个不同的 compute capability 系列：

| 子架构 | CC | 代表 GPU | NVFP4 支持 |
|--------|:--:|---------|:----------:|
| **数据中心 Blackwell** | sm_100 / sm_103 | B100, B200, GB200, DGX B200 | ✅ **成熟优先** |
| **消费级/工作站 Blackwell** | **sm_120 / sm_121** | RTX 5090, **RTX PRO 6000**, RTX 5080 | ⚠️ **有已知问题，但有 workaround** |

你的 GPU 是 **RTX PRO 6000 Blackwell (sm_120)**。

---

## 2. 本地 vLLM 源码的 NVFP4 支持状况

### 正面：代码层面有 sm_120 支持

检查了你本地的 `~/3rd/llm_inference/vllm/`（0703 分支，Jul 3 merge origin/main）：

| 文件 | 发现 |
|------|------|
| `vllm/model_executor/kernels/linear/nvfp4/flashinfer.py` | ✅ `FlashInferCuteDslNvFp4LinearKernel.is_supported()` 检查 `sm_10x` — **sm_120 属于 10x 家族，通过检查** |
| `vllm/vllm_flash_attn/cute/flash_fwd_sm120.py` | ✅ **有 sm_120 专用的 forward attention kernel** |
| `vllm/vllm_flash_attn/cute/flash_bwd_sm120.py` | ✅ **有 sm_120 专用的 backward attention kernel** |
| `vllm/config/model.py` | ✅ 能正确识别 NVFP4 modelopt_fp4 量化格式 |
| `vllm/compilation/passes/fusion/act_quant_fusion.py` | ✅ 支持 NVFP4 silu_and_mul fused kernel |

### 负面：FlashInfer 运行时库可能不完整

vLLM 的 NVFP4 kernel 是对 FlashInfer 后端的封装：
```python
torch.ops.vllm.flashinfer_mm_fp4  # 调用 FlashInfer 的 GEMM 实现
```

真正的核函数在 **FlashInfer 库**（编译时链接的外部依赖）。sm_120 的 FlashInfer CUDA kernel 需要额外编译参数才能正常工作（见下文）。

---

## 3. HuggingFace 社区真实用户报告

### nvidia/Qwen3.6-27B-NVFP4 讨论区

| 讨论 | 问题 | 状态 |
|------|------|------|
| **#16** | DGX Spark 用户：`"Your GPU does not have native support for FP4"` 警告 | ❌ 仍在排查 |
| **#12** | HGX B200 上 FP4 支持问题 | ❌ |
| **#11** | DGX Spark 上 vLLM lockup | ❌ |
| **#7** | **`CUDA error: an illegal memory access was encountered using vllm(sm120)`** | ❌ |
| **#4** | **SM120 上输出重复的 '!' 或 'd' token**（数据损坏） | ❌ |

👉 https://huggingface.co/nvidia/Qwen3.6-27B-NVFP4/discussions

### nvidia/Qwen3.6-35B-A3B-NVFP4 — Discussion #9（最有价值）

一位 RTX 5090 用户详细报告了 **3 种故障模式及对应 workaround**：

#### 故障 1：`cudaErrorIllegalInstruction`（非法指令）

- **触发条件**：长上下文请求（~13k tokens）
- **根因**：FlashInfer 对 sm_120a 架构交互错误
- **✅ Workaround**：
  ```bash
  export FLASHINFER_CUDA_ARCH_LIST=12.0f
  ```
  设置此环境变量后问题消失。

#### 故障 2：`EngineDeadError` 在 CUDA graph replay 时

- **触发条件**：加载/结构化执行 (xgrammar) 
- **✅ Workaround**：
  ```bash
  --max-cudagraph-capture-size 64   # 默认 1-192，缩小捕获范围
  ```

#### 故障 3：引擎静默挂起 / Deadlock（最严重）

- **触发条件**：并发负载下
- **表现**：GPU 利用率 100%，但功耗低，无错误日志，health check 返回 200
- **✅ Workaround**：
  ```bash
  --enforce-eager                    # 完全禁用 CUDA graph，但 40x 性能损失
  --cudagraph-mode PIECEWISE         # 折中方案（正在测试中）
  ```

👉 https://huggingface.co/nvidia/Qwen3.6-35B-A3B-NVFP4/discussions/9

---

## 4. 完整问题清单与 Workaround 汇总

| 问题 | 严重程度 | 症状 | Workaround | 影响 |
|------|---------|------|-----------|------|
| FlashInfer + sm_120a 非法指令 | 🔴 高 | `cudaErrorIllegalInstruction` | `FLASHINFER_CUDA_ARCH_LIST=12.0f` | 无副作用 |
| CUDA graph replay crash | 🟡 中 | `EngineDeadError` | `--max-cudagraph-capture-size 64` | 略微降低 graph 命中率 |
| 引擎静默挂起 | 🔴 高 | GPU 满载但低功耗，无日志 | `--cudagraph-mode PIECEWISE` 或 `--enforce-eager` | PIECEWISE 小幅降性能；enforce-eager 大幅降 |
| sm_120 检测未通过 | 🟡 中 | "no native support for FP4" 警告 | 可能需要编译时指定 `CUDA_ARCH=12.0` | 编译时修复 |
| 输出重复 token | 🔴 高 | 全 '!' 或 'd' 输出 | 可能是 FlashInfer GEMM 数据损坏，等上游修复 | 无 workaround |

**没有硬件损坏风险** — 所有问题都是软件层级的。

---

## 5. 结论：能不能用？

### 短期（今天/本周）

**可以试，但有条件。** 使用以下组合参数：

```bash
cd ~/deploy/vllm-next && source .venv/bin/activate

export FLASHINFER_CUDA_ARCH_LIST=12.0f

vllm serve /home/xuefeiz2/models/Qwen3.6-27B-NVFP4 \
  --port 9070 \
  --quantization modelopt \
  --max-model-len 262144 \
  --kv-cache-dtype fp8 \
  --max-cudagraph-capture-size 64 \
  --cudagraph-mode PIECEWISE \
  --reasoning-parser qwen3 \
  --trust-remote-code
```

如果遇到 hang，先用 `--enforce-eager` 确认模型本身能跑，再逐步恢复 CUDA graph。

### 中期（等待上游修复）

跟踪以下 issue：

| 仓库 | Issue | 内容 |
|------|-------|------|
| [vLLM Issues](https://github.com/vllm-project/vllm/issues) | #31085 | Add SM120 support（feature tracking） |
| [FlashInfer Issues](https://github.com/flashinfer-ai/flashinfer/issues) | #2577 | mm_fp4 GEMM broken on SM120 |
| [HF Qwen3.6-27B-NVFP4](https://huggingface.co/nvidia/Qwen3.6-27B-NVFP4/discussions) | #7, #4 | sm_120 crash + corrupted output |
| [HF Qwen3.6-35B-A3B-NVFP4](https://huggingface.co/nvidia/Qwen3.6-35B-A3B-NVFP4/discussions) | #9 | 三个故障模式 + workaround |

### 长期

随着 CUDA 和 FlashInfer 对 sm_120 的持续支持，这些问题预计会在 2026 Q3 内逐步解决。

---

## 6. 附注：你的 vLLM 源码 (0703) vs 最新版

| 比较项 | 当前 0703 分支 (Jul 3) | 理论最新 main |
|--------|----------------------|-------------|
| NVFP4 代码存在 | ✅ | ✅ (更多 fix) |
| sm_120 attention kernel | ✅ (flash_fwd_sm120.py) | ✅ |
| sm_120 mm_fp4 修复 | ❌ 需要 FlashInfer 编译参数 | ❌ 也需要 |
| 14B-1M/DeepSeek 修复 | ✅ | ✅ |
| 可编译性 | ✅ .deps/ 已存在 | 未知 |

**当前代码已足够。** sm_120 的问题本质在 FlashInfer 运行时库，不在 vLLM 源码。编译开始吧。
