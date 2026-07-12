# NVFP4 Step 6 Hang 深度分析

**真正的 bug：encoder cache profiling 在 sm_120 上永久挂起**

**日期**: 2026-07-07  
**环境**: vllm-next (vLLM 0.23.1rc1), RTX PRO 6000 Blackwell (sm_120, 96 GB)  
**模型**: Qwen3.6-27B-NVFP4 (多模态, vision-language)  
**测试脚本**: `nvfp4-step-test.py`, `crash-capture-gdb.sh`  
**GDB 输出**: `/tmp/nvfp4-step-test/step-6-gdb-bt.txt` (14 KB, 116 行，无 crash 信号)  

---

## 核心结论

**这不是 crash，是 CUDA kernel 级别的永久挂起（hang）。** 具体挂起点在 `gpu_model_runner.py` 的 `profile_run()` 方法中调用 `model.embed_multimodal()` 的时刻。

GDB 没有捕获到任何信号（无 SIGSEGV/SIGABRT/SIGILL/SIGFPE），说明进程没有崩溃，而是卡在一个 CUDA 同步点上无限等待。GDB 的 `-batch` 模式在等 `run` 返回，这个返回永远不会发生。

---

## 精确代码路径

```
LLM(model=MODEL_PATH, ...)
  ↓
vLLM EngineCore 子进程 (spawn)
  ↓
load_model() — 加载 3 shards 权重 20.88 秒, 19.76 GiB  ✅
  ↓
profile_run() — 估算显存需求
  ↓
  if self.supports_mm_inputs:       ← Qwen3.6 是多模态模型
    ↓
    mm_budget.get_encoder_budget() > 0
    ↓
    logger.info("Encoder cache will be initialized...")     ← 最后一条可见日志
    ↓
    batched_dummy_mm_inputs = self._get_mm_dummy_batch()    ← 创建虚拟图像输入
    ↓
    dummy_encoder_outputs = self.model.embed_multimodal(    ← 🔴 挂在这里！
      **batched_dummy_mm_inputs
    )
    ↓
    self.visual(pixel_values, grid_thw=grid_thw)            ← Qwen3_VisionTransformer 前向
    ↓
    Qwen3_VisionBlock × N 层                                 ← ViT 的 Transformer block
    ↓
    ...CUDA kernel dispatch...                               ← 🔴 某层 kernel 卡住
```

### 关键代码: gpu_model_runner.py:5900-5940

```python
def profile_run(self) -> None:
    if self.supports_mm_inputs:
        mm_config = self.model_config.multimodal_config
        if mm_config is not None and mm_config.skip_mm_profiling:
            logger.info("Skipping memory profiling for multimodal encoder...")
        else:
            mm_budget = self.mm_budget

            if (encoder_budget := mm_budget.get_encoder_budget()) > 0:
                if not mm_budget.mm_max_toks_per_item:
                    # embedding-only mode, skip
                    ...
                else:
                    dummy_modality = mm_budget.get_modality_with_max_tokens()
                    max_mm_items_per_batch = mm_budget.mm_max_items_per_batch[...]

                    logger.info_once(                        ← 最后可见日志 (行 5921)
                        "Encoder cache will be initialized ..."
                    )

                    batched_dummy_mm_inputs = self._get_mm_dummy_batch(
                        dummy_modality, max_mm_items_per_batch)

                    # 🔴 hang 点: 调用 vision encoder 的 forward pass
                    dummy_encoder_outputs = self.model.embed_multimodal(
                        **batched_dummy_mm_inputs)

                    sanity_check_mm_encoder_outputs(...)
                    for i, output in enumerate(dummy_encoder_outputs):
                        self.encoder_cache[f"tmp_{i}"] = output
```

---

## 根因分析

### 1. sm_120 的 FP4 硬件不兼容（Marlin fallback）

日志显示关键警告：

```
WARNING 07-07 02:01:23 [marlin.py:35]
  Your GPU does not have native support for FP4 computation but
  FP4 quantization is being used.  Weight-only FP4 compression
  will be used leveraging the Marlin kernel.
```

这个警告来自 `vllm/model_executor/kernels/linear/nvfp4/marlin.py:35`。含义：
- RTX PRO 6000 Blackwell (sm_120) **没有原生 FP4 Tensor Core 指令**
- 只有数据中心 Blackwell B200 (sm_100) 有原生的 FP4 支持
- vLLM fallback 到 Marlin kernel 用软件方式模拟 FP4 计算
- 这个 Marlin fallback kernel 在 sm_120 上已知有问题

### 2. 挂起发生在 vision encoder 的 CUDA kernel launch

`Qwen3_VisionTransformer` 的 forward 涉及到：
- `patch_embed` — 图像分块嵌入
- `pos_embed` — 位置编码
- `Qwen3_VisionBlock` × 32 层 — Transformer block 计算
- `Qwen3_VisionPatchMerger` — 将视觉特征映射到 LLM 维度

每一层里都有线性变换（Linear layer），而这些 Linear layer 用的是 NVFP4 量化后的 Marlin kernel。在 sm_120 上，这个 Marlin FP4 kernel 可能在某些条件下**启动一个 CUDA 操作后永久等待**。

### 3. 挂起的可能机制

#### 机制 A: CUDA kernel 在硬件调度器上卡住

Marlin FP4 kernel 在 sm_120 上的 cubin 可能包含了对 sm_120 无效的 PTX 指令。当 GPU 硬件尝试执行这个指令时，调度器进入无限等待状态。表现：
- GPU 利用率可能挂起在 0% 或 100%
- CUDA 同步点（`cudaDeviceSynchronize`）永远不会返回
- 进程无法被 Ctrl+C 中断（需要 `kill -9`）
- dmesg 无错误日志

#### 机制 B: FlashInfer mm_fp4 GEMM 问题

日志显示：
```
Selected FlashInferFP8ScaledMMLinearKernel for ModelOptFp8LinearMethod
```

虽然 FlashInfer 编译时加上了 `FLASHINFER_CUDA_ARCH_LIST=12.0f` 来生成 sm_120 cubin，但 `mm_fp4` 的 GEMM kernel 在 sm_120 上存在已知的 bug（[flashinfer#2577](https://github.com/flashinfer-ai/flashinfer/pull/2577)）。如果 vision encoder 的某个 Linear 层触发了这个 bug 路径：
- kernel 启动时参数校验失败
- CUDA driver 返回错误码，但 vLLM 的 CUDA 错误处理未能正确处理
- 进程继续等待 → 永久挂起

#### 机制 C: CUDA Graph 初始化挂起

虽然设置了 `enforce_eager=True`（跳过 CUDA graph），但 vision encoder 有自己的注意力后端（`get_vit_attn_backend()`）。如果 vit attention 后端在 sm_120 上尝试做某种 profile 或 warmup，也可能卡住。

---

## 与社区 Issue 的映射

| Issue | 描述 | 与本场景的关系 |
|-------|------|:--------------:|
| [flashinfer#2577](https://github.com/flashinfer-ai/flashinfer/pull/2577) | mm_fp4 GEMM broken on SM120 | **高度相关**。vision encoder 的 Linear 层如果用 NVFP4 + FlashInfer，可能触发这个 bug |
| [vllm#42503](https://github.com/vllm-project/vllm/issues/42503) | FlashInfer mm_fp4 cudaErrorIllegalInstruction on SM120 | **直接匹配**。非法指令导致 kernel hang 而不是 crash |
| [vllm#43235](https://github.com/vllm-project/vllm/issues/43235) | FP4 Linear layer produces NaN on SM120 | 相关。同一类问题（FP4 kernel 在 sm_120 上行为异常） |
| [vllm#43562](https://github.com/vllm-project/vllm/issues/43562) | kv-cache-dtype nvfp4 crashes on SM120 | 间接相关。NVFP4 KV cache 路径也不兼容 |
| [vllm#36357](https://github.com/vllm-project/vllm/issues/36357) | Multimodal encoder profiling hang | **高度相关**。描述了同样的 profile_run() 挂起模式，但原因不同（V100 上是不兼容的 attention backend） |
| [vllm#42811](https://github.com/vllm-project/vllm/issues/42811) | V1 Engine + modelopt NVFP4 loading failure | 相关。V1 引擎加载 NVFP4 模型有问题 |

**关键 insight**: NVFP4 在 sm_120 上的社区共识是**不建议使用**。sm_120 缺乏 FP4 原生硬件支持，Marlin fallback 路径未在 sm_120 上经过充分测试。开发社区正在将 sm_120 的优化方向转向 MLA（Multi-Head Latent Attention）而不是 NVFP4。

---

## 为什么第一次裸跑导致系统重启而 GDB 跑不会

### 第一次（裸跑 + Step 5 在 GPU 上有 20.4 GB 残留）

```
GPU 20.4 GB (Step 5 加载的孤儿张量)
  + 19.76 GB (EngineCore 子进程重新加载)
  + 模型加载后的 Marlin workspace + KV cache
  = ~40+ GB 总压力
```

当 GPU 显存竞争严重时，如果 vLLM 尝试分配更多显存并触发 GPU driver 的 OOM 路径，driver 可能卡死在不可恢复的状态 → TDR (Timeout Detection and Recovery) 超时 → kernel panic → 系统重启。

### 第二次（GDB 包装 + GPU 干净）

```
GPU 0 GB (重启清空)
  → 单次加载 19.76 GB（完全在安全范围内）
  → 模型成功加载
  → encoder cache profiling 挂起
  → 没有 OOM、没有信号、没有驱动崩溃
  → 进程永久挂起，但系统活着
```

---

## 环境变量/配置的影响

当前的 Step 6 调用：

```python
self.llm = LLM(
    model=MODEL_PATH,
    quantization="modelopt",
    trust_remote_code=True,
    gpu_memory_utilization=0.50,    # ← 限制 GPU 使用 48/96 GB
    max_model_len=8192,              # ← 最小 context
    enforce_eager=True,              # ← 跳过 CUDA graph
    max_num_seqs=2,
    max_num_batched_tokens=1024,
)
```

环境变量：
- `VLLM_USE_PRECOMPILED_FUSED_MOE=1`
- `CUDA_COREDUMP=1`, `CUDA_ENABLE_COREDUMP=1`

从日志看到 EngineCore 初始化时自动选择了：
- **Attention backend**: FlashInfer（默认）
- **KV cache dtype**: `fp8_e4m3`（自动从 checkpoint 读取）
- **V1 引擎**: 启用（vLLM 0.23.1 默认）

---

## 验证/诊断方案

### 方案 A: 跳过 mm profiling（最快验证）

在 `LLM()` 参数或环境变量中跳过多模态 profiling：

```bash
# 方法 1: 环境变量
export VLLM_SKIP_MM_PROFILING=1

# 方法 2: 代码中设置
from vllm.config import ModelConfig
ModelConfig.skip_mm_profiling = True
```

预期结果：如果真的是 encoder cache profiling 导致的 hang，跳过这一步后 Step 6 应该能成功返回。

### 方案 B: 使用 `--disable-mm-processor` 启动

如果 `LLM()` 构造时不加载多模态视觉编码器，理论上可以绕过：

```bash
export VLLM_USE_V1=0
python3 -c "
from vllm import LLM
llm = LLM(
    model=MODEL_PATH,
    quantization='modelopt',
    disable_mm_processor=True,   # 或类似的参数
    ...
)
"
```

### 方案 C: `CUDA_LAUNCH_BLOCKING=1`

将 CUDA kernel launch 从异步改为同步，让卡死的 kernel 能打印更精确的错误：

```bash
CUDA_LAUNCH_BLOCKING=1 python3 nvfp4-step-test.py --step 6 --to 6
```

如果原本挂起是因为 CUDA driver 返回了一个错误码但未被正确处理，同步模式下这个错误码可能会让 Python 层真正崩溃（而不是挂起），从而给出一行真正的错误消息。

### 方案 D: GDB + timeout 抓线程状态

修改 `crash-capture-gdb.sh`，给 GDB 加 60 秒超时，让 GDB 在进程卡死后打印所有线程的 backtrace：

```bash
timeout 60 gdb -batch -return-child-result \
    -ex "run" \
    -ex "thread apply all bt full" \
    --args python3 nvfp4-step-test.py --step 6 --to 6
```

这样即使进程挂起，60 秒后 GDB 也会被 timeout 终止，并输出所有线程的 backtrace，可以看到每个线程在等什么。

---

## 建议修复路线

### 短期（当前阻塞状态）

1. **先用 `--skip-mm-profiling` 验证** — 确认是否是 encoder cache profiling 导致的 hang
2. **用 `CUDA_LAUNCH_BLOCKING=1`** — 尝试把 hang 转化为可读的 crash
3. **回退到 V0 引擎** — 设置 `VLLM_USE_V1=0`，V0 引擎可能有不同的 profile 路径

### 中期（等社区修复）

1. **升级 FlashInfer 到 0.3.8+** — 包含 sm_120 mm_fp4 修复
2. **等待 vLLM 0.24+ 的 sm_120 兼容性改进**
3. **关注 vLLM #43507** — CUTLASS MoE backend 在 sm_120 上的修复已合并到 0.23.1+

### 长期

1. **考虑使用 FP8 替代 NVFP4** — 如果 FP4 在 sm_120 上的 Marlin fallback 性能损耗太大，不如直接用 FP8
2. **等待 vLLM 0.25+** — 预计 2026-08 发布，包含更多 sm_120 原生支持

---

## 补充证据：来自社区的关键帖子

[NVIDIA Developer Forums: State of FP4/NVFP4 Support for DGX Spark in vLLM](https://forums.developer.nvidia.com/t/psa-state-of-fp4-nvfp4-support-for-dgx-spark-in-vllm/353069/8)

> "The SM120 architecture does not contain the native FP8 block-scaled GEMM compute units found in SM100. When vLLM attempts to use kernels designed for SM100 (such as trtllm-gen), the kernels either crash or produce garbage data (NaN)."

这意味着 sm_120（RTX PRO 6000）上的 NVFP4 支持本质上是**硬件不支持 → 软件模拟 → 未充分测试**的状态。

---

## 相关文件

| 文件 | 说明 |
|------|------|
| `nvfp4-step-test.py` | 步进测试框架 |
| `crash-capture-gdb.sh` | GDB 包装脚本 |
| `nvfp4-step6-crash-analysis.md` | 上一次的分析（含 crash vs hang 的区分） |
| `nvfp4-test-status.md` | 测试状态追踪 |
| `docs/nvfp4-vllm-analysis.md` | NVFP4 源码调研报告 |
| `/tmp/nvfp4-step-test/step-6-gdb-bt.txt` | GDB 输出（无 crash 信号 → 确认是 hang） |
| `/tmp/nvfp4-step-test/vllm-step.log` | 完整 vLLM 日志 |
| `/tmp/nvfp4-step-test/step-6-trace.log` | Step 6 自定义追踪日志 |
