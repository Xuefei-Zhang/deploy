# Coder390 (SGLang + DFlash2) 性能报告 —— 2026-10-14 graph-on 基线

> 服务: `sglang-coder390-mixed` @ 9070（Qwen3.8-27B-Coder390 NVFP4 W4A4-W8A8 + DFlash2 8 草稿 + decode CUDA graph max_bs=8）
> 测量窗口: 2026-10-14 11:30–14:20 · 引擎: SGLang v0.5.21 (`e00930c54`) · 单卡 RTX PRO 6000 Blackwell 96GB
> 口径: 两套尺子并行——**内部 probe**（轻客户端、只量热态 decode）与**社区尺子 `vllm bench serve`**（重客户端、端到端含 TTFT/prefill）。GLOSSARY §5.1 / ADR-0003：两个口径都要给，只给一个视为无效报告。
> 环境备注: 机上有两个 sinsoft/jiankao_infer 进程（pmon 实测 `sm=-` 不跑 kernel，用户确认无训练），bench 测量用显式策略覆盖（阈值 256→1024MiB）+ 证据入记录；门禁其余四闸全绿。

---

## 1. 总结论

| 指标（同工况） | graph 关（晨间基线） | **graph 开（本报告基线）** | 增益 |
|---|---:|---:|---:|
| solo warm（2K ctx × 120 tok） | 88.1 tok/s | **190.0 tok/s** | **+116%** |
| 并发 4 聚合（probe） | 224.6 | **490.7** | **+118%** |
| 每步耗时 | 38.6ms | **25.9ms** | 逼近发布方 19.4ms |
| 接受长度 | 3.40 | **4.92** | +45% |
| 目标线（1M token/12h = 23.15 tok/s 持续） | 已超 3.8× | **已超 8.2×** | — |

**decode CUDA graph（max_bs=8）是单一最大增益项**，且零质量损失（e2e 4/4 过）、零内存风险（捕获期 available 19.2→21G，看门狗未触发）。

## 2. 两套尺子的完整数据

### 2.1 内部 probe（轻客户端，热态 decode）

| 工况 | graph 关 | graph 开 |
|---|---:|---:|
| solo 2K ctx（warm_tok_s） | 88.1 | **190.0**（TTFT 0.62s） |
| solo 16.5K ctx | 47.8 | 未重测 |
| 并发 4 聚合 / 单流 | 224.6 / 63.0 | **490.7 / 163.9**（wall 0.98s/480 tok） |
| spec 接受长度 / 验收率 | 3.40 / 0.346 | **4.92 / 0.560** |

### 2.2 社区尺子 `vllm bench serve`（graph-on，random 2K in / 128 out）

| 并发 | 完成 | aggregate tok/s | per_req tok_s | TTFT p50/p99 (ms) | ITL p50 (ms) |
|---|---|---:|---:|---:|---:|
| c1 | 8/8 | 85.3 | 101.0 | 243 / 252 | 22.8 |
| c4 | 16/16 | 250.8 | 77.8 | 222 / 434 | 26.1 |
| c8 | 24/24 | **363.9** | 66.0 | 182 / 1103 | 30.7 |

**与 probe 的差异是口径不是矛盾**：bench 每请求含 2K prefill + 重客户端 + 128 短输出（TTFT 摊薄差），聚合数被 prefill 时间稀释；probe 只量首 token 后的热态 decode。二者一致性校验：bench ITL p50 22.8ms ↔ probe 4.92 tok/步 ÷ 190 tok/s = 25.9ms，互相印证。

### 2.3 发布方参照（同款卡、SGLang、32K ctx × 4K 输出）

| 并发 | 发布方总吞吐 | 发布方单请求 | 本机 probe 同并发 | 说明 |
|---|---:|---:|---:|---|
| C1 | 175.1 | 216.8 | 190.0（不同 ctx/长度） | 差 12%，工况更短 |
| C4 | 395.0 | 152.4 | 490.7 聚合 | 已超（probe 口径） |
| C8 | 627.9 | 132.4 | 363.9（bench 口径） | bench 口径偏低（见 §2.2） |

## 3. 三层提速机理（相互正交，可相乘）

1. **CUDA graph（本次 +116~118%）**：禁 graph 时每步要 CPU 逐个 launch ~百个 kernel（Python 开销，长上下文下随 ctx 线性涨）；graph 把整步固化成一次 launch。我们压到 max_bs=8（= max_running_requests），复刻不了 2026-08-27 的编译爆炸。
2. **DFlash2 投机解码（~2.8–4.9× 每步产出）**：草稿模型每步提 8 个候选 token，目标模型一次前向并行验证，留下 4.92 个（接受长度）。judge 它看接受长度，不是 MTP 的 α>0.8 阈值。
3. **并发摊薄（聚合 ≈ 线性）**：decode 是**显存带宽瓶颈**不是算力瓶颈——每步必须把 21.84GB 权重完整读一遍，batch=1 时这 21.84GB 只换来 1 个请求的 4.9 个 token；batch=4 时同样的权重读服务 4 个请求 → 每字节读取的有效产出 ×4。所以聚合吞吐随并发近线性涨，直到算力/KV 带宽/调度饱和（c8 时单流已从 164 降到 66，TTFT p99 爬到 1.1s，拐点将至；发布方 C16=1146 是更大 batch 的上限参照）。

## 4. 质量证据（graph-on）

profile 4 个 e2e 用例全过：basic-chat 0.4s / streaming 0.6s / **reasoning-convergence 2.3s（火车追击题解出 15/7 小时，思考后正常收敛）** / coding-basic 2.1s（`s[::-1]`）。投机解码不改目标模型输出分布（发布方明示），graph 是纯调度优化——两者都不动数值路径。

发布方量化分数（单卡 DFlash2）：GPQA 172/198、MMLU 442/500、LCB 88/100；同族静态 FP8 档 178/450/90。

## 5. 剩余空间与下一步

| 项 | 预期 | 风险 | 状态 |
|---|---|---|---|
| `--kv-cache-dtype fp8` | 长上下文容量翻倍 → 更高并发上限 | 低（旧 vLLM 生产用过 fp8 KV） | 待 A/B#4 |
| `max_running_requests 16` + graph bs 16 | 聚合向发布方 C16（1146）走 | 中（更多 graph 捕获） | 待 A/B#5 |
| prefill CUDA graph | 长 prompt TTFT（jcode 198K prefill ~40s） | **高**（8-27 事故路径） | 不做 |
| 1M 上下文（YaRN） | 追平旧 vLLM 部署 | 中（发布方只验到 100K） | 需专门长上下文评测 |
| MTP | 不测——与 DFlash2 互斥且每档并发都更慢（发布方数据） | — | 关闭 |

## 6. 记录与复现

- 原始数据: `reports/bench/bench-serve/coder390_graph_c{1,4,8}.json`（社区尺子）+ 本报告表格（probe）
- 复现命令: `perfcheck probe` / `perfcheck bench-serve --preset random_c4`
- 配置 SoT: `model-deploy/models/sglang-coder390-mixed-prod.yaml`（drift 门禁绿）
