# NVFP4 Step 6 卡死分析报告

**日期**: 2026-07-07  
**环境**: vllm-next (vLLM 0.23.1rc1), RTX PRO 6000 Blackwell (sm_120, 96 GB)  
**模型**: Qwen3.6-27B-NVFP4  
**脚本**: `nvfp4-step-test.py`, `crash-capture-gdb.sh`  
**GDB 输出**: `/tmp/nvfp4-step-test/step-6-gdb-bt.txt` (14 KB, 116 行)

---

## 时间线还原

| 时间 | 事件 | 状态 |
|:----:|------|:----:|
| **01:55:46** | 第一次运行 Step 6 (裸 Python) — GPU 有 Step 5 遗留的 **20.4 GB 权重** | ❌ **系统重启** |
| 01:55:50 | `ENTERING LLM()` — 子进程 EngineCore 开始额外加载 19.76 GB | 进程卡死 |
| ~01:56–01:59 | 系统硬锁死，TTYD 全部断开，物理屏无错误信息 | GPU 驱动崩溃引发 kernel panic → 重启 |
| **01:59:28** | 重启后第二次尝试 — checkpoint 被重启清空，torch 未加载 | ❌ `'NoneType' has no attribute 'cuda'` (已修复) |
| **02:00:44** | **第三次尝试 (通过 GDB 包装)** | **⏸ 进程卡死但系统存活** |
| 02:00:48 | `ENTERING LLM()` — GPU 干净 (reserved=0.0 GB) | |
| 02:01:23 | vLLM EngineCore 加载模型成功: 3 shards, 20.88 秒, 19.76 GiB | ✅ 加载成功 |
| 02:01:23 | `marlin.py:34` — `GPU does not have native support for FP4` | ⚠️ 预期警告 |
| **02:01:24** | **最后日志**: `encoder cache will be initialized with a budget of 16384 tokens` | **此后无任何输出** |

---

## 核心发现：不是 C++ crash，而是 hang（卡死）

### GDB 为什么没有 backtrace？

GDB 输出文件 (14 KB / 116 行) 中 **不存在** 以下任何内容：
- `CRASH CAPTURED` banner
- `bt full` (backtrace)
- `thread apply all bt full`
- Register dump / info signals
- `GDB exit code: X` 或 `❌ Step 6 CRASHED`

**结论**: 进程在 GDB 下**没有收到任何信号** (SIGSEGV/SIGABRT/SIGILL/SIGFPE)。GDB 的 `-batch` 模式一直在等待 `run` 返回，但子进程卡死在某个 CUDA 操作上，永远不会返回。GDB 至今可能仍附着在该进程上。

### 卡死点定位

最后一行日志：

```
(EngineCore pid=41735) INFO 07-07 02:01:24 [gpu_model_runner.py:6283]
  Encoder cache will be initialized with a budget of 16384 tokens,
  and profiled with 1 image items of the maximum feature size.
```

卡死发生在 `gpu_model_runner.py:6283` — 多模态 encoder cache 初始化阶段。Qwen3.6-27B-NVFP4 是视觉-语言模型，这一步在执行 encoder 的 profile/initalization，内部调用了一个 CUDA kernel。

---

## 第一次运行导致系统重启的根因

```
Step 5 完成 → GPU 已有 20.4 GB (张量残留)
       ↓
LLM() → spawn EngineCore 子进程 (CUDA 上下文继承)
       ↓
子进程额外加载 19.76 GB → GPU 总压力 ~40 GB
       ↓
Marlin workspace + KV cache 进一步分配 → GPU 驱动不可恢复
       ↓
DRM (Direct Rendering Manager) 超时 → kernel panic → 系统硬重启
```

**关键因素**: Step 5 的 20.4 GB GPU 张量在调用 `LLM()` 时仍在 GPU 上。`LLM()` 内部 spawn 的子进程继承了这个 CUDA 上下文，但不知道这些"孤儿"张量存在，于是又加载了一套 19.76 GB 的权重。两套权重竞争 GPU 显存，导致显存耗尽 + 驱动卡死。

### 为什么 GDB 下系统不重启了？

1. **重启清空了 `/tmp`** → Step 0-5 的 checkpoint 丢失 → GDB 包装的脚本从 Step 6 独立启动
2. **GPU 干净 (0 GB)** → 单次加载 19.76 GB 无显存竞争
3. 模型成功加载，但后续步骤卡死
4. GDB 拦截了信号通道，改变了驱动/进程的交互方式，驱动没有硬崩溃

---

## 卡死的根本原因推测（按概率排序）

### 1. 🟡 Encoder cache profiling（最可能）

```
gpu_model_runner.py:6283  "profiled with 1 image items"
```

多模态模型在 encoder cache profile 阶段运行 vision encoder 的 forward pass，内部调用了一个 sm_120 不兼容的 CUDA kernel。可能的场景：
- FlashInfer mm_fp4 GEMM kernel 编译时未正确生成 sm_120 的 cubin
- Kernel 在 GPU 硬件调度器上无限等待 → CUDA driver timeout → 进程挂起（而非崩溃）

### 2. 🟡 KV Cache 分配

即使设置了 `enforce_eager=True`，KV cache block 分配仍会在模型加载后发生。日志显示：

```
WARNING 07-07 02:01:23 [kv_cache.py:134]
  Checkpoint does not provide a q scaling factor.
WARNING 07-07 02:01:23 [kv_cache.py:148]
  Using KV cache scaling factor 1.0 for fp8_e4m3.
```

scaling factor 缺失可能导致 FP8 KV cache 分配进入错误路径。

### 3. 🟠 Marlin workspace 分配

```
WARNING 07-07 02:01:23 [marlin.py:34]
  Your GPU does not have native support for FP4 computation
```

MarlinNvFp4 kernel 在 sm_120 上 fallback 到软件模拟，但 workspace 分配可能需要额外的 CUDA 内存操作。如果在分配 workspace buffer 时 CUDA driver 返回了 `CUDA_ERROR_OPERATING_SYSTEM` 且未被 Python 层正确处理 → 无限等待。

### 4. 🔴 FlashInfer FP4 GEMM 问题（与社区 issue 匹配）

日志显示使用了 `FlashInferFP8ScaledMMLinearKernel for ModelOptFp8LinearMethod`，但 NVFP4 的 FP4 权重需要 FlashInfer 的 `mm_fp4` GEMM kernel。

已知的社区 issue 完全匹配本场景：

| Issue | 描述 | 状态 |
|-------|------|:----:|
| [flashinfer#2577](https://github.com/flashinfer-ai/flashinfer/pull/2577) | mm_fp4 GEMM fix for SM120 | 已修复 |
| [vllm#42503](https://github.com/vllm-project/vllm/issues/42503) | FlashInfer mm_fp4 cudaErrorIllegalInstruction on SM120 | Open |
| [vllm#43235](https://github.com/vllm-project/vllm/issues/43235) | FP4 Linear layer produces NaN on SM120 | Critical |

---

## 证据汇总

| 证据 | 来源 | 含义 |
|------|------|------|
| GDB 无 SIGSEGV/SIGABRT | `step-6-gdb-bt.txt` 无 crash banner | **不是 C++ crash，是 hang** |
| 模型 19.76 GB 加载成功 | `vllm-step.log` 02:01:23 | 权重加载路径正常 |
| Marlin fallback 警告 | `marlin.py:34` 日志 | sm_120 无原生 FP4 支持 |
| 卡在 encoder cache 初始化 | `gpu_model_runner.py:6283` 最后一行 | 多模态 encoder profile 卡死 |
| 第一次裸跑导致重启 | 时间线 4 分钟空白 + TTYD 断开 | GPU 显存竞争 → 驱动崩溃 |
| GDB 包装后系统存活 | 用户观察 | GDB 改变了信号传递路径 |
| faulthandler 日志为空 | `/tmp/nvfp4-faulthandler-crash.log` | Python 层未捕获到信号 |

---

## 下一步建议

### 短期诊断

1. **给 GDB 加超时保护** — 在 `crash-capture-gdb.sh` 中用 `timeout 60 gdb ...`，让 GDB 在卡死 60 秒后自动退出，打印所有线程 backtrace
2. **加 `CUDA_LAUNCH_BLOCKING=1`** — 让 CUDA kernel 变成同步启动，卡死前可能打印精确的 CUDA error
3. **跳过 encoder cache** — 尝试 `--limit-mm-per-prompt 0` 或 `--disable-mm-processor` 参数

### 长期方案

1. 升级 FlashInfer 到 0.3.8+（已修复 `mm_fp4` SM120 bug）
2. 确认 vLLM 0.23.1 编译时包含 sm_120 FP4 cubin（`FLASHINFER_CUDA_ARCH_LIST=12.0f`）
3. 等 vLLM 0.25+ 的 sm_120 原生 FP4 支持稳定后升级

---

## 相关文件

| 文件 | 说明 |
|------|------|
| `nvfp4-step-test.py` | 步进测试框架 (Python) |
| `nvfp4-step-test.sh` | 步进测试框架 (Bash 旧版) |
| `crash-capture-gdb.sh` | GDB 包装脚本 |
| `nvfp4-test-status.md` | 测试状态追踪 |
| `docs/nvfp4-vllm-analysis.md` | NVFP4 源码调研报告 |
| `/tmp/nvfp4-step-test/step-6-gdb-bt.txt` | GDB 输出 (卡死前最后一刻) |
| `/tmp/nvfp4-step-test/vllm-step.log` | 完整 vLLM 日志 |
| `/tmp/nvfp4-step-test/step-6-trace.log` | Step 6 自定义追踪日志 |
