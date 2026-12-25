# Qwen3.6/3.8-27B-FP8 × RTX PRO 6000 (96GB) vLLM 部署工程分析报告

> **日期**: 2026-10-08
> **性质**: 只读分析报告 —— 本次分析未改动任何部署配置、模型或代码
> **触发问题**: 12 子任务 agent 工作流单任务 ~3 小时（200-300K 输出 tokens、100+ 次 tool 调用），如何分段归因、与业界对比、有哪些工程实践可替换

---

## TL;DR

1. **分段结论**：平均每个请求 38.6s 端到端 = **7.3s 首字等待（19%）+ 31.3s 生成（81%）**；任务级 3 小时 ≈ 80-110 分钟纯生成 + 12-20 分钟首字排队 + ~1 小时工具执行/编排。**推理本身不是唯一大头，且首字等待主要是并发排队而非缓存失效**（prefix 命中率 89.5%，warm TTFT 实测 0.30s vs cold 1.41s）。
2. **业界坐标**：单流 decode 理论上限 ≈ 60-66 tok/s（带宽 roofline），实测并发下单请求 ~33 tok/s；prefill 达成 ≥4200 tok/s（≥227 TFLOPS）——**prefill 健康，decode 与 TTFT 排队有优化空间**。与云上 B200 集群（1M tok/s 级聚合吞吐）不在一个量级，但与"单卡工作站"定位匹配。
3. **最高杠杆的三件事**（均不需要动模型）：**① 并发治理（活跃 agent ≤2）**、**② 分段观测固化（TTFT/TPOT 分位数看板 + agent 侧计时）**、**③ 投机解码 A/B（业界实测 EAGLE3 对 Qwen3.6-27B ≈1.9× decode）**。次级：`max-num-batched-tokens` 调参、SGLang 引擎 A/B、注意力后端验证。

---

## 1. 部署快照（现状事实）

### 1.1 硬件（实测 nvidia-smi）

| 项 | 值 |
|---|---|
| GPU | NVIDIA RTX PRO 6000 Blackwell Workstation Edition |
| 显存 | 97887 MiB（96 GB GDDR7 ECC，512-bit） |
| 显存带宽 | **1792 GB/s**（官方规格） |
| SM / 显存最大频率 | 3090 / 14001 MHz |
| 功耗上限 | 450 W（分析时温度 79°C） |
| 驱动 / CUDA | 595.71.05 / CUDA 13.2（nvcc build cuda_13.2） |

### 1.2 软件与启动参数（来自 `model-deploy/models/vllm-prod.yaml` = 单一事实源，与进程命令行核对一致）

| 参数 | 值 | 备注 |
|---|---|---|
| 模型 | Qwen3.8-27B-FP8（served alias `Qwen3.6-27B-FP8`） | `/home/xuefeiz2/models/Qwen3.8-27B-FP8` |
| 引擎 | **vLLM 0.21.0**（Zero-Compile），venv `~/deploy/vllm-prod/.venv` | 端口 9070，LiteLLM proxy 15721 |
| 量化 / KV | `--quantization fp8` + `--kv-cache-dtype fp8` | W8A8 权重 + FP8 KV |
| 注意力后端 | **TRITON_ATTN** | 约束：Qwen3.6-27B-FP8 系缺 q/k/v 校准，FLASHINFER 会崩（AGENTS.md §4） |
| 上下文 | `--max-model-len 262144`（YaRN 扩展） | 单卡承载 256K 上下文 |
| 调度 | chunked-prefill ✓、prefix-caching ✓、**async-scheduling ✓** | `--max-num-batched-tokens 16384`、`--max-num-seqs 8` |
| 工具调用 | `--enable-auto-tool-choice` + qwen3_coder parser + qwen3 reasoning parser | agent 场景关键路径 |
| 显存 | `--gpu-memory-utilization 0.85` | 87.4/97.9 GB 实际占用 |
| 环境 | `VLLM_ALLOW_LONG_MAX_MODEL_LEN=1`、`OTEL_SERVICE_NAME=vllm-server` | OTEL 已预留 |

### 1.3 运行时指标（2026-10-08 实测，服务自 08:41 起累计）

| 指标 | 值 | 来源 |
|---|---|---|
| 完成请求数 | 1298（1290 stop / 8 length） | `vllm:request_success_total` |
| 平均 prompt 长度 | **88.4K tokens**（1.147e8 / 1298） | `vllm:request_prompt_tokens_*` |
| 平均输出 | ~937 tokens/请求（1.22e6 累计） | `vllm:generation_tokens_total` |
| 平均 TTFT | **7.30 s**（9499.9 / 1302） | `vllm:time_to_first_token_seconds_*` |
| 平均端到端 | **38.6 s**（50166 / 1298） | `vllm:e2e_request_latency_seconds_*` |
| 平均 TPOT（推算） | (38.6−7.3)/937 ≈ **33 ms/token ≈ 30 tok/s** | 公式 |
| prefix 命中率 | **89.5%**（1.069e8/1.194e8） | `vllm:prefix_cache_*` |
| KV 占用 | 4%~24%（随并发波动，**无淘汰压力**） | `vllm:kv_cache_usage_perc` |
| 聚合出字速率 | 38-63 tok/s（10s 采样，1-2 并发）→ 更高负载时更高 | `generation_tokens_total` 差分 |

### 1.4 微基准（本次分析实测，`/tmp/kv_bench.py`，exit 0）

| # | 场景 | 结果 | 并发（running） |
|---|---|---|---|
| 1 | 短 prompt + 127 tok 生成 | 端到端 3.75s，**33.9 tok/s** | 4→3 |
| 2 | **冷前缀 prefill** 5512 tok | **1.31s → ≥4200 tok/s** | 3 |
| 3 | **热前缀下一轮**（模拟 tool 回来） | **0.31s**（前缀命中，不重算） | 3 |
| 4 | 5.5K 上下文 decode 150 tok | 4.51s，**33.2 tok/s** | 3 |
| 对照 | 更早探针：冷 1.41s → 热 0.30s | 缓存跨轮存活，4.7× TTFT 差 | 当时 3 |

> 局限：本机真实 agent 流量始终 running≥3，**未取到干净的 solo（running=1）decode 样本**；~33 tok/s 是"3-4 并发下每请求"的值，solo 预计明显更高。

---

## 2. 课题一：怎么分段 —— 测量学框架

分段要在两个层面做：**请求级（服务端）** 和 **任务级（agent 端）**。3 小时的账只有两边对齐才能归因。

### 2.1 请求级分段：一个请求的时间轴

```
客户端 ──prompt──▶ [ proxy 15721 ] ──▶ vLLM 排队  ──▶ prefill(冷/热)  ──▶ decode 循环  ──▶ finish
                   ├ proxy 自身开销 ─┤├ queue wait ├┤ TTFT − wait ├┤ TTOT = TTFT→最后token ├
```

| 段 | 含义 | 当前值 | 测量命令/指标 |
|---|---|---|---|
| ① queue wait | 排在别人 prefill/decode 后面 | 未单独暴露（含在 TTFT 内） | `vllm:num_requests_waiting`；TTFT−（自算 prefill 时间） |
| ② prefill（冷） | 全新前缀实算 | ≥4200 tok/s；88K 冷启动理论 ≈ 21s | 微基准 [2]；差分 `prefix_cache_queries−hits` |
| ②′ prefill（热） | 命中只算新增 suffix | **0.30s** | 微基准 [3] |
| ③ decode | 每 token 一步 | TPOT ≈ 33ms（≈30 tok/s/请求 @3-4 并发） | `(e2e−TTFT)/gen_tokens` |
| ④ e2e | 全程 | 38.6s 均值 | `vllm:e2e_request_latency_seconds_*` |

**聚合看板一条公式**：
`任务时间 ≈ ΣTTFT + Σdecode + 工具执行 + 编排空转`，其中 `ΣTTFT = 100+轮 × 平均TTFT`。

### 2.2 任务级分段：3 小时怎么切

| 段 | 估算 | 依据 |
|---|---|---|
| A. 纯生成（decode） | **80-110 min** | 250K tok ÷ 33-50 tok/s（并发下限取 33） |
| B. 首字等待（TTFT 累计） | **12-20 min** | 7.3s × 100-130 轮 |
| C. 工具执行（测试/构建/搜索） | **~50-70 min** | 残差；每轮 30-60s，与 GPU 无关，受 CPU 侧 codegraph/agentsview 抢核影响 |
| D. 编排空转（agent 框架自身） | 含在 C 内 | workflow 每步 spawn、上下文序列化 |

**任务级分段的落地测法**（不动模型，只加计时）：
1. 在 local worker 的 workflow 每个 step 打点：`prompt_send / first_token / tool_start / tool_end`，四类时间戳落日志。
2. 服务端已有 `OTEL_SERVICE_NAME=vllm-server` 预留 —— 可评估开 vLLM 的 OTel trace 把请求级 TTFT/队列对齐到轮次。
3. LiteLLM 侧请求日志（`/tmp/litellm-advanced.log`）可交叉核对轮次时间线。

### 2.3 现成工具盘点（本仓库已有）

| 工具 | 位置 | 用途 |
|---|---|---|
| Prometheus + Grafana | `vllm-grafana/`（9091/3000，AGENTS.md） | 加 TTFT/TPOT **分位数**（p50/p95）面板，均值会掩盖长尾 |
| `/metrics` 差分采样 | `curl localhost:9070/metrics` | 本报告探针脚本模式（`/tmp/kv_probe.py`、`/tmp/kv_bench.py`）可固化为 `scripts/` 下的分段基准 |
| metrics scraper + trace start | `vllm_fp8 start` 自带（ensure_helpers） | 已有采集，补看板即可 |
| e2e CI | `proxy-switch/tests`、proxy-ci.yml | 任何调参的回归门禁（含 SSE streaming 测试） |

**分段实验协议**（必须遵守 AGENTS.md 测试生命周期）：任何要占 9070 的 A/B（换引擎/换后端）= Phase1 记录现状 → Phase2 `timeout 300` → Phase3 恢复原模型并验证健康。**纯读 metrics/发小请求的测量不在此列**。

---

## 3. 课题二：和业界比什么、怎么比

### 3.1 硬件坐标系

| 卡 | 显存 | 带宽 | FP8 算力(标称) | 定位 |
|---|---|---|---|---|
| **RTX PRO 6000 BE (本机)** | **96 GB** | **1.79 TB/s** | 工作站级（标称 ~1 PFLOPS 级，未从官方页核实到确切值） | 单卡最大显存工作站卡 |
| RTX 5090 | 32 GB | 1.79 TB/s | 消费旗舰 | 装不下 256K 长上下文 + 大 KV |
| H100 SXM | 80 GB | 3.35 TB/s | ~4 PFLOPS FP8 | 云主力，带宽 1.9× |
| H200 | 141 GB | 4.8 TB/s | 同 H100 | 长上下文友好 |
| B200 | 192 GB | 8 TB/s | ~9 PFLOPS FP8 | 集群级 |

**解读**：
- 本机的**独特优势是 96GB 显存**——单卡塞下 262144 上下文 + 8 并发长会话 KV，这是 5090/H100 做不到的。
- **短板是带宽只有 H100 一半** → decode（带宽受限）天然吃亏，这是物理上限，不是配置错误。

### 3.2 性能坐标：实测 vs roofline vs 业界

**Decode roofline（batch=1 上限）**：
`27 GB (FP8 权重) ÷ 1792 GB/s = 15.1 ms/token → ≈ 66 tok/s`（88K 上下文再读 KV ~2 GB ≈ +1.2 ms → **≈ 61 tok/s**）。
- 实测：3-4 并发下每请求 ~33 tok/s，聚合约 100+ tok/s——**batch 化把聚合吞吐推过单流 roofline 是正常且健康的**（decode 是带宽受限，batch 摊薄权重读取）。
- 结论：**配置没有明显跑偏，单请求慢是"共享"的代价，不是引擎没调好。**

**Prefill**：
- 实测 ≥4200 tok/s（5512/1.31s，且当时混着 3 个 decode）→ 换算 **≥227 TFLOPS 达成**（2×27e9×5512/1.31）。单看冷 88K ≈ 21s 上限，但真实轮次 89.5% 命中只算 suffix → 平均 TTFT 7.3s 自洽。
- **prefill 不是瓶颈；TTFT 长尾来自并发排队**（`max-num-batched-tokens 16384` 全局共享）。

**业界参照点**（公开来源，见附录）：
| 参照 | 数字 | 含义 |
|---|---|---|
| Google Cloud：Qwen 27B FP8 on B200 + vLLM | **1M tok/s** 聚合 | 集群规模天花板，与单卡不可比，仅标定"聚合吞吐"的业界上限 |
| Reddit：Qwen3.6-27B 全家投机解码横评 | **EAGLE3 ≈1.9×**，K=3 后收益平；ngram 勉强 | 与本机模型同族，直接可借鉴 |
| Red Hat / AWS | EAGLE-3 最高 2.5×；P-EAGLE 再 ×1.69 | 投机解码是该量级模型的标准实践 |
| NVIDIA 论坛：Qwen3.8-27B on DGX Spark | DFlash2 优于 vLLM MTP，中位轮次 3.6s | 同模型代际的竞品引擎参照 |
| 业界 agent 服务目标（经验值） | warm TTFT p50 <1-2s、TPOT 20-50 tok/s 可接受 | 本机 warm 0.30s ✓；**TTFT 均值 7.3s 是唯一不达标项**，且归因于并发 |

### 3.3 引擎/特性对照（"业界有而我们没有"清单）

| 实践 | 业界状态 | 本部署 | 差距 |
|---|---|---|---|
| 连续批处理 + chunked prefill | 标配 | ✓ | 无 |
| Prefix caching | 标配 | ✓ 89.5% | 无 |
| FP8 权重 + FP8 KV | 标配 | ✓ | 无 |
| 异步/重叠调度 | SGLang overlap、vLLM async-scheduling | ✓ `async_scheduling` | 无 |
| **投机解码（EAGLE3/MTP/DFlash）** | 同级模型普遍开启，1.9-2.5× | **✗** | **最大单项缺口** |
| 高性能注意力（FlashInfer / FA3） | SGLang 默认、TRT-LLM | TRITON_ATTN（受校准约束） | 中，需验证 |
| `max-num-batched-tokens` 按负载调优 | 按场景 16K-64K | 固定 16384 | 小，可 A/B |
| Prefill/Decode 分离（disagg） | 多卡集群实践 | 单卡 N/A | 不适用 |
| 分位数 SLA 看板（TTFT/TPOT p50/p95） | 标配 | 均值 only | **观测缺口** |

---

## 4. 课题三：可替换/重构的工程实践（优先级矩阵）

> 原则：**P0 零改动先拿收益；P1 走 YAML + `generate-artifacts.py`（绝不手改生成的 start.sh）+ e2e CI 回归 + AGENTS.md 生命周期；P2 结构性改造单独立项。**

### P0 — 不动部署，立刻可做

| # | 项 | 动作 | 预期收益 | 验证方式 |
|---|---|---|---|---|
| 1 | **并发治理** | 活跃 agent session ≤2（workflow 子任务串行或 2 并发）；闲置的 claude/codegraph/qemu 关掉 | 平均 TTFT 7.3→1-2s 量级；单任务预估 **-30%~-50%**；工具执行也因 CPU 释放而加速 | `num_requests_running` 观察 + 任务墙钟对比 |
| 2 | **分段观测固化** | Grafana 加 TTFT/TPOT **p50/p95**、`prefix_cache` 命中率、`kv_cache_usage`、queue 深度面板；把 `/tmp/kv_bench.py` 模式固化成 `scripts/segment-bench.sh` | 让"3 小时花在哪"永远可归因 | 看板能出图即达标 |
| 3 | **任务级打点** | local worker workflow 每步记 `send/first_token/tool_start/tool_end` | 拆出 C 段（工具执行）真实占比 | 跑 1 个子任务出分段表 |
| 4 | **上下文卫生** | 每子任务新会话；system prompt/工具定义保持稳定、历史 append-only；避免早期 compaction 改写前缀 | 保住 89.5% 命中率；命中掉 10 个点 ≈ 每轮多算 8-9K tok | 命中率趋势不下滑 |

### P1 — 低风险调参/换引擎（须 A/B + CI 回归）

| # | 项 | 具体改动 | 预期 | 风险/前置 |
|---|---|---|---|---|
| 5 | **投机解码 A/B**（最大单项） | vLLM 0.21 EAGLE3（Qwen3.6-27B 社区实测 ~1.9×）或 ngram/MTP 起步 | decode 33→50-60 tok/s，**3h 任务省 20-30min** | 需 draft 模型/EAGLE 头存在；验收率在 reasoning/tool-call 上需实测；**e2e tool-calling + SSE 测试必须过** |
| 6 | **`max-num-batched-tokens` 16384→32768** | `model-deploy/models/vllm-prod.yaml` → `generate-artifacts.py` | 并发下 prefill 排队减半，TTFT 长尾↓ | 单步变重 → decode 抖动；A/B 看 p95 TPOT 不劣化 |
| 7 | **`max-num-seqs` 8→12** | 同上路径 | 吞吐↑（更多 batch 摊薄权重读） | 盯 `kv_cache_usage_perc` <70%，长上下文场景可能触发抢占；本机 KV 容量指标语义存疑（见 §6） |
| 8 | **SGLang 引擎 A/B** | 仓库已有 `sglang-qwen38-fp8-prod`（flashinfer 后端） | 同模型换引擎的 TTFT/decode 对照，可能绕开 TRITON_ATTN 限制 | 9070 独占，走完整测试生命周期；SGLang 历史 debug 记录见 `docs/debug-sglang-*` |
| 9 | **注意力后端验证** | 评估 Qwen3.8-27B-FP8 是否具备 q/k/v 校准 → FLASHINFER A/B | attention kernel 加速，decode/prefill 双收益 | **AGENTS.md §4：Qwen3.6-27B-FP8 已证实缺校准**；Qwen3.8 需先验证，失败即回 TRITON_ATTN |

### P2 — 结构性（单独立项）

| # | 项 | 说明 |
|---|---|---|
| 10 | **KV 容量策略** | `max-model-len 262144` 是按最长需求配的：若 agent 实际峰值 ≤128K，降到 128K 可让 KV 池容纳更多并发长会话（命中率更稳）。反向：确认 `num_gpu_blocks` 指标语义（当前读数 1024×16=16K tokens 与 88K 实际 prompt 矛盾，疑为 vLLM 0.21 指标语义变化）后再谈容量规划 |
| 11 | **代理层限流** | LiteLLM 对单 agent 的 rpm/并发做软上限，把"抢额度"挡在源头（与 P0-1 双保险） |
| 12 | **profiling 深挖** | vLLM torch profiler / nsys 抓一个 88K 请求的 kernel 级分段，确认 attention vs GEMM 占比，为 #9 提供依据 |
| 13 | **多卡/多实例** | 单卡项目不适用；若未来加卡，业界标准是 disagg prefill/decode 或 TP——超出当前硬件 |

### 明确不做 / 冻结项

- ❌ 安装 flash-attn（Blackwell 编译失败，AGENTS.md §3）
- ❌ 手改生成的 `start.sh`（必须走 `models/*.yaml` + `generate-artifacts.py --check`）
- ❌ NVFP4 / vllm-next / vllm-nightly（冻结区）
- ❌ 回退 `openai/` 前缀（SSE 重复 message_start 回归，Issue #11）

---

## 5. 建议的推进顺序（全部先只读/可回退）

1. **W1（零风险）**：P0 全部 —— 并发治理 + 看板分位数 + 任务打点，重跑 1 个子任务取"分段基线"。
2. **W2（A/B 一次只动一个变量）**：`max-num-batched-tokens`（#6）→ 投机解码（#5）。每次 A/B 按 AGENTS.md 三阶段生命周期 + proxy-ci 全绿。
3. **W3（可选）**：SGLang 引擎对照（#8）、注意力后端（#9）。
4. 每步都用 §2 的同一把尺子（TTFT p50/p95、TPOT、命中率、任务墙钟）记录，进 `.loop/loop-run-log.md` 或 `docs/` 存档对比。

---

## 6. 附录

### A. 完整启动命令（实测进程）

```bash
vllm serve /home/xuefeiz2/models/Qwen3.8-27B-FP8 \
  --attention-backend TRITON_ATTN --host 0.0.0.0 --port 9070 \
  --chat-template .../chat_template.jinja --tokenizer-mode auto \
  --tensor-parallel-size 1 --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 262144 --trust-remote-code --gpu-memory-utilization 0.85 \
  --kv-cache-dtype fp8 --quantization fp8 \
  --enable-auto-tool-choice --tool-call-parser qwen3_coder --reasoning-parser qwen3 \
  --enable-chunked-prefill --enable-prefix-caching \
  --max-num-seqs 8 --max-num-batched-tokens 16384 \
  --disable-custom-all-reduce --async-scheduling
```

### B. 分段测量速查

```bash
# 请求级四连（立即可用）
curl -s localhost:9070/metrics | grep -E '^vllm:(time_to_first_token_seconds_sum|time_to_first_token_seconds_count|e2e_request_latency_seconds_sum|e2e_request_latency_seconds_count)'
curl -s localhost:9070/metrics | grep -E '^vllm:prefix_cache_(hits|queries)_total'
curl -s localhost:9070/metrics | grep -E '^vllm:(kv_cache_usage_perc|num_requests_(running|waiting))'
# 出字速率 10s 差分
A=$(curl -s localhost:9070/metrics | grep '^vllm:generation_tokens_total'); sleep 10; B=$(curl -s localhost:9070/metrics | grep '^vllm:generation_tokens_total')
```

### C. 公式

- 屋顶线单流 decode：`tok/s ≈ 显存带宽 ÷ (权重字节数 + ctx×每token KV字节数)`
- `TPOT = (e2e − TTFT) / completion_tokens`
- prefill 达成 FLOPS ≈ `2 × 参数量 × prefill_tokens ÷ prefill耗时`
- 任务墙钟 ≈ `ΣTTFT + Σdecode + 工具执行 + 编排空转`

### D. 参考来源

- RTX PRO 6000 Blackwell Workstation 规格（96GB GDDR7 / 1792 GB/s / 512-bit）：techpowerup、boston.co.uk、NVIDIA 官方产品页（2025-2026 检索）
- EAGLE3 横评（Qwen3.6-27B，~1.9×）：reddit r/LocalLLaMA，2026-08
- vLLM 投机解码官方博客（2026-08-23）、Red Hat EAGLE-3 指南（2025-07）、AWS P-EAGLE（2026-03）
- Google Cloud：1M tok/s Qwen 27B FP8 on B200（medium/gke，2026）
- NVIDIA 论坛：Qwen3.8-27B on DGX Spark 引擎对比（2026-08）

### E. 本报告的局限

1. **未取到 solo 基线**：分析期间本机真实 agent 流量持续 running≥3，干净的单流 decode/TTFT 需要空窗期补测（方法见 §2.3）。
2. `num_gpu_blocks=1024` 指标语义与 262144 上下文矛盾，KV 总容量为推算值，做容量规划前需核实 vLLM 0.21 指标语义。
3. 业界数字来自公开博客/论坛，非同机复测，仅作量级参照。
4. 投机解码/后端切换的收益是**预估**（基于同族模型公开横评），本机 A/B 前不作承诺。
