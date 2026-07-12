# NVFP4 vLLM 深度分析与部署方案

**生成时间**: 2026-07-07
**GPU**: NVIDIA RTX PRO 6000 Blackwell (96 GB, sm_120)
**vLLM**: 0.23.1rc1.dev774 (自编译, vllm-next/.venv)
**目标模型**: Qwen3.6-27B-NVFP4 (21 GB, W4A16_NVFP4 MLP + FP8 Attn+KV)

---

## 1. 概述

本文档基于以下三方面的调研编写：
1. vLLM 0.23.1rc1 源码分析（ModelOpt / MarlinNvFp4 实现）
2. GitHub / HuggingFace / NVIDIA 社区问题追踪
3. FP8 基线测试实证数据（vllm-next + Qwen3.6-27B-FP8 成功运行）

## 2. NVFP4 模型加载流程（源码级分析）

```
safetensors 文件读取
    ↓
权重读取到 CPU (ModelWeightParameter)
    ↓
权重转移到 GPU
    ↓
process_weights_after_loading  ← 关键阶段
    ├── prepare_fp4_layer_for_marlin(layer)
    │   ├── 维度对齐 (pad to Marlin tile size)
    │   ├── 权重重排 (gptq_marlin_repack)
    │   ├── scales 转换 (S0E5M3 格式)
    │   ├── workspace 分配 (GPU)
    │   └── bias 重排 (如有)
    └── ... (逐层)
    ↓
KV Cache 初始化
    ↓
CUDA Graph 捕获
    ↓
API 就绪
```

### 2.1 `process_weights_after_loading` 阶段的内存风险

这是 NVFP4 加载特有的阶段，FP8 模型不需要。在这一阶段，每个 NVFP4 权重层都会被逐个处理：

- **临时缓冲区建立**：每个 MLP 层 (gate/up/down projection) 的 4-bit 权重需要重排为 Marlin 布局
- **Scales 转换**：从原始格式转换为 S0E5M3 特殊浮点格式
- **Workspace 分配**：每个层分配一个 GPU workspace buffer
- **Marlin 重排**：调用 `gptq_marlin_repack` 进行 CUDA kernel 调用

### 2.2 与 FP8 的关键差异

| 方面 | FP8 | NVFP4 |
|------|:---:|:---:|
| process_weights_after_loading | 轻量 (scale 校准) | **重量级** (Marlin 重排 + workspace 分配) |
| 权重格式 | 直接可用的 FP8 | 需要重排为 Marlin 特殊布局 |
| 临时缓冲区 | 无/极小 | 每层都有 intermediate tensors |
| Workspace | 无 | 每个 linear 层一个 |

## 3. 社区已知问题

### 3.1 vLLM GitHub Issues

| Issue | 标题 | 影响 |
|-------|------|------|
| [#33461](https://github.com/vllm-project/vllm/issues/33461) | Marlin kernel 架构不兼容 | sm_120 上 kernel 可能输出错误 |
| [#38022](https://github.com/vllm-project/vllm/issues/38022) | 维度不对齐导致 RuntimeError | hidden_size 必须是 128 倍数 |
| [#45102](https://github.com/vllm-project/vllm/issues/45102) | lm_head 量化 tensor 导致加载失败 | 导出时多余的 quantized lm_head |

### 3.2 NVFP4 on Blackwell (sm_120) 已知问题

- **FlashInfer FP4 GEMM**: 在 sm_120 上存在 `cudaErrorIllegalInstruction`（Issue #42503）
- **V1 引擎 + NVFP4**: V1 引擎加载 NVFP4 模型失败（Issue #42811）
- **CUDA Graph replay**: sm_120 上 CUDA graph 捕获 FP4 kernel 可导致复现 crash

### 3.3 社区推荐做法

1. **不要手动指定 `--quantization`**：如果 checkpoint 已经是 NVFP4，vLLM 会自动检测
2. **`--load-format dummy`**：隔离问题是加载阶段还是 kernel 阶段
3. **预热**：冷启动可能 10-15 分钟（JIT 编译 + CUDA graph 捕获）
4. **使用 nightly 版本**：Blackwell sm_120 支持在 nightly 中更新最快

## 4. FP8 基线数据 (对比参考)

| 指标 | FP8 (成功) | NVFP4 (Crash) |
|------|:---:|:---:|
| vLLM 版本 | 0.23.1rc1 | 0.23.1rc1 |
| GPU util | 0.65 | 0.65 |
| VmPeak | **775 GB** | **238 GB** |
| VmRSS | **2.9 GB** | ~1.4 GB |
| 内存映射数 | 3,483 | ? |
| GPU 显存 | 63.7 GB | ? (加载阶段被杀) |

**核心洞察**：FP8 的 VmPeak (775 GB) 远大于 NVFP4 crash 时的 238 GB，说明 OOM 不是虚拟内存大小的问题。Crash 一定发生在 NVFP4 特有的加载路径中——`process_weights_after_loading`。

## 5. 二分测试方法论

### 5.1 拆分方案

将加载阶段拆分为多个可观测的步骤：

```
Step 0: 导入 vLLM, 创建 Engine 配置对象 (不加载权重)
   ↓  checkpoint
Step 1: 读取 safetensors 元数据 (不读取权重数据)
   ↓  checkpoint
Step 2: 读取第一个 shard 的权重到 CPU (model-00001-of-00003)
   ↓  checkpoint
Step 3: 读取第二个 shard 的权重到 CPU (model-00002-of-00003)
   ↓  checkpoint
Step 4: 读取第三个 shard 的权重到 CPU (model-00003-of-00003)
   ↓  checkpoint
Step 5: 传输所有权重到 GPU
   ↓  checkpoint
Step 6: 执行 process_weights_after_loading → Marlin 重排
   ↓  checkpoint
Step 7: 分配 KV Cache
   ↓  checkpoint
Step 8: API 服务就绪
```

### 5.2 每步监控内容

在每一步 checkpoint 保存：
1. `/proc/meminfo` → 系统内存、page cache
2. `/proc/$PID/status` → VmSize, VmRSS, VmPTE
3. `nvidia-smi` → GPU 显存
4. `dmesg -T` → 内核日志（检查 OOM 警告）
5. 时间戳和步骤标记
6. vLLM 日志尾部

### 5.3 实现方式

通过 Python 脚本直接调用 vLLM 的底层 API（而非 `vllm serve`），在每个步骤之间插入监控采集。具体来说：

```python
# 伪代码
from vllm import LLM
from vllm.config import ModelConfig, LoadConfig, CacheConfig

# Step 0: 创建空引擎
llm = LLM(model=model_path, load_format='dummy', ...)

# Step 1: 只读取权重文件元数据
# ...

# Step 2: 加载第一个 shard
# ...
capture_checkpoint('step2')

# Step 3: 加载第二个 shard
# ...
capture_checkpoint('step3')
```

## 6. 推荐的修复/缓解方案

### 方案 A: 添加内存预释放（已在 start.sh 实现）
- `drop_caches=1` 清空 page cache
- `vm.min_free_kbytes=1.5 GB` 增加内核缓冲
- `vm.vfs_cache_pressure=200` 加速缓存回收

### 方案 B: 分步加载
- 使用 `--load-format dummy` 确认引擎初始化正常
- 逐步增加加载量

### 方案 C: 减少 process_weights_after_loading 的内存峰值
- 降低 `gpu-memory-utilization` 到 0.50 给 workspace 留空间
- 使用 `--enforce-eager` 跳过 CUDA graph 捕获

### 方案 D: 增加 CUDA 内存管理
- `GPU_MAX_HEAP_SIZE` 环境变量限制 CUDA 堆大小
- PyTorch allocator 参数调整

## 7. 参考文献

- [vLLM MarlinNvFp4LinearKernel API](https://docs.vllm.ai/en/v0.24.0/api/vllm/model_executor/kernels/linear/nvfp4/marlin/)
- [vLLM LLM Compressor NVFP4 文档](https://docs.vllm.ai/projects/llm-compressor/en/0.8.1/examples/quantization_w4a4_fp4/)
- [vLLM DGX Spark 部署最佳实践](https://vllm.ai/blog/2026-06-01-vllm-dgx-spark)
- [NVIDIA Developer Forums: NVFP4 支持讨论](https://forums.developer.nvidia.com/t/psa-state-of-fp4-nvfp4-support-for-dgx-spark-in-vllm/353069)
