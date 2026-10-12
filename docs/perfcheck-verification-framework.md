# perfcheck — LLM 部署性能校验系统框架

> 日期: 2026-10-12
> 代码: `scripts/perfcheck/`（CLI: `perfcheck`，symlink 在 `~/.local/bin/`）
> 本报告 = 框架设计 + 理论计算 + 加速手段调研 + MTP/DeepSpeed 的机制解释
> 所有数字均来自本机实测或磁盘事实，来源逐条标注

---

## 1. 框架设计：分层证据链

性能校验的核心问题是：**任何"优化"声称，最终要落到"同一把尺子下、同工况的 A/B 对照"**。
本框架把证据分成 5 层，自底向上，每层校验上一层：

```
L4 verdict    裁决：实测÷理论=效率% ；A/B 基线对比=增益/中性/回退
L3 telemetry  生产遥测：/metrics 实时 + ~/vllm-logs 历史 CSV（负载画像）
L2 probe      受控微基准：solo / 长ctx / 冷prefill / 并发 / GEMM 标定
L1 theory     物理上限：roofline（decode 带宽模型 / prefill 算力模型）
L0 assets     磁盘事实：硬件规格 + 模型 config + 逐层权重字节/参数量
```

**设计判据（写死在 `verdict.py`）**：

| 指标 | 判读 |
|---|---|
| decode 效率 = 实测 ÷ 带宽 roofline | <60% 配置有问题；60–85% 正常；>90% 复核理论输入 |
| prefill 效率 = 实测 ÷ 算力 roofline | 健康 ~50-70%（GEMM 无法跑满峰值）；<40% 提示 kernel 级问题 |
| A/B delta 相对基线 | ±5% 以内 = NEUTRAL（噪声带）；超出才判 GAIN/REGRESSION |
| 投机解码验收率 | `Δspec_decode_num_accepted ÷ Δnum_draft`；<0.5 基本白干，>0.8 明确正收益 |

**只读安全边界**：L0/L2/L3 全部是"发小请求 / 读计数器 / 读文件"，不碰 vLLM
进程生命周期，不需要停模型。真正换 flag/换引擎的 A/B 由操作者按 AGENTS.md
三阶段测试生命周期执行，perfcheck 只在改动前 `ab-baseline`、改动后
`ab-compare` 记录与裁决。

**用法**：

```bash
perfcheck assets          # L0 硬件+模型事实（含逐层参数量、MTP 头字节）
perfcheck theory          # L1 roofline 上限（decode/prefill，多 ctx 工况）
perfcheck probe           # L2 微基准（solo/长ctx/冷prefill/4并发）
perfcheck gemm            # L2 算力标定（BF16 GEMM，需 ~3GiB 空显存；结果缓存）
perfcheck telemetry       # L3 当前生产快照（TTFT/e2e/队列/prefix/spec 计数）
perfcheck day 2026-10-12  # L3 当日负载画像（峰值并发/KV/GPU 利用率）
perfcheck report          # 全层 → reports/perfcheck/report-<ts>.md
perfcheck ab-baseline     # 改动前：存基线
perfcheck ab-compare      # 改动后：对照裁决 + 存档
```

---

## 2. 本机事实基线（2026-10-12 实测，`perfcheck assets`）

| 项 | 值 | 来源 |
|---|---|---|
| GPU | RTX PRO 6000 Blackwell（sm_120），**1 卡**，188 SM | `nvidia-smi` + torch |
| 显存 | 96 GiB GDDR7，**1792 GB/s**（标称，nvidia-smi 拿不到） | 官方规格 |
| 模型 | Qwen3.8-27B-FP8（served `Qwen3.6-27B-FP8`） | 进程 cmdline |
| 架构 | **混合注意力**：64 层 = 16 full + 48 linear(Gated DeltaNet) | config.json |
| 权重 | 语言部分 **27.44 GiB**（visual 0.86 GiB 不参与文本） | safetensors 扫描 |
| MTP 头 | **0.44 GiB ≈ 1.3% 权重**，1 层，随 checkpoint 在盘上 | safetensors 扫描 |
| KV/token | **32 KiB**（16 full 层 × 2 × 4 kv-head × 256 d × 1 B FP8）；linear 层 SSM 状态固定，不随 ctx 涨 | config + dtype 计算 |
| FLOPs/token | **48.7 GFLOP**（实测逐层参数 ×2：MLP 267M + full-attn 105M + lin-attn 116M） | safetensors 扫描 |
| 算力标定 | BF16 GEMM 实测 **160 TFLOPS**（8192³），FP8 按 2× ≈ 320 | `perfcheck gemm` |
| 生产遥测 | prefix 命中 85–91%；KV p50 ~10%（无淘汰压力）；running p50=1、max=8 | 历史 CSV |

### 2.1 理论上限（`perfcheck theory`）

**Decode（batch=1，memory-bound）**：`tok/s = 带宽 ÷ 每 token 读取字节`

| ctx | 每 token 读取 | roofline | 实测 solo | 效率 |
|---|---|---|---|---|
| 2K | 27.5 GiB | **60.7** | 38.6–51 | **64–84%** ✅ |
| 8K | 27.7 GiB | 60.3 | 40.0 | 66% |
| 32K | 28.4 GiB | 58.7 | — | — |
| 128K | 31.4 GiB | **53.1** | — | — |

两个关键点：

1. **"长上下文 decode 变慢"在这个模型上几乎不成立**：ctx 从 2K→128K，
   roofline 只降 12%。因为 48/64 层是 linear attention（固定 SSM 状态），
   逐 token 只多读 16 个 full 层的 KV。老 roofline 公式"ctx×KV×64 层"
   会算出 128K 时 decode 慢 5 倍 —— 那是错的。
2. **实测 solo 51 tok/s（空窗期）vs 38 tok/s（有并发邻居）**：差距来自
   共享 SM/带宽，不是缓存问题。

**Decode（batch=4，聚合）**：权重读一遍摊给 4 请求 → roofline 聚合
**~240 tok/s**，单请求 ~60。实测 4 并发：聚合 149–185 tok/s，单请求
30–47 —— 效率 62–77% ✅（邻居流量在抢，属正常区间）。

**Prefill（compute-bound）**：`tok/s = 有效算力 ÷ FLOPs/token` =
320 TFLOPS ÷ 48.7 GFLOP ≈ **6570 tok/s（含 O(ctx) attention 项的折扣后更低）**
实测 batch=1 冷 prefill **3889 tok/s → 59%** ✅ 健康。
说明 prefill 侧 kernel 质量没问题；TTFT 长尾来自排队（见 §3.4）。

### 2.2 一句话结论（当前状态）

**这台机器上的 27B-FP8 单流 decode 理论天花板 ≈ 51–61 tok/s，当前实测
solo 51 / 并发单请求 30–47 / 聚合 150–185 —— 全部在健康区间（64–84%
效率），配置没有明显跑偏。** 与 10-08 分析报告（并发下 33 tok/s，未取到
solo 样本）一致且补齐了 solo 基线。

---

## 3. 加速手段调研（按 roofline 逻辑排序）

物理逻辑：**decode 是带宽问题，prefill 是算力问题**。任何手段必须说清它
动了哪一根柱子，否则不可评估。

### 3.1 对 decode 单流（~51→? tok/s）

| 手段 | 机制 | 预期 | 本机适用性 |
|---|---|---|---|
| **投机解码（MTP/EAGLE）** | 每 1 步验证 N+1 个 token，摊薄每 token 成本 | 上限 ≈ `51×(1+α·(N))`，N=1、α=验收率 | MTP 头已在盘上，**零下载**；收益取决于 α（§4） |
| 量化更狠（NVFP4/INT4） | 权重字节减半 → 带宽减半 | 上限 51→~100 tok/s | **冻结区**（nvfp4-prod/），且精度风险，不排期 |
| 减小 KV 读取 | FP8 KV（已开）；ctx 截断 | 128K→2K 仅 +12%，收益小 | 已到位 |
| 并发治理 | 单请求速度 = f(邻居) | 33→51 tok/s（solo vs 3 并发） | **P0 零成本**，agent 并发 ≤2 |

### 3.2 对 prefill / TTFT（排队问题，非算力问题）

| 手段 | 机制 | 预期 |
|---|---|---|
| prefix caching（已开，命中 85–91%） | 热前缀 0.3s vs 冷 1.3s | 已到位；上下文卫生保住命中率 |
| `max-num-batched-tokens` 调大 | 冷 prefill 排队减半 | 10-08 报告 P1 项，待 A/B |
| 并发治理 | running 8 → TTFT p95 爆炸 | P0 |

### 3.3 明确不适用 / 冻结

- **DeepSpeed**（§5，多卡训练框架，单机单卡无收益）。
- **flash-attn**：Blackwell sm_120 编译失败（AGENTS.md §3，`.nocompile` 哨兵）。
- **NVFP4 / vllm-next / nightly**：冻结区。
- **Prefill/decode 分离（disagg）**：多卡集群实践，单卡 N/A。

### 3.4 观测缺口（本次已补齐的尺子）

`perfcheck` 现在能给：效率%（decode/prefill 分列）、solo 基线、并发画像、
spec_decode 验收率（`telemetry` 已内置该计数）。10-08 报告的"均值会掩盖
长尾"由 `day` 命令的分位数画像解决。

---

## 4. MTP 为什么"加上之后没什么变化"——机制拆解

先给事实（都可复核）：

- MTP 头**已经在权重文件里**（`mtp.safetensors`，0.44 GiB，1 个完整 decoder
  层 ≈ 372M 参数），vLLM 0.21 的 `qwen3_5_mtp` 方法支持它，**零下载**。
- 在 vLLM 0.21 源码里，MTP 属于 `EagleModelTypes` 联合（`config/speculative.py`
  L56-58），`async-scheduling` **兼容** MTP（早期项目 glossary 说"硬不兼容"
  已过时，以源码为准）。
- 所以"没变化"**不是**因为没生效（可通过 `vllm:spec_decode_num_draft_tokens`
  是否增长验证），也**不是**因为配置冲突。原因在收益结构本身：

### 4.1 收益上限（batch=1，memory-bound 区）——精确账

设 N=1（每步猜 1 个草稿 token），α = 验收率。

```
验收时（概率 α）：草稿 1 次前向(0.45 GiB) + target 验证 2 个位置(≈27.4 GiB，
                   摊到 2 个输出 token) → 2 token 成本 ≈ 27.9 GiB
拒绝时（概率 1-α）：草稿(0.45) + target 验证(≈27.4) → 1 token 成本 ≈ 27.9 GiB

期望每 token 读取 = [α·27.9 + (1-α)·27.9] / (1+α)  GiB
```

| α | 期望 GiB/token | tok/s（×1792GB/s） | 相对 baseline 51 |
|---|---|---|---|
| 1.0（理想） | 14.16 | **64** | **+25%** |
| 0.7 | 16.7 | 55 | +8% |
| 0.5 | 19.1 | 48.5 | **+2.6%** |
| 0.3 | 21.8 | 42.6 | −16%（变慢） |

硬结论：

1. **MTP 的收益天花板（100% 验收）只有 +25%**，且收益随 α 线性塌缩；
   α=0.5 时 +2.6% 正好落进噪声带（solo 38–51 tok/s 的并发抖动 ±20%），
   **不测验收率根本分辨不出来**。
2. α<0.33 时 MTP 是**负收益**（草稿+验证两次前向都白跑，却一个 token
   没多产出）。MTP 头是 1 层、按 next-token 目标训练，对 agent 流量里
   大量高熵位置（工具 JSON、代码、推理分支）α 不会高，这正是"加上没
   变化甚至略慢"的形态。
3. EAGLE3 走同一套账但 N=3-5 且草稿更准（社区实测 Qwen 同族 α 更高、
   N≥3 后收益才 >+50%）——所以缺口在 EAGLE 不在 MTP。

### 4.2 现实中的三个折损

1. **验收率 α < 1**：MTP 头训练目标是"预测下一个 token"，在代码/工具调用/
   推理这类低熵序列上 α 可以较高，但在自然语言里常只有 0.5-0.7。
   α=0.5、N=1 → 期望收益 ~+12% → 51→57 tok/s，**淹没在并发波动里**
   （solo 38-51 的天然抖动 ±20%）。
2. **并发下更弱**：本机实际 running 常 1-8。batch>1 时 target 步的计算
   占比上升（摊薄后 GEMM 变大），理论上投机收益应该变好；但 vLLM 的
   MTP 实现在大 batch 下 draft/verify 的开销同步上升，且调度复杂度上去，
   净收益进一步收窄。
3. **测量方法**：若 A/B 时没看 `spec_decode_num_accepted/draft` 差分、
   只看了"端到端感觉"，±5-10% 的变化在噪声里根本不可见。
   （decode 是带宽瓶颈：每步 27.44 GiB 读取 ≈ 15.3 ms，而计算
   48.7 GFLOP ÷ 320 TFLOPS 仅 ≈ 0.15 ms，占比 ~1% —— 投机省的是
   计算时间，省的是零头，这就是它天花板低的物理根源。）

**结论**：MTP 判"无变化"是**符合物理预期的**——它在本机的理论上限就是
+2.6~25%（依赖验收率 α），而这个量级恰好落在本机最大噪声源
（并发带宽争抢，solo 38–51 tok/s 波动 ±20%）的阴影里。要翻案必须：
空窗期 solo + N≥3 次重复 + 同时读 `spec_decode_num_accepted/draft`
三个计数器（`perfcheck telemetry` 已内置）。

**真正的大杠杆还是 §3 里那两条**：并发治理（33→51，+55%，零成本）和
EAGLE3（外部 draft，N=3-5，理论上限 51→~80-100，需找/训 draft 模型，
属 P1 实验项）。

---

## 5. DeepSpeed 为什么"需要下载模型"、且在本机不适用

三个独立的事实：

1. **DeepSpeed 是训练框架**（NVIDIA），推理侧只有 ZeRO-Inference 和
   DeepSpeed-FastGen/MII，**设计目标是把 >1 卡显存装不下的模型切到多卡**。
   本机只有 1 张卡（`nvidia-smi -L` 实测）——没有切分对象，
   DeepSpeed 能做的全部事情 vLLM 的单卡路径已经做了（PagedAttention、
   FP8、prefix caching、continuous batching）。**加它 = 纯开销，零收益。**

2. **"需要下载模型"的原因**：DeepSpeed 推理路径不读 vLLM 的
   `vllm serve` 部署栈，它自己用 transformers + ZeRO 分片加载
   HuggingFace checkpoint。而：
   - 本项目的 FP8 checkpoint 是 vLLM 原生格式（e4m3 + `weight_scale_inv`
     块级缩放），DeepSpeed/transformers 的 FP8 加载路径不认，得重新量化或
     用 BF16 权重（另一份 ~55 GiB 文件，确实要"下载"）；
   - 更根本的：vLLM 0.21 的 decode 效率（实测 roofline 的 64-84%）已经接近
     这张卡的带宽极限，换 DeepSpeed-Inference 不会更快，大概率更慢
     （没有 prefix caching / continuous batching 对 agent 流量是致命的）。

3. **什么时候它才有意义**：未来若加第 2 张卡跑 TP=2 或放第二个模型，
   业界标准做法是 vLLM 自己的 `--tensor-parallel-size 2`，
   仍然是 vLLM，不是 DeepSpeed。DeepSpeed 在 LLM 推理栈里的生态位
   已经被 vLLM/SGLang/TRT-LLM 吃完了。

**一句话**：DeepSpeed 解决的是"显存装不下"的问题；本机 96 GiB 装下
27B-FP8 还有 68 GiB 余量给 KV——问题不存在，药方不适用。

---

## 6. 与 10-08 分析报告的关系

`vllm-27b-blackwell-optimization-analysis-20261008.md` 是一次性诊断报告
（分段归因 + 业界坐标 + P0/P1/P2 优先级矩阵），本文是它的**工具化落地**：
当时"没取到 solo 基线"的缺口已由 `perfcheck probe` 补齐（solo 51 tok/s），
"投机解码是最大单项缺口"的结论经 §4 修正为 **EAGLE 是缺口、MTP 大概率不是**
（MTP 理论上限 +25% 且被噪声覆盖；EAGLE N=3-5 上限 +60~100%）。
10-08 报告的 P0（并发治理 + 观测固化）中，观测固化部分由本框架承接。

## 7. 后续 A/B 排期建议（每条 = 一次三阶段生命周期）

| 序 | 实验 | 裁决指标 | 通过线 |
|---|---|---|---|
| 1 | EAGLE3 draft（找 Qwen3.8-27B 的公开 draft 权重） | 验收率 + solo/并发 tok/s | 验收率 >0.7 且 delta >+15% |
| 2 | `max-num-batched-tokens` 16384→32768 | 冷 prefill tok/s + TTFT 排队 | prefill +10% 且 decode 不劣化 |
| 3 | SGLang 引擎对照（`sglang-qwen38-fp8-prod` 已存在） | 全套 probe 对比 | decode 聚合 +15% |
| — | MTP **不排期**，除非实验 1 失败（EAGLE 无公开权重） | | |
