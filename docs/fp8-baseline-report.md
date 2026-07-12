# FP8 Baseline Report — vllm-next 前向兼容测试

**时间**: 2026-07-07
**系统**: NVIDIA RTX PRO 6000 Blackwell (96 GB)
**vLLM**: 0.23.1rc1.dev774+g2b802ad5b.d20260706 (自编译, vllm-next/.venv)
**模型**: Qwen3.6-27B-FP8
**GPU util**: 0.65

---

## 1. vLLM 进程内存 (EngineCore PID: 21154)

| 指标 | 值 | 说明 |
|------|----|------|
| VmPeak | **775 GB** | 虚拟内存峰值 — 远大于 NVFP4 crash 的 238 GB |
| VmSize | **775 GB** | 当前虚拟内存 |
| VmRSS | **2.9 GB** | 实际物理内存占用 |
| RssAnon | 2.3 GB | 匿名页 (堆) |
| RssFile | 583 MB | 文件映射页 |
| RssShmem | 1.4 MB | 共享内存 |
| Memory mappings | **3,483 个** | VMA 数量 |
| GPU 内存占用 | **65,212 MiB (63.7 GB)** | 由 `VLLM::EngineCore` 进程占用 |

**关键发现**: FP8 正常工作时的 VmPeak = 775 GB，是 NVFP4 crash 时 238 GB 的 3 倍多。所以虚拟内存大小本身不是 OOM 的根因。

## 2. 系统内存

| 指标 | 值 |
|------|----|
| 物理内存总量 | 31.7 GB |
| 可用内存 | **22.1 GB** |
| Swap 总量 | 8.4 GB |
| Swap 可用 | 4.5 GB |
| Page cache | 系统正常状态 (部分被模型文件占用) |

## 3. GPU 状态

| 指标 | 值 |
|------|----|
| 利用率 | 100% (推理中) |
| 温度 | 57°C |
| 功耗 | 450 W |
| 显存使用 | 65,226 MiB / 97,887 MiB |
| CUDA Reserved | - |
| CUDA Allocated | - |

## 4. 启动过程

- **启动耗时**: 121 秒 (从脚本执行到 API 就绪)
- **启动命令**: `test-deploy.sh qwen3-fp8`
- **日志**: `/tmp/vllm-next-test.log`
- **推理测试**: ✅ 正常响应 (prompt=16, completion=10 tokens)

## 5. 与 NVFP4 Crash 对比

| 对比项 | FP8 (正常工作) | NVFP4 (OOM crash) |
|--------|:---:|:---:|
| vLLM 版本 | 0.23.1rc1 (自编译) | 0.23.1rc1 (自编译) |
| GPU util | 0.65 | 0.65 |
| VmPeak / VmSize | **775 GB** | **238 GB** |
| VmRSS (物理) | **2.9 GB** | **1.4 GB** |
| 内存映射数 | **3,483** | ? |
| GPU 显存占用 | **63.7 GB** | ? (load 阶段) |
| 结果 | ✅ 正常 | ❌ OOM killed |

**结论**: 
- FP8 的虚拟内存 (775 GB) 大于 NVFP4 crash 时的值 (238 GB)，说明 238 GB 不是 OOM 原因
- FP8 的物理内存 (2.9 GB RSS) 也大于 NVFP4 (1.4 GB RSS)
- OOM 的真正原因更可能是 NVFP4 加载过程中的**突发物理内存分配**或**page cache 积累 + CUDA pin 内存竞争**

## 6. 附注

- `VLLM::EngineCore` 被 `timeout 300` 包裹运行，timeout PID = 20967, EngineCore PID = 21154
- `--disable-custom-all-reduce` 和 `--async-scheduling` 在测试中已加入
- Triton kernel JIT compilation 在推理过程中发生，可能带来 latency spikes（与 OOM 无关）
