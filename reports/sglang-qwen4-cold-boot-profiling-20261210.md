# 2026-12-10 重启后模型部署 Profiling 报告

> 日期：2026-12-10 ｜ 开机：08:52:49 ｜ 模型：Qwen4-35B-A3B-NVFP4 + DFlash2（SGLang, 端口 9070, served-name Qwen3.6-27B-FP8）
>
> 数据源：`~/deploy/logs/sglang-qwen4-nvfp4/serve.log`、`journalctl`（system + user）、`/tmp/deploy-watchdog.log`、`/tmp/deploy-loop-harness.log`、`~/deploy/logs/agent-e2e/boot-20261210-085305.log`、`~/deploy/reports/boot-load/load-profile.jsonl`（历史基线）

---

## 1. 结论（TL;DR）

本次重启后部署全程 **约 8 分钟**（08:52:49 开机 → 09:00:43 全部就绪），慢在三件事叠加，**不是模型或 GPU 本身的问题**：

| # | 问题 | 耗时影响 |
|---|------|---------|
| 1 | 巡检脚本把正在正常启动的服务**杀掉重来** | ~81s 纯浪费 |
| 2 | 重启后 page cache 清零 + 换页挤压，44GB 权重**冷读** | 205s（热态只要 91s） |
| 3 | 端口就绪后还有 warmup / 状态流转 / agent 窗口对齐等**隐性收尾** | ~100s |

---

## 2. 端到端时间线

```
08:52:49  开机
08:53:05  sglang systemd 自启（第 1 次）+ watchdog 启动
08:53:37  serve.log 首条（自检 + import 花了 32s）
08:53:46  第 1 次开始 Load weight
08:54:15  deploy-loop-harness.timer 触发 → model-ready-check.sh
08:54:20  harness 执行 "stop" —— 第 1 次加载被杀（才 44s，完全健康）
08:54:25  sglang 重启（第 2 次，最终存活）
08:54:54  第 2 次 Load weight begin
08:58:19  主模型 Load weight end（205.05s，冷读）
08:58:28  DFlash2 draft 权重完成（7.43s）
08:58:39  KV / Mamba cache 分配完成
08:59:03  FlashInfer GDN prewarm 完成（22.5s）
08:59:12  CUDA graph capture 完成（target 7.26s + draft 1.54s）
08:59:02  端口 9070 首次可服务 ✓（/v1/models 200）
09:00:07  sglang "fired up"（中间夹 46s warmup 请求 + freeze_gc 报错）
09:00:12  watchdog 记录 current model
09:00:43  desired-state → running，ctx_sync 对齐 6 个 agent 窗口 ✓
09:00:58  agent-e2e sweep 结束（全绿）
```

### 阶段耗时分解

| 阶段 | 时间 | 耗时 | 性质 | 证据 |
|------|------|-----:|------|------|
| 开机 → sglang 自启 | 08:52:49 → 08:53:05 | 16s | 正常 | unit enabled |
| start.sh 自检 + python import | 08:53:05 → 08:53:37 | 32s | 正常（venv 冷） | serve.log 首条 |
| 第 1 次 init + 权重加载 | 08:53:37 → 08:54:20 | ~43s | **被杀浪费** | journal 08:54:20 Stopping（Consumed 31.1s CPU） |
| harness stop→start 间隙 | 08:54:20 → 08:54:25 | 5s | 脚本设计 | model-ready-check.sh L97–99 |
| 第 2 次自检 + init | 08:54:25 → 08:54:54 | 29s | 正常 | 08:54:46 server_args |
| **主模型 Load weight** | 08:54:54 → 08:58:19 | **205.05s** | **冷启动 ×2.2** | 热基线 91.4s / 93.1s |
| DFlash2 draft 权重 | 08:58:20 → 08:58:28 | 7.43s | 偏慢（热 1.0s） | 同上 |
| KV/Mamba 池 + GDN prewarm | 08:58:28 → 08:59:03 | 35s | 正常 | KV 10.91s；GDN 22.5s |
| CUDA graph capture | 08:59:03 → 08:59:12 | 8.8s | 正常（缓存命中） | triton/inductor 缓存 743MB |
| warmup + freeze_gc 失败 | 08:59:16 → 09:00:07 | 51s | **隐性收尾** | http_server.py L2610 urllib3 报错 |
| 状态流转 + ctx_sync | 09:00:12 → 09:00:43 | 31s | 正常但串联 | desired-state.sh |

引擎自报汇总：`Engine startup timings (s): load_weight=212.48, kv_cache_allocation=10.91, scheduler_e2e=260.92`

---

## 3. 根因 #1：巡检脚本"杀掉重来"（浪费 ~81s）

证据链（全部可复查）：

1. `08:54:15` deploy-loop-harness.timer 触发 → `/tmp/deploy-loop-harness.log`：`[08:54:20] Model stack not ready — attempting restore...`
2. `model-ready-check.sh` Phase 1 **无条件**执行 `"$DEFAULT_MODEL_CLI" stop`（L97）——此时第 1 次 sglang 已正常加载 44s，一杀了之。
3. `08:54:20` journal：Stopping/Stopped；`08:54:25` 第 2 次启动（最终存活）。
4. harness 等待窗口只有 **max 120s**（L102–114），冷启动要 4.4 分钟 → `08:59:20` "timed out after 300 seconds"，exit 1。**既杀了正在健康的加载，自己也没等到结果。**
5. watchdog 同期每 30s 报 `Service down but desired state is 'stopped' — skipping recovery`（08:54:32–08:59:14 ×10）：读到的是旧值 "stopped"，在最需要恢复的 5 分钟里全程休眠。

---

## 4. 根因 #2：冷启动权重加载 205s（热态 91s）

### 冷 / 热对比

| 阶段 | 12-09 11:39（当日首次） | 12-09 12:33（page-cache 热） | 12-10 08:54（重启后冷） | 历史 trace 冷启动* |
|------|----------------------:|---------------------------:|----------------------:|------------------:|
| 主模型 Load weight | 93.1s | 91.4s | **205.1s** | 140–454s |
| DFlash2 draft | 1.0s | 1.1s | **7.4s** | 4–22s |
| CUDA graph（target+draft） | 274.7s + 663.9s | 4.0s + 1.5s | 7.3s + 1.5s | 3–9s |
| 端到端 | ~23 min | ~2.5 min | 4.4 min（引擎） | 89–820s |

\* 来自 `~/deploy/reports/boot-load/load-profile.jsonl`。冷启动权重加载 140–200s 是历史常态，不是今天独有。

### 加载机制说明（流式，不是两段式）

权重加载是**流式**的：一个 safetensors 分片（~4GB）→ 临时缓冲 → 搬进显存 → 释放缓冲，重复 11 次。任意时刻内存里只有正在处理的一小块，**不会**把 40GB 全攒在内存里再拷显存（日志佐证：加载开始显存可用 94GB，结束用 42GB，中间没有内存爆压）。

但有两个"非纯流式"的点：

1. **元数据先行**：加载第一步要把 config、tokenizer、safetensors 索引全部读进内存（建显存骨架需要知道每个张量的形状/位置），日志里体现为 `08:53:46 Load weight begin` → `08:54:54` 才真正开始搬数据，中间 ~68s 在建骨架。
2. **换页挤压**：30GB 内存本就住着 ~13GB 服务，加载的临时分配再压上去，内核开始把脏页写出 swap（当前 swap 用了 6.9GB），读写抢同一条 NVMe 管道，有效读取速率被拖到 ~215MB/s（盘的顺序读能力 ~3GB/s）。

> 注意：swap 里 6.9GB 不全是本次加载产生的，也可能有遗留换出页。"换页挤压"是放大因素，主因仍是 44GB 从空缓存冷读。两者叠加才从 91s 变 205s。
>
> 验证方法：下次启动加载时跑 `vmstat 1` 看 `so` 列，或 `iostat -x 1` 看 nvme 实际读速率——若 `so` 持续非零即坐实换页挤压。

### 关于"反量化"的澄清

加载时的转换步骤实际是**量化/格式打包**（`quant=modelopt_mixed, quant_algo=MIXED_PRECISION`），不是反量化：

- checkpoint 是 NVFP4（4-bit）存储格式，GPU kernel 要的是特定 bit 排布 + block scale 布局，中间必须翻译；
- `MIXED_PRECISION` = 混合精度：FFN 大头压 4-bit，敏感层（attention/layernorm）保留 FP8/BF16，加载时按层区分处理；
- 这步是纯计算，不占硬盘带宽，不是 205s 的大头——优化方向是预热/减少换页，不是动这步。

---

## 5. 根因 #3：就绪后 ~100s 隐性收尾

- sglang 自己的 "fired up"（09:00:07）比端口可服务（08:59:02）晚 **65 秒**：中间是 agent-e2e sweep 08:59:16 发出的长上下文 warmup 请求（系统 prompt 含完整工具定义，09:00:36 才 Finish）。
- warmup 后 `post-warmup freeze_gc failed`（http_server.py L2610，urllib3 ConnectionError——去连一个当时没起来的端口，疑似 headroom-proxy/langfuse 之一）。不致命，但拖长了"就绪"定义。
- 09:00:43 desired-state → running 后 `ctx_sync.py`（≤90s）对齐 6 个 agent 上下文窗口，watchdog/e2e 才转绿（09:00:58）。
- "部署完成"实际有 5 个时间点：端口可服务(08:59:02) / fired up(09:00:07) / watchdog 记录(09:00:12) / ctx_sync 完成(09:00:43) / e2e 全绿(09:00:58)。

---

## 6. 优化建议

| 优先级 | 建议 | 预期收益 | 改动点 |
|--------|------|---------|--------|
| **P0** | **修 harness 竞态**：`model-ready-check.sh` restore 前先看 systemd unit——处于 activating 且启动时间 < budget（如 600s）时只等待、绝不 stop+restart；或让 harness 只调 `--check-only`，恢复完全交给 watchdog（它有 1800s budget 和 "still loading — waiting" 逻辑） | 省 ~81s；消除循环重启风险 | model-ready-check.sh L88–99；`systemctl --user show -p ActiveState,ActiveEnterTimestamp` |
| **P0** | **修 watchdog 对 desired-state 的信任**：状态文件加开机标识（`/proc/sys/kernel/random/boot_id`）或时间戳，跨 boot 的 "stopped" 一律不采信 | 恢复路径在冷启动窗口内真正可用，不再 10 连 "skipping recovery" | common/desired-state.sh + watchdog |
| **P1** | **压掉冷启动的 110s**：① 开机 timer 先对模型目录预读一遍（44GB @ ~3GB/s ≈ 15s，把 205s 拉回 ~95s）；② 缓解内存压力（30GB vs 44GB 很紧）：给 sglang unit 设 MemoryHigh、减少常驻服务、或换 zram；③ 长期：权重放 tmpfs 或探索 SGLang mmap/preload 选项 | 权重加载 205s → ~95s | 开机 timer / systemd unit |
| **P1** | **harness 等待窗口对齐真实冷启动**：120s → ≥600s（serve.log 自身 timeout 1800s）；配合 P0-1 后自动消解 | 消除 "timed out after 300 seconds" 误报 | model-ready-check.sh L102–114 |
| **P2** | **查 freeze_gc 的 urllib3 连接目标**（http_server.py L2610），修掉让 "fired up" 提前且日志干净 | −几秒 + 日志干净 | sglang 分支或上游服务 |
| **P2** | **统一"部署完成"口径**：以 watchdog 确认 + ctx_sync 完成为唯一事件；并把每次启动 phases/gaps 追加进 `boot-load/load-profile.jsonl`，下次 profiling 自动化 | 口径清晰 + 免手工扒日志 | deploy-lib / watchdog |
| **P3** | **开机前 60s 并行化**：watchdog 的 LiteLLM proxy restart（08:53:06–08:53:31）延后到 backend 就绪后再做 | 开机前 1 分钟更干净 | deploy-watchdog |

**P0 + P1 做完，重启后部署可从 ~8 分钟压到 4 分半以内。**

---

## 7. 关键原始日志摘录

```text
# journal（user unit）— 第 1 次启动被杀
08:53:05 Started sglang-qwen4-nvfp4.service
08:54:20 Stopping sglang-qwen4-nvfp4.service...
08:54:20 Consumed 31.087s CPU time, 12.0G memory peak   ← 只活 75s，白加载
08:54:25 Started sglang-qwen4-nvfp4.service              ← 第 2 次（最终存活）

# /tmp/deploy-loop-harness.log
[08:54:20] Model stack not ready — attempting restore...
[08:59:20] error: Model readiness check ... timed out after 300 seconds

# /tmp/deploy-watchdog.log
08:54:02 Model unit still loading — waiting instead of restart (56s, budget 1800s)
08:54:32 … 08:59:14  Service down but desired state is 'stopped' — skipping recovery  ×10
09:00:12 Current model recorded: sglang_qwen4_nvfp4

# serve.log（第 2 次，引擎内部计时）
08:54:54 Load weight begin (avail 94.21GB)
08:58:19 Load weight end. elapsed=205.05s   ← 主模型，冷
08:58:28 Load weight end. elapsed=7.43s     ← DFlash2 draft
08:58:39 KV Cache allocated (10.88+2.72 GB ×2) + Mamba cache
08:59:03 Prewarmed FlashInfer GDN prefill (22.5s)
08:59:10 Capture target verify CUDA graph end (7.26s)
08:59:12 Capture draft verify CUDA graph end (1.54s)
08:59:12 Engine startup timings (s): load_weight=212.48, kv_cache_allocation=10.91, scheduler_e2e=260.92
08:59:02 端口 9070 首次可服务（/v1/models 200）
09:00:07 The server is fired up and ready to roll!   ← 中间 46s warmup + freeze_gc 报错

# 基线（serve.log, 12-09）
11:39 Load weight 93.14s | 12:33 Load weight 91.44s（page-cache 热）
12:33 全程 ~2.5 min（graph capture 仅 4.0s+1.5s，缓存命中）

# 历史 trace（boot-load/load-profile.jsonl，旧模型开机记录）
12-08 22:42  e2e=216s  main_weight=139.4s
12-09 02:02  e2e=89s   main_weight=49.7s   ← 最理想的一次
```

---

*报告生成：2026-12-10 ｜ 分析过程未触碰任何 vLLM/SGLang 进程，全部基于既有日志与状态文件。*