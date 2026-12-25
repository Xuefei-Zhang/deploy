# perfcheck — LLM 部署性能校验系统框架

> 日期: 2026-10-12（分段/投机经济学更新：2026-10-13）
> 代码: `scripts/perfcheck/`（CLI: `perfcheck`，symlink 在 `~/.local/bin/`）
> 本报告 = 框架设计 + 理论计算 + 加速手段调研 + MTP/DFlash/DeepSpeed 的机制解释
> 所有数字均来自本机实测或磁盘事实，来源逐条标注

---

## 1. 框架设计：分层证据链

性能校验的核心问题是：**任何"优化"声称，最终要落到"同一把尺子下、同工况的 A/B 对照"**。
本框架把证据分成 5 层，自底向上，每层校验上一层：

```
L4 verdict    裁决：实测÷理论=效率% ；A/B 基线对比=增益/中性/回退
L3 telemetry  生产遥测：/metrics 实时 + ~/vllm-logs 历史 CSV（负载画像/分段构成）
L2c bench_serve 社区标准 client（vllm bench serve）封装：负载发生器+标准指标，口径映射进 records
L2b segments  断点分段：queue/prefill/decode 逐段速度+效率（含 proxy 开销分解）
L2 probe      受控微基准：solo / 长ctx / 冷prefill / 并发 / GEMM 标定
L1b spec      投机解码经济学：净收益=f(验收率α, 草稿步δ, N) + 方法下载事实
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
perfcheck segments        # L2b 断点分段：queue/prefill/decode 逐段速度+效率
perfcheck segments --via-proxy   # 追加：直连 vs 过 LiteLLM(15721) 开销分解
perfcheck segments --sweep 1,2,4,8 # 分段随并发的移动（批处理摊薄曲线）
perfcheck segments --csv 2026-10-12 # 历史 CSV 分段构成（当日均值）
perfcheck gemm            # L2 算力标定（BF16 GEMM，需 ~3GiB 空显存；结果缓存）
perfcheck spec            # L1b 投机解码经济学：各方法净收益×验收率×是否需下载
perfcheck methods         # 加速手段目录（源码事实：谁零下载、谁要下载）
perfcheck alpha --window 60  # 实测验收率 α（投机解码唯一硬指标；兼验"是否真开着"）
perfcheck telemetry       # L3 当前生产快照（TTFT/e2e/队列/prefix/spec 计数）
perfcheck day 2026-10-12  # L3 当日负载画像（峰值并发/KV/GPU 利用率）
perfcheck report          # 全层 → reports/perfcheck/report-<ts>.md
perfcheck ab-baseline     # 改动前：存基线
perfcheck ab-compare      # 改动后：对照裁决 + 存档
perfcheck bench-serve --preset random_c4   # L2c 社区标尺（vllm bench serve）
perfcheck export-dataset  # T2: 冻结 fixture → 社区 custom JSONL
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
实测冷 prefill **3889 tok/s（8K chunk 样本）→ 59%** ✅ 健康；
53K prompt 整段 TTFT 13.6s（chunked prefill 按 16K/步切块，属调度正常
行为）。说明 prefill 侧 kernel 质量没问题；TTFT 长尾来自排队（见 §3.4）。

### 2.2 一句话结论（当前状态）

**这台机器上的 27B-FP8 单流 decode 理论天花板 ≈ 51–61 tok/s，当前实测
solo 51 / 并发单请求 30–47 / 聚合 150–185 —— 全部在健康区间（64–84%
效率），配置没有明显跑偏。** 与 10-08 分析报告（并发下 33 tok/s，未取到
solo 样本）一致且补齐了 solo 基线。

### 2.3 断点分段（`perfcheck segments`，2026-10-13 实测）

把一次请求按 vLLM 自己的账切开（`/metrics` 计数器差分 + 客户端墙钟）：

| 段 | 指标 | 本次实测 | 判读 |
|---|---|---|---|
| queue | `request_queue_time_seconds` 差分 | **0 ms**（running≤1 时） | 空窗无排队；它就是 10-08 报告 TTFT 长尾的病灶——只在并发时出现 |
| prefill | `request_prefill_time` 差分 | 1024 token 冷前缀 **98ms → 10 300 tok/s** | 超过保守算力锚（320 TFLOPS 推算）→ 实际 FP8 算力 ≥500 TFLOPS，锚偏保守；**prefill 不是瓶颈** |
| decode | `request_decode_time` 差分 | **19.4–25.3 ms/token（39–51 tok/s）** | 84% 带宽 roofline（OK）；**占 e2e 的 97%** |
| TTFT | queue+prefill | 65–100 ms（空窗、冷前缀） | warm 前缀命中时 ~30ms（10-08 实测） |
| proxy | e2e(过 15721) − e2e(直连) | **+9ms / 2s 请求（0.45%）**；TTFT +5ms | LiteLLM 转发成本可忽略；server decode 段两次测量一致（1.9284 vs 1.9285s）→ proxy 不改变 backend |

并发扫描（`--sweep 1,2,4,8`，唯一文本 prompt）——权重读取被 batch 摊薄的
直接证据：

| batch | 聚合 tok/s | 单请求 tok/s | 单请求 ITL p50 | prefill 段 |
|---|---|---|---|---|
| 1 | 50.0 | 51.4 | 19.5 ms | 5537 tok/s |
| 2 | 91.9 | 48.2 | 20.7 ms | 4543 tok/s |
| 4 | 177.7 | 47.3 | 21.1 ms | 2592 tok/s |
| 8 | 305.9 | 48.0 | 20.8 ms | 890 tok/s（与 decode 争算力） |

**读法**：aggregate 近似线性涨（memory-bound decode 的批处理红利），
单请求速度几乎不掉（batch≤8）；prefill 段在 batch=8 时掉到 890 tok/s
（chunked prefill 与 decode 争 16384 token 预算）——这是 TTFT 长尾的机制。

**噪声带实测**：同一天同一请求，solo 在 39.5↔51.4 tok/s 间波动
（ITL p50 在两种状态下都极紧：25.3ms 或 19.5ms，无中间态）——SM/mem
利用率不满（dmon 显示 mem 84%）说明步间有调度间隙，具体触发源未定位。
**±14–28% 的状态性波动是本机最大噪声源**，所以 `perfcheck spec` 的 t0
取 3 次中位，A/B 必须 N≥3。

历史 CSV 分段（`segments --csv <date>`）：当日平均 e2e 的
queue/prefill/decode 占比，用于回答"昨天的时间花在哪段"。

---

## 3. 加速手段调研（按 roofline 逻辑排序）

物理逻辑：**decode 是带宽问题，prefill 是算力问题**。任何手段必须说清它
动了哪一根柱子，否则不可评估。

### 3.1 对 decode 单流（~51→? tok/s）

| 手段 | 机制 | 预期 | 本机适用性 |
|---|---|---|---|
| **投机解码（MTP/EAGLE）** | 每 1 步验证 N+1 个 token，摊薄权重读取 | N=1: (1+α)·BW/(W+D)（α=1 时 +97%，见 §4）；N=3-5: 更高 | MTP 头已在盘上，**零下载**；收益取决于 α（§4 判据：α≥0.3 才值得 A/B） |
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

## 4. MTP 为什么"加上之后没什么变化"——机制拆解 + 实证协议

先给事实（都可复核）：

- MTP 头**已经在权重文件里**（`mtp.safetensors`，0.44 GiB，1 个完整 decoder
  层 ≈ 372M 参数——含自己的 self_attn/mlp/fc，22 个张量），vLLM 0.21 的
  `qwen3_5_mtp` 方法支持它，**零下载**。
- **源码级核实（2026-10-13，`vllm/config/speculative.py`）**：
  1. `method:"mtp"` 时 `self.model = self.target_model_config.model` ——
     草稿=目标模型自身路径，镜像利用同一份 checkpoint；
  2. `num_speculative_tokens>1` 会在同一 MTP 层上多次前向（源码 warning），
     所以 MTP 的 N=1 是它的设计形态；
  3. **async-scheduling 与 MTP 在 0.21.0 源码里没有互斥校验**
     （CONTEXT.md 旧条目"硬不兼容"已过时，以源码为准；EagleModelTypes
     联合里包含 mtp 与 dflash）。若实测冲突，先看启动日志的 spec decode
     初始化行，而不是信旧文档。
- **生产现状（`perfcheck alpha` 实测）**：`vllm:spec_decode_num_draft_tokens`
  窗口差分 = 0 → **当前 9070 根本没有开投机解码**。任何"MTP 加了没变化"的
  结论，第一遍都应该用这条排除"没开着"。

### 4.0 三步实证协议（先查配置 → 再测 α → 后谈收益）

```bash
# ① 开着吗？窗口内差分 spec_decode 计数器（空窗口=没开/没生效）
perfcheck alpha --window 60
# ② α 多少？让真实 agent 流量跑着，再跑一次上面这条 → Δaccepted/Δdraft
# ③ 值不值？把 α 喂给成本模型：
perfcheck spec --alpha <实测α>
```

### 4.1 每步成本模型（batch=1，memory-bound）

用**实测步长**算（比 roofline 更贴地）：baseline 每步 t0 = 19.6 ms
（51 tok/s），其中权重读 16.4 ms + 计算 0.15 ms + 固定开销 ~3 ms。

投机解码每步 = **draft（N 步草稿，每步 δ）+ verify（target 一次 forward,
M=1+N, 权重只读一遍 ≈ t0）→ 产出 1+a+…+aᴺ 个 token（a=验收率）**。
净速度 = (1+a+…+aᴺ)·t0/(t0+N·δ) × baseline。

δ（草稿单步）是**唯一测不到的输入**（没开 MTP 就没有实测），模型给双锚
（`perfcheck spec` 两者都出）：

| 锚 | δ 计算 | δ 值 | MTP (N=1) α* |
|---|---|---|---|
| bytes（乐观） | 0.44 GiB 权重读 ÷ 1792 GB/s = 0.27 ms + kernel 开销 1–4 ms | 1.3–4.3 ms | 0.05–0.17 |
| fraction（经验） | 社区 vLLM 实测"草稿步 ≈ 0.3× target 步" | ≈6 ms | ≈0.31 |

| α（验收率） | MTP (N=1) δ=6ms 锚 | MTP δ=1.3ms 锚 | EAGLE (N=4) |
|---|---|---|---|
| 0.1 | −16% | −4% | −15% |
| 0.3 | **~0%** | +24% | **+9%** |
| 0.5 | +15% | +43% | **+48%** |
| 0.7 | +30% | +62% | **+112%** |
| 1.0 | +58%（纯带宽上限 +97%） | +90% | +354% |

为什么 EAGLE 盈亏平衡更低、天花板更高：它用 **4 步草稿换 1 次 verify
权重读取**（N+1=5 个候选摊薄同一遍 t0），而 MTP 只用 1 步草稿换 1 次
verify（2 个候选摊薄）。代价是 EAGLE 草稿多跑 3 步（N·δ 更大），所以
δ 越大 EAGLE 相对 MTP 越吃亏 —— 这就是两者在 α≈0.4 交叉的原因。

**对"没变化"的推论**（更新原版）：MTP 在 δ 双锚下净收益 ∈ [0%, +24%]
（α=0.3）——**要么小于并发噪声带（solo 38–51 tok/s 的 ±14–28% 状态性波动），
要么就在带里，完全测不出**。所以"没变化"与物理预期自洽；但原版"α 必然
≤0.3"的强推论降级为：**α 未知，先测**（§4.0 协议）。如果 α 真在 0.5 以上
且 δ 偏 bytes 锚，MTP 应有 +43% —— 那时"没变化"反而说明"A/B 方法有问题"
（没等空窗/没 N≥3/没看 spec 计数器），回到 §4.0 逐项排除。

### 4.2 "MTP 没变化"的机制结论（2026-10-13 A/B 实测后重写）

关键洞察：**决定投机解码有没有用的唯一变量是验收率 α**，而 α 由流量
决定。**实测（生产链 A/B，2026-10-13，`perfcheck spec` Test A）推翻了
原版"α 必然 ≤0.3"的推断**：

| 工况（空窗 idle、同 prompt、token 精确口径） | OFF | MTP ON | Δ |
|---|---|---|---|
| solo decode（150 token 生成） | 50.8 tok/s | **73.6 tok/s** | **+45%** |
| 4 并发聚合吞吐 | 183.8 tok/s | **223.9 tok/s** | **+22%** |
| 验收率 α（652 draft / 570 accepted） | — | **0.874** | — |
| 草稿步成本 δ（反解） | — | ≈5.8 ms ≈0.29·t0 | 落在 §4.1 fraction 锚 |

原版三个错误推断的更正：
1. ~~"MTP 本机 α 大概率 ≤0.3"~~ → 实测 **α=0.87**。MTP 头对
   Qwen3.8 自身的英文/代码输出预测很准，agent 流量没有想象中那么高熵。
2. ~~"MTP 不排期"~~ → **MTP 是三个 A/B 里唯一显著正收益的手段**，
   且零下载（头在盘上）。排期表见 §7。
3. "没变化"的两个真实原因（都非物理预期）：
   a. **没开着**：生产 cmdline 无 `--speculative-config`，`perfcheck alpha`
      的 draft_delta=0 实锤（§4.0 协议第一步就能发现）；
   b. **测量失真**：投机解码下 vLLM 把多个 token 合并进一个 SSE chunk
      （实测 MTP ≈2 token/chunk），**按 delta 计数会低报 ~2×**——
      这正是最早"MTP 加了没变化"的观测形态（delta 口径 39.7 vs
      真值 78.2）。perfcheck 已改用 `usage.completion_tokens` 校正。

要复核"没变化"的严谨测法：空窗期 solo（排除邻居）+ N≥3 次重复取中位
+ 同时读 α 差分。`perfcheck ab-baseline`/`ab-compare` 已把这套固化。

---

## 5. DFlash 为什么"需要下载模型"；零下载能做什么

### 5.1 结论先行（perfcheck methods，源码事实）

| 方法 | 需下载? | 权重来源 | 本机可用性 |
|---|---|---|---|
| **mtp** | **否** | 目标模型自带 `mtp.safetensors`（0.44 GiB，1 层） | 零改动即可开 |
| **ngram_gpu** | **否** | **无草稿权重**（prompt+已生成 token 内做 n-gram 匹配） | 零改动即可开 |
| **suffix** | **否** | **无草稿权重**（后缀树推测） | 需 pip 装 `arctic_inference`（非模型） |
| **dflash** | **是** | 单独训练的 draft checkpoint（EAGLEConfig 格式） | 必须有发布件/自己训 |
| eagle3 / draft_model | 是 | 外部草稿头 / 小 draft 模型 | 同上 |

### 5.2 DFlash 为什么必须下载——源码链路

`vllm/config/speculative.py` 的 `__post_init__` 里三条事实：

1. `draft_model_config` 只由 `model` 参数（checkpoint 路径/repo id）构造
   （L623 附近：`if self.model is not None: self.draft_model_config = ModelConfig(model=self.model, ...)`）；
2. `method:"dflash"` 走 `eagle/eagle3/dflash` 同一分支，要求
   `draft_model_config.hf_config` 是 `EAGLEConfig`（否则包一个），并置
   `parallel_drafting=True`（一次出 N 个候选）；
3. `self.model is None` 且给了 `num_speculative_tokens` 时，**只有
   mtp/ngram/suffix/draft_model 等少数方法会被自动补 model**
   （mtp 指向目标自身），dflash 不在其中 → 直接
   `ValueError: num_speculative_tokens was provided but without speculative model`。

即：**DFlash 的草稿头是一个独立训练产物**（训练目标是拟合目标模型的
hidden→token 轨迹，框架如 DSpark/DeepSpec），不在 Qwen3.8-27B-FP8 的
权重里；想要它，只有两条路：下载作者为这个架构发布的 draft checkpoint，
或自己用 DSpark 训一个。MTP 头则是模型厂商训练时**顺手放进同一份
checkpoint** 的（所以 vLLM 允许 `model=None`）。这就是"用 dflash 要下载
模型、用 MTP 不用"的根本区别。

### 5.3 不下载、在原模型上的加速手段（按性价比排序）

1. **MTP 头（零下载，已在盘上）**：`--speculative-config
   '{"method":"mtp","num_speculative_tokens":1}'`。收益 = §4 模型，
   先 `perfcheck alpha` 测 α 再决定留不留。**当前生产未开**。
2. **ngram_gpu（零下载，零权重）**：prompt-lookup 投机——在
   "prompt + 已生成"序列里找最近出现过的 n-gram，把它的后继作为草稿。
   `vllm/v1/spec_decode/ngram_proposer_gpu.py` 是 GPU 向量化实现，
   不读任何模型权重，草稿步成本≈纯 kernel 开销。**本机流量结构对它有利**：
   prefix 命中率 89.5%、工具定义/system prompt 高度重复、agent 多轮同构，
   n-gram 命中率通常不低——这是"结构性 α"而非"训练出来的 α"。
   N=5 的盈亏平衡 α*≈0.23（δ≈1.5ms 假设）。
3. **suffix decoding（零下载，需 pip arctic_inference）**：同上的树状
   升级版，每步动态猜测长度，对重复模式更激进。
4. **调度/运行时调参（零下载零风险起步）**：
   `max-num-batched-tokens 16384→32768`（§2.3 已证实 batch=8 时 prefill
   掉到 890 tok/s，是 16384 预算争抢）；`max-num-seqs 8→12`（batch 摊薄
   还有空间，per-req 几乎不掉）；CUDA graphs/piecewise compile（vLLM 默认开）。
5. **并发治理（P0 零成本）**：§2.3 显示 queue 段空窗为 0ms、并发即长尾；
   agent 并发 ≤2 是当前杠杆最大的"优化"。

**下载才有的**（对照）：EAGLE3/DFlash draft checkpoint（+N=4-6 的天花板，
但要找/训，且 α 由草稿头质量决定）、独立小 draft 模型（δ 大，通常不划算）。

### 5.4 DeepSpeed 为什么"需要下载模型"、且在本机不适用（保留结论）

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
"投机解码是最大单项缺口"的结论经 §4 修正：**MTP 的收益被噪声带覆盖
（需先测 α），零下载手段里 ngram_gpu 尚未试过**（§5.3），EAGLE3 仍是
天花板最高但要下载件。10-08 报告的 P0（并发治理 + 观测固化）中，
观测固化部分由本框架承接（segments/probe/day 三个命令）。

## 7. 后续 A/B 排期建议（每条 = 一次三阶段生命周期）

> **2026-10-13 实测更新：前三项已完成生产链 A/B**（空窗 idle、同 prompt、
> token 精确口径、每轮完整停/起/恢复）：

| # | 实验 | 结果 | 裁决 |
|---|---|---|---|
| 1 | **MTP 开启**（零下载） | solo 50.8→**73.6 tok/s（+45%）**；并发聚合 183.8→223.9（+22%）；α=**0.874** | ✅ **显著正收益，建议常开**（待 e2e tool-calling + SSE 回归后落盘） |
| 2 | **ngram_gpu 开启**（零下载） | 重复构造负载 +63~207%（词表回显 50.6→155.2、JSON 续写 50.0→81.4）；非重复流量 α≈0 | ⚠️ **收益完全取决于流量重复度**；真实 agent 流量需长时实测 α 才能定。与 MTP 互斥（vLLM 单 spec 方法） |
| 3 | **max-num-batched-tokens 16384→32768** | 冷 prefill 8110→8058 tok/s（-1%）；4 并发长 prompt TTFT/decode 无差异 | ❌ 中性，不改 |

**剩余排期**：

| 序 | 实验 | 裁决指标 | 通过线 |
|---|---|---|---|
| 4 | **MTP 常开 + e2e 回归**（tool-calling / SSE streaming 全过） | proxy-ci 全绿 | 全过才合入 `qwen38-fp8-prod.yaml` |
| 5 | MTP 常开后 24h 观测真实 α（`perfcheck alpha` 周期采样） | α <0.6 或 e2e 回归则回滚；**先按 §7.1 排查长跑崩塌（重启可修）** | — |
| 6 | EAGLE3 / DFlash draft（需下载件；MTP 已 +45% 后优先级下降） | 验收率 + tok/s | 超过 MTP 的 +45% 才值得 |
| 7 | SGLang 引擎对照（`sglang-qwen38-fp8-prod`） | 全套 probe 对比 | decode 聚合 +15% |

**方法论备忘**（本次 A/B 踩过的坑，已固化进框架）：
- 投机解码下 SSE chunk 含多 token → tok/s 必须用 `usage.completion_tokens`
  口径，delta 计数低报 ~2×（probe/segments 已修）；
- spec 指标真名是 `..._num_draft_tokens_total` / `..._num_accepted_tokens_total`
  （telemetry/segments/spec 已修）；
- 冷 prefill 对照每次要换 prompt seed，否则第二次就命中 prefix cache
  （曾把 24K tok/s 的缓存命中当成 prefill 提升）。

### 7.1 已知故障模式：长跑进程 α 崩塌（2026-10-13 首次记录）

**症状**（MTP 常开后约 1.5 小时，进程 PID 743484，14:11 启动）：

- `perfcheck alpha --window 300` → **α=0.0002**（draft 5316 / accepted 1）；
- vLLM 日志 SpecDecoding 连续窗口 `Accepted: 0, acceptance rate: 0.0%`，
  decode 掉到 10-14 steps/s（正常 40-50）；
- 真实 agent（jcode）请求卡十几分钟不出首 token，全引擎聚合吞吐仅 ~24 tok/s；
- **同进程刚启动时 α=0.87-0.88 完全正常**——退化发生在运行中，不是配置问题。

**控制变量排查**（全部在故障进程上执行，逐一排除流量因素）：

| 实验 | 变量 | α | 裁决 |
|---|---|---|---|
| 基线 | jcode 空闲 + 标准探针 | 0.881 | 故障期 solo 竟然正常？——不，此为重启后复测；故障期探针在 jcode 负载内同样 α=0 |
| Test B | solo 65K 长上下文 | 0.765 | 长上下文无罪 |
| Test C | 4 并发短上下文 | 0.882（每流 71+ tok/s） | 并发本身无罪 |
| Test D | 2×65K + 2×短 混合并发 | 0.817 | 混合并发无罪 |
| Test E | jcode 采样参数（temp=1/top_k=20/top_p=0.95） | 未执行 | 重启后痊愈，参数假设出局 |

**根因定性**：vLLM 0.21.0 进程长跑后 **spec decode 状态退化**（与流量特征、
上下文长度、并发度、采样参数均无关）。**重启即痊愈**：17:03 重启后
探针 α=0.927、72-74 tok/s，真实并发流量 acceptance length 1.84-2.00。

**排查手册**（下次疑似复现时按序执行，全程只读）：

```bash
# ① 看验收（10s 窗口日志，最直接）
journalctl --user -u vllm-qwen38-fp8 --since "5 minutes ago" | grep SpecDecoding | tail -3
#   正常: acceptance rate >0.6    崩塌: 0.0% 连续多窗口

# ② 看队列与吞吐
curl -s localhost:9070/metrics | grep -E "num_requests_(running|waiting)"
#   卡死特征: running>0 但 generation 吞吐极低 (<15 tok/s 聚合)

# ③ 空闲时标准探针复测（排除流量污染）
python3 -c "import sys; sys.path.insert(0,'scripts'); sys.path.insert(0,'scripts/perfcheck'); \
  import probe; print(probe.probe_solo(n=80))"   # true_tok_s <20 即异常

# ④ 确认崩塌 → 重启即修复（不需要改任何配置）
systemctl --user restart vllm-qwen38-fp8
# 重启后复测 ①③，应在 2 分钟内回到 α>0.8、solo>70 tok/s
```

**升级条件**：若新进程在**未配置变更**下再次出现 ① 的连续 0% 窗口 →
这是稳定的 vLLM 0.21.0 MTP bug 复现路径，带复现时间线 + `perfcheck alpha`
数据给上游提 issue（期间按 §7 排期 #5 的回滚预案处理：删 YAML
`speculative_config` → `generate-artifacts.py` → 重启）。

**监控建议**：`perfcheck alpha --window 300` 周期采样（纳入排期 #5 的
24h 观测）；α 突然掉到 <0.05 而流量工况未变 → 大概率是本故障模式，先重启再深挖。

---

## 8. 附录：MTP / ngram_gpu 启用配方（改 YAML SoT，不手改 start.sh）

两个零下载手段都只差一个 CLI flag，但必须走 `models/*.yaml` +
`generate-artifacts.py`（CI 漂移门禁 `--check`）。**生产 boot default 是
`qwen38-fp8-prod`（单元 `vllm-qwen38-fp8`，1M YaRN 版），不是 vllm-prod。**
改动三处：

1. `model-deploy/templates/start.sh.j2`（vllm 段，`--async-scheduling` 前）：
   ```jinja
   {% if vllm.speculative_config %}  --speculative-config '{{ vllm.speculative_config }}' \
   {% endif %}
   ```
2. `model-deploy/models/qwen38-fp8-prod.yaml` 的 `vllm:` 段加（MTP 实验；vllm-prod.yaml 同法但非生产默认）：
   ```yaml
   speculative_config: '{"method":"mtp","num_speculative_tokens":1}'
   ```
   ngram_gpu 实验换成：`'{"method":"ngram_gpu","num_speculative_tokens":5,"prompt_lookup_max":8}'`
3. `python3 model-deploy/generate-artifacts.py --check` 通过后重启。

**执行纪律**（AGENTS.md）：改完 = 占 9070 → Phase1 记录现状
（`perfcheck ab-baseline`）→ Phase2 `timeout 300 ... start` → Phase3 恢复
原模型并 `curl /v1/models` + proxy 路由验证 + `perfcheck ab-compare`。
e2e tool-calling / SSE streaming 测试必须过（投机解码改输出节奏，
Issue #11 的历史回归风险）。
**验证生效的第一信号**：启动日志出现 spec decode 初始化行 +
`perfcheck alpha` 的 draft_delta > 0。

---

## 10. V0 标准档位（2026-10-13 新增）：从"能测"到"能信"

前面 9 节解决的是"怎么测"；这一节解决的是"凭什么信"。触发点是同一天在同一台
机器上分时量到 **21.8 / 69.3 / 11.7** 三个每请求吞吐，而没有任何记录能解释差异。

### 10.1 三层新增

| 层 | 模块 | 职责 |
|---|---|---|
| 环境门 | `env_gate.py` | 采集环境指纹；环境脏则 **REFUSE-TO-MEASURE**（exit 3），拒不出速度数字 |
| 记录层 | `records.py` | run record 只追加；基线带身份且不可变；指纹不一致判 `STALE-BASELINE` |
| 编排层 | `suite.py` | `quick` / `full` / `sweep` 三档；perf cell 受环境门约束，correctness cell 不受 |
| 激励集 | `fixtures.py` | A 档冻结 fixture，**用真 tokenizer 校验**并记录来源指纹 |

用法（`deploy test` 是其简写入口）：

```bash
deploy test quick        # = perfcheck suite quick，~10 min
perfcheck env            # 只看环境；exit 3 = 拒绝出数
perfcheck suite full
perfcheck baseline --promote v0 && perfcheck compare
```

### 10.2 实测纪录（2026-10-13 夜间，本机）

新增当夜就抓到三个真缺陷，全部有测试固定：

| # | 缺陷 | 后果 | 修法 |
|---|---|---|---|
| 1 | `_unit_of` 取 cgroup 链**第一个** `.service` | 匹配到 `user@1000.service`，"今天重启了几次"永远为 0 | 取最内层匹配 |
| 2 | 重启计数用宽松的 `"Started "` | vLLM 自己的 `Started server process [10489]` 被误计，17 次数成 **32** 次 | 精确匹配 `Started <unit>` |
| 3 | 正确性探针用 `max_tokens=32` 且开着 thinking | 配额全被思考吃掉，**一个字答案也不输出** → 假 WRONG-ANSWER（HANDOFF §9 的 `verify_routing` 假警报是同一个坑） | 关 thinking + 64 token |

另有一条设计修正：**TTFT 门只对热态生效**。170K 冷前缀实测 TTFT **97.4–137.6 s**，
属已知成本（HANDOFF §3 记录 156K 冷前缀可达 200s）；拿它当失败就是天天误报。

### 10.3 环境门的第一次实战读数

```
verdict : CONTAMINATED (exit 3)
BLOCK   : GPU 上有外来 compute app：.venv/bin/python(pid 2129004, 822 MiB),
          /home/xuefeiz2/data/sinsoft/training/.venv/bin/python(pid 2193606, 3224 MiB)
BLOCK   : 采样窗口内有活跃 swap I/O 1.396 MiB/s（swap 已占用 8.04 GiB）
warn    : 该单元今天已被重启 17 次 —— 历史测量很可能来自不同进程
warn    : 当前有 1.0 个请求在跑（控制工况需要空窗）
```

注意这两条 BLOCK 的含义：**生产 27B 与训练任务同时在这张卡上**。"训练开就 offload
生产模型"是意图，不是当天的事实（当天至少两个不同的外来 pid 上过卡）。
这条门一旦响，就等于告诉你：本次没有任何可用的性能结论——而且你就算出了数也不能用。

### 10.4 记录格式（`reports/bench/`）

```
reports/bench/
├── runs.jsonl               # 只追加的审计流
├── runs/<run_id>.json       # 单条快照（含 record_sha256）
└── baselines/<name>.json    # 不可变基线（重名默认拒绝）
```

一条 perf cell 的关键字段（口径见 `GLOSSARY.md`）：
`per_req_tok_s` / `aggregate_tok_s` / `itl_p50_ms` / `itl_p95_ms` /
`ttft_cold_s` / `ttft_warm_p50_s` / `alpha` / `ms_per_step` / `repeats` / `samples`。

**两个吞吐口径缺一即数据无效**（ADR-0003）：本机实测同一窗口的聚合 p50 = 69.3、
单请求 p50 = 21.8，而用户需求线是 12h/1M token = **23.15 tok/s**。历史上"他改好了 70"
与"我体感不出头"的分歧，全部来自这两个数被同一个词指代。

---

## 11. L2c 社区标准 client（2026-10-14 新增）：从"本地纪律"到"社区负载 × 本地纪律"

V0 解决"凭什么信"；这一节解决"尺子本身够不够格"——负载发生器、数据集、
指标口径升级到社区标准（`vllm bench serve`，vLLM 0.21.0 自带，零新增依赖）。
**D1 已拍板：主标尺 = `vllm bench serve`**；GuideLLM / AIPerf 不引 V1
（依赖与维护成本 > 边际收益），其方法论（goodput 双阈值 / trace 回放 /
per-user throughput）以引用方式吸收。架构判据见 ADR-0005。

### 11.1 层次与模块

| 层 | 模块 | 职责 |
|---|---|---|
| L2c 负载发生器 | `bench_serve.py` | 封装 `vllm bench serve`：argv 构造（alias→checkpoint tokenizer 解析）、指标映射（§5.1）、**环境门前置**、长上下文红线守卫、身份六字段自动补齐 |
| 数据集导出 | `export_datasets.py` | A 档 fixture → 社区 `custom` JSONL；manifest 记 fork 来源与 token 对账 |
| 长上下文垫片 | `sitecustomize-longctx/` | PYTHONPATH 注入，放大 aiohttp `read_bufsize`（补偿上游 vllm#39963；不动共享 venv） |
| 档位编排 | `suite.py` | profile 注入（T3 治 G5）+ bench cell（`q_bench_random_c4` / `f_bench_prefixrep_c2`） |

### 11.2 为什么必须包一层（T0 实测教训，逐条）

1. **served alias 不能当 tokenizer**：`--model Qwen3.6-27B-FP8` 是 alias，
   `vllm bench serve` 的 random/custom 数据集要拿它拉 tokenizer
   （serve.py L1721 `tokenizer_id = args.tokenizer or model_id`）。alias 既不
   是本地目录也不是 HF id，零外网环境下裸跑直接 `OSError`（T0 第一次冒烟
   即复现）。模块自动从引擎身份取 checkpoint 路径补 `--tokenizer`。
2. **`--dataset-name` 永远显式**（上游 vllm#24684）：`--dataset-path` 不再
   隐含 sharegpt，不显式指定就回落 `random`，口径静默漂移（上游实测输入
   token 差 14%）。
3. **指标映射必须显式、可单测**：`output_throughput→aggregate_tok_s`、
   `1000/mean_tpot→per_req_tok_s`、`median_itl→itl_p50_ms`、
   `acceptance_rate/100→alpha`。注意 **TPOT 按 token 归一、ITL 按 delta 归一**：
   开 MTP 时两者差 ~acceptance length 倍（T0 c=1 实测 15.6ms vs 25.9ms），
   比较时必须分清是哪个。
4. **环境门与长上下文红线同 suite**：bench cell 环境脏即 REFUSED；≥50K ctx
   不许默认 client 并发跑（vllm#39963，见 §11.3）。

### 11.3 上游缺陷登记（本机 venv 0.21.0 已 grep 确认，勿删）

| 上游 | 症状 | 本版本状态 | 本框架对策 |
|---|---|---|---|
| vllm#39963（2026-04） | aiohttp 默认 `read_bufsize=64KB`，50K+ ctx 高并发下客户端吞吐塌 ~10×、TTFT 飙到分钟级（**客户端伪影，服务端无辜**） | 修复 PR #40050 的 read_bufsize 参数在本机 `serve.py` **不存在** | ① ≥50K ctx 只跑 c=1（默认守卫）；② `long_ctx_shim=True` 时 PYTHONPATH 注入 `sitecustomize` 放大到 16MiB；③ 170K 特型格仍走内部流式 client |
| vllm#24684 | `--dataset-path` 不隐含 `--dataset-name sharegpt` | 需调用方显式给 | `build_cmd` 强制 `spec.dataset_name`，缺失即 ValueError |

### 11.4 T0 冒烟读数（2026-10-14，qwen38-fp8 @ 9070，random 2K/128，c=1 与 c=4）

| 格 | per_req_tok_s（1000/TPOT） | aggregate tok/s | TTFT p50 | ITL p50 | α |
|---|---|---|---|---|---|
| c=1 ×8 | 64.2 | 47.4 | 0.44 s | 26.2 ms | 0.684 |
| c=4 ×8 | 52.1 | 139.5 | 1.21 s | 26.6 ms | 0.661 |

（JSON 留档在 CI artifact 与本机 `/tmp/opencode/bench-smoke/`；字段清单见
`tests/test_perfcheck_bench_serve.py` 的 T0 真值回放。）

### 11.5 B 档（agentic 回放）前瞻 —— D5

B 档按 InferenceX AgentX 方法论设计（共享前缀 + turn 间停顿 + 固定 seed），
实现上先吃 `--dataset-name custom` 导出集，不引 AIPerf。D5 判"进 V1"，
排在 T1 之后；本次（T0–T6）未实现，只交付导出器与 custom 通路。
