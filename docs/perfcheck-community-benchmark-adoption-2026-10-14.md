# 提案梳理与派工单：qwen3.8-27B 链路优化测试框架增补 + 社区 benchmark 统一标准

> 日期: 2026-10-14 · 梳理依据: 2026-10-13 的会话产物与当夜落盘的 commit（`9d51d3d`/`9320192`/`d8195b2`/`d55915a`/`ad22ab2`）
> 链路对象: 生产 boot default `vllm-qwen38-fp8`（checkpoint `Qwen3.8-27B-FP8`，served alias `Qwen3.6-27B-FP8`，端口 9070，前挂 LiteLLM 15721）
> 状态: **D1/D2 已拍板（2026-10-14：主标尺 = `vllm bench serve`；今晚 T0–T6 全量派发 sub-agent）**；D3–D5 仍开放

---

## 1. 提案还原（2026-10-13 提出）

**原始诉求（口语重构）**：让 sub-agent（睡前跑）帮忙增补本项目针对 qwen3.8-27B 链路的优化测试框架代码；最好引入社区成熟的 benchmark，把未来所有"链路优化"的测试标准统一起来，别自己造轮子。

**它从哪来**——同一天的三件事把必要性坐实了：

| 时间 | 事件 | 证据 |
|---|---|---|
| 10-13 白天 | 9070 长上下文 TPS 悬崖调查结案：瓶颈是「每步 CPU 开销随 ctx 线性增长（~0.6ms/1K）」，GPU 只用到 14% 带宽；同一进程短 ctx 77.2 tok/s vs 长 ctx 15 tok/s，两个数都真 | `HANDOFF-9070-longcontext-tps-2026-10-13.md` |
| 10-13 白天 | 记录已知故障模式：长跑进程 α 崩塌（0.0002，重启即愈）；方法论教训（SSE 多 token 导致 tok/s 低报 2×、spec 指标真名、冷 prefill 必须换 seed） | 框架文档 §7.1、§7 排期表 |
| 10-13 夜间 | perfcheck V0 落地：环境门、记录层、冻结 fixture、quick/full/sweep 三档；当夜即抓出 3 个真缺陷 | commit `9320192`、`9d51d3d`、ADR-0002/0003/0004 |

**提案的定性**：V0 解决的是"凭什么信"（同一把尺子、可复现、不假通过）；本次增补要解决的是"尺子本身够不够格"——负载发生器、数据集、指标口径要升级到社区标准，让每次 A/B 既能内部复现，也能对外对标。

---

## 2. 现状：已落地的东西（= 增补的地基，不要重写）

| 层 | 模块 | 状态 |
|---|---|---|
| L0 assets / L1 theory / L1b spec | `assets.py` `theory.py` `spec.py` | ✅ |
| L2 probe / L2b segments | `probe.py` `segments.py`（solo/长ctx/冷prefill/并发；queue/prefill/decode 分段；`--via-proxy` 开销分解） | ✅ |
| L3 telemetry | `telemetry.py` + `~/vllm-logs` 历史 CSV 画像 | ✅ |
| L4 verdict | `verdict.py`（±5% 噪声带 / decode 效率带 / α 判据） | ✅ |
| V0 环境门 | `env_gate.py`（外来 GPU 进程 / swap / 未登记重启 → REFUSE-TO-MEASURE exit 3） | ✅ |
| V0 记录层 | `records.py` + `reports/bench/{runs.jsonl,runs/,baselines/}`，指纹不匹配判 STALE-BASELINE | ✅ |
| V0 编排层 | `suite.py` + `deploy test quick\|full\|sweep` | ✅ |
| V0 激励集 | `fixtures.py` + `tests/fixtures/bench/ctx170k.txt`（167,694 token 已用真 tokenizer 校验） | ✅ |
| 测试 | `tests/test_perfcheck_*.py` ×5 + `test_deploy_test_cli.py` | ✅ |

---

## 3. 缺口分析：为什么要增补、以及为什么必须借社区工具

| # | 缺口 | 后果（已发生过的） | 社区对应能力 |
|---|---|---|---|
| G1 | 负载发生器自研（`_decode_once` 线程并发），只有 p50/p95 自算，无 request-rate 模式 | "70+ vs 15 tok/s"式分歧；容量问题（并发扫掠、过饱和点）答不了 | `vllm bench serve --max-concurrency` / `--request-rate` / `--percentile-metrics ttft,tpot,itl,e2el` |
| G2 | 无真实数据分布；A 档 fixture 只有 AGENTS.md 切片 | prefix cache 命中的真实收益测不出；负载画像与生产不符 | 数据集：`prefix_repetition` / `sharegpt` / `sonnet` / `custom` |
| G3 | 一次性探针与框架并存（`.scratch/longctx-probe.py`、`jcode-lifecycle*.py/.jsonl`、手搓 curl） | 口径靠人肉对齐，换个人就不可比 | 标准 client + 统一记录落盘 |
| G4 | B 档 fixture（真实 agent 会话）只有手工 jsonl，无回放工具 | agentic 长会话恰是本链路主载荷，却没进标准档位 | AIPerf trace 回放 / AgentX 方法论 |
| G5 | suite 硬编码 `MODEL = "Qwen3.6-27B-FP8"`，不随 profile 走 | 换链路（vllm-prod / SGLang 对照）时框架不可复用 | 无对应，属自身参数化 |
| G6 | 社区 client 的长上下文客户端缺陷未登记 | 直接套用在 170K 格上会出**假数**（详见 §5.3） | 上游 issue 记录 + 规避方案 |

---

## 4. 社区 benchmark 事实盘点（2026-10 检索，来源见引用）

| 工具 | 定位 | 本机可用 | 关键能力 |
|---|---|---|---|
| **`vllm bench serve`**（vLLM 0.21.0 venv 自带） | 事实标准在线 serving benchmark（InferenceMAX 自己也用它当 client） | ✅ 零新增依赖 | 12 种 `--dataset-name`（`sharegpt/burstgpt/sonnet/random/hf/custom/prefix_repetition/spec_bench/speed_bench`…）；`--max-concurrency`/`--request-rate` 负载控制；`--percentile-metrics ttft,tpot,itl,e2el`；`--ignore-eos`；`--save-result/--result-dir`；`--goodput`；`--backend vllm\|openai\|openai-chat` + `--endpoint` |
| `vllm bench sweep serve` | 多配置扫描（**跑间重置 server prefix cache**，防缓存虚高） | ✅ | 参数扫描 |
| GuideLLM（vllm-project org） | vLLM 文档钦点的生产级 benchmark | ❌ 需 pip | sweep/concurrent/throughput profile、**过饱和自动检测** |
| NVIDIA AIPerf（ai-dynamo） | SLA 导向 benchmark | ❌ 需 pip | goodput（SLO 双阈值：TTFT≤x 且 latency≤y 的请求占比）、trace/custom 数据集回放、多轮 KV TTL 用户中心计时、output throughput **per user** |
| SemiAnalysis InferenceX（ex-InferenceMAX）/ AgentX | 方法论层 | 参照 | interactivity（tok/s/user）、AgentX = 长上下文多轮 agentic 回放（共享前缀、turn 间停顿、并行 subagent）——与本机真实载荷同构 |
| MLPerf Inference v6.1 | 权威套件 | 参照 | 已含 qwen3-27b edge-agentic 场景（BFCL v4 accuracy + agentic replay），重量级，仅作对标 |

**选型结论（V1）**：

1. **主标尺 = `vllm bench serve`**：本机 venv 已有、零依赖、且它本身就是"业界标尺"（InferenceMAX 用同一 client）。不引 GuideLLM/AIPerf 进 V1（依赖与维护成本 > 边际收益），其方法论以引用方式吸收。
2. 架构上包一层 **L2c `bench_serve`**：社区 client 只当「负载发生器 + 标准指标」，本框架四件套（环境门 / 记录层 / 裁决层 / GLOSSARY 口径）套在外面——统一标准 = 社区负载 × 本地纪律。
3. B 档 fixture 回放按 AgentX 方法论设计（共享前缀 + turn 间停顿 + 固定 seed），实现上先用 `--dataset-name custom` 吃导出集，不引 AIPerf。

---

## 5. 统一标准定义

### 5.1 指标映射表（社区术语 → GLOSSARY 口径，新增术语按此表入 GLOSSARY.md）

| 社区指标 | 本项目口径 | 备注 |
|---|---|---|
| output token throughput | **aggregate tok/s** | 容量口径 |
| request latency ÷ OSL 反推 | **per-request tok/s** | 体感口径；两口径必须同时给（ADR-0003） |
| TTFT（p50/p99） | **TTFT**，冷/热分列 | 170K 冷前缀 97–138s 是已知成本，不进门 |
| ITL / TPOT | **ITL** | 跨配置比较唯一合法尺 |
| e2e latency | e2e | 不许与 ITL 混用 |
| （/metrics spec_decode 计数器） | **α** | 每个 A/B round 重算，Δdraft=0 即没开 |
| goodput（`--goodput "ttft:..,request_latency:.."`） | SLA 达标率 | full 档可选；阈值由真实流量画像反推（D3），不拍脑袋 |
| dataset_name + seed + concurrency/request-rate | baseline identity 必填字段 | 指纹缺一项即 STALE-BASELINE |

### 5.2 数据集策略（零下载优先，遵守"全流量 127.0.0.1"默认）

| 场景 | dataset-name | 下载 | 说明 |
|---|---|---|---|
| quick 冒烟 | `random` | 无 | 合成，`--random-input-len/--random-output-len` |
| full 档正式 | `prefix_repetition` | 无 | 合成 prefix 缓存工况（`--prefix-repetition-prefix-len/--num-prefixes`） |
| full 档长 ctx | `custom` | 无 | 从冻结 `ctx170k.txt` 导出的社区数据集（T2 exporter），prompt seed 轮换防缓存冒充 |
| 真实分布 | `sharegpt`/`sonnet` | **需 HF** | 列为决策点 D4；若开，数据集指纹一起冻结 |
| B 档（agent 回放） | `custom`（AIPerf trace 方法论） | 无 | 从 `.scratch/jcode-lifecycle*.jsonl` 导出 prompt 集 |

### 5.3 长上下文红线（本版本 vLLM 0.21.0，已在本机 grep 确认）

- **上游缺陷**（vllm issue #39963，2026-04）：`vllm bench serve` 的 aiohttp session 默认 `read_bufsize=64KB`，50K+ ctx 高并发下吞吐塌 ~10×、TTFT 飙到 2 分钟——**客户端伪影，服务端无辜**。修复 PR #40050 的 `read_bufsize` 参数在本机 venv 的 `serve.py` 中**不存在**（已 grep 验证）。
- **规定**：≥50K ctx 的 perf cell 不得用默认社区 client 并发跑。三选一：
  1. concurrency=1 跑（长 ctx 场景单请求本来就是目标工况）；
  2. `PYTHONPATH` 注入 `sitecustomize` 调大 `read_bufsize`（T4 实现 + 单测，不动共享 venv）；
  3. 170K 特型格继续用内部流式 client（L2 probe 的 `probe_solo_long_ctx`）。
- **另一个坑**（vllm issue #24684）：`--dataset-path` 不再隐含 `--dataset-name sharegpt`，必须显式指定，否则默认 `random` 导致口径漂移（实测输入 token 差 14%）。

### 5.4 记录层集成（不重写，适配）

`--save-result --result-dir --result-filename` 产出 JSON → adapter 解析进 `reports/bench/runs.jsonl` + 单 run 快照；baseline identity 六字段（checkpoint / 生效 cmdline / 配置指纹 / 引擎+驱动版本 / warm-cold / **引擎 PID 与启动时间**——§7.1 α 崩塌的教训）必须由 bench_serve 模块自己补齐，不依赖人肉填写。

---

## 6. Sub-agent 派工单（D1/D2 拍板后即可发）

**公共纪律（每个任务都适用）**：AGENTS.md 三阶段生命周期（Phase1 记录现状 → Phase2 `timeout 300` → Phase3 恢复原模型 + `curl /v1/models` + 路由验证）；不碰冻结区（nvfp4-prod / vllm-next / vllm-nightly / deepseek）；不手改生成物（改 `models/*.yaml` 后 `generate-artifacts.py --check`）；每个 perf round 前后各跑一次 `perfcheck alpha`；跑任何测量前先过 `perfcheck env`（exit 3 就停手上车）。

| # | 任务 | 做法 | 验收（Definition of Done） |
|---|---|---|---|
| T0 | 冒烟 spike（只读） | 空窗对 9070 跑 `random` c=1/c=4，`--save-result`；记录 JSON 全字段 | 拿到 ≥2 份 result JSON 并输出字段清单；env_gate 前置通过 |
| T1 | `scripts/perfcheck/bench_serve.py`（L2c） | 封装 CLI：`--backend openai-chat --endpoint /v1/chat/completions`、served alias、`--percentile-metrics ttft,tpot,itl,e2el`、`--ignore-eos`、`--save-result`；指标→records schema；env_gate 前置；mock 单测 `tests/test_perfcheck_bench_serve.py` | pytest 全绿；对本地 9070 实跑一次冒烟并正确落记录（含指纹六字段） |
| T2 | fixture exporter | `ctx170k.txt` → 社区 `custom` 数据集格式（单 prompt 文件，newlines→空格），manifest 记录 tokenizer 指纹与 fork 来源 | 导出集回读 token 数 = 167,694；`--dataset-name custom` 实跑 1 次成功 |
| T3 | suite 参数化 + 新 cells | MODEL/PORT/unit 按 profile 注入（`qwen38-fp8-prod` / `vllm-prod`）；新增 `q_bench_random_c4`、`f_bench_prefixrep_c2`；quick 预算 +≤120s | `deploy test quick` 端到端过；`test_perfcheck_suite.py` 更新并全绿 |
| T4 | 长上下文防坑落地 | 实现 §5.3 方案 2（sitecustomize 注入 `read_bufsize`）或固化方案 1 的调用约束 + 单测；代码注释注明上游 issue 号 | 单测绿；170K cell 行为不变（内部 client）；文档条目落地 |
| T5 | 口径统一文档 | GLOSSARY 增 §5.1 映射表；框架文档新增 L2c 节；ADR-0005（采纳社区标准 client 的决议 + #39963/#24684 两个坑的裁决记录） | 文档引用 commit 与 issue 号；`deploy test quick` 仍绿 |
| T6 | CI 集成 | `model-ci.yml` 加只读 bench smoke job（label `[self-hosted, deploy]`；`random` c=2 × 30s；环境脏 **skip 不 fail**） | workflow 语法校验通过；手动 dispatch 一次成功 |

**显式不做**：不引入 GuideLLM/AIPerf 依赖（V1）；不动 vllm-prod/.venv 里任何包；不下载 HF 数据集（除非 D4 翻牌）；不改 LiteLLM 模板与 alias。

---

## 7. 待用户拍板

| # | 决策 | 建议 |
|---|---|---|
| D1 | 主标尺 | `vllm bench serve`（本清单默认）；GuideLLM/AIPerf 留作后续评估 |
| D2 | sub-agent 侵入范围 | 今晚只跑 T0–T2 的只读部分（不占 9070 换配置）；T3–T6 次日后台跑 |
| D3 | SLA goodput 阈值 | 先用真实流量画像反推（`perfcheck day` / jcode 会话统计），本周内不定 |
| D4 | sharegpt/sonnet 真实数据集 | 暂不下载（默认全流量 127.0.0.1）；以 random/prefix_repetition/custom 覆盖 |
| D5 | B 档 agentic 回放是否进 V1 | 进——它是本链路主载荷，但排在 T1 之后 |

---

## 8. 引用

- 上游: vLLM issue #39963（长 ctx bench 客户端塌陷）/ PR #40050（read_bufsize 修复）/ issue #24684（dataset-name 默认漂移）；`vllm bench serve --help`（本机 0.21.0 实测）
- AIPerf metrics-reference（goodput/TTFT/ITL/per-user throughput）；InferenceX AgentX 方法论页；MLPerf Inference v6.1 套件表
- 本仓库: `docs/perfcheck-verification-framework.md` §7/§10、ADR-0002/0003/0004、`GLOSSARY.md`、`HANDOFF-9070-longcontext-tps-2026-10-13.md`、commit `9320192` `9d51d3d`
