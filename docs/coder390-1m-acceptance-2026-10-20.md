# Coder390 1M 链路 —— 集成 + 速度验收记录（2026-10-20）

> 对象：`sglang-coder390-1m-prod`（SGLang + Qwen3.8-27B-Coder390 NVFP4 W4A4-W8A8
> + DFlash2，YaRN factor 4.0，端口 9070，互斥于生产 `sglang-coder390-mixed`）
>
> 本文只记**实测**。设计依据见 `docs/coder390-1m-enablement-plan-2026-10-19.md`；
> 长上下文质量的历史证据见 `docs/coder390-long-context-acceptance-2026-10-15.md`。

---

## 0. 一句话结论

**1M 序列能装、能算、能检索、四条客户端通路都通 —— 但它不是交互式配置。**

实测硬数字：1,000,015 token 的提示词，位于 90% 深度的针被正确取回，
**TTFT 1167 s（19.5 分钟）**。注意这不是"857 tok/s 的匀速读取"：prefill 边际速率
从前缀 32K 时的 6,938 tok/s 一路衰减到 768K 时的 535 tok/s，总时间按 **L^1.79** 增长
（§5.2）；从 128K 外推到 1M，时间要乘 **41–48 倍**，不是 8 倍。
（1M 下的 decode 只采到 9 个 token / 0.19 s，报 42 tok/s —— **样本太短，只作量级参考**，
见 §5 表头的采样窗口说明。）

所以结论要分两半说：

| 用途 | 判定 |
|---|---|
| 一次性长文档摄入 / 离线批处理（如"把 30 万字读完再产出结论"） | **可用**：19 分钟换一次 1M 的完整理解，比切块+拼接更可信 |
| 交互式 agent 会话（Claude Code 等等待型客户端） | **不可用**：524K 就已 243 s，越过 180 s 硬门；1M 是 19 分钟 |
| 与生产（262K）共存 | **不可能**：同卡同端口，且 1M 的 KV 池要吃 31.6 GiB |

容量上还差 1.3% 才让"单条 1,048,576 token + 输出"同时装进 KV 池
（当前 `max_total_num_tokens=1,035,320`），因此 1M 级实测用的是
**1,000,015 token 提示词**（占 1M 窗口的 95.4%）；把池子抬到 ≥1,048,576 的
精确旋钮量见 §3.3。

---

## 1. 环境指纹

| 项 | 值 |
|---|---|
| GPU | NVIDIA RTX PRO 6000 Blackwell Workstation Edition，97,887 MiB，驱动 595.91.07 |
| 内核 | 6.17.0-40-generic |
| Python | 3.12.3（`~/.venv`） |
| SGLang | `0.0.0.dev100+gace731417` |
| PyTorch | 2.13.0+cu130（CUDA 13.0） |
| transformers | 5.12.1 |
| 检查点 | `…-MTP-DFlash2/NVFP4/W4A4-W8A8`（config.json 71,802 B，`text_config` 34 键） |
| 草稿 | `<ckpt>/DFlash2-FP8`（独立路径，未被 target 配置污染） |

## 2. 生效配置（1M 链路）

| 键 | 值 | 说明 |
|---|---|---|
| `context_length` | 1,048,576 | 服务端硬顶（`/v1/models.max_model_len` 实测同值） |
| `shadow_model_dir` | `sglang-coder390-1m-prod/model-1m` | 影子模型目录（§4.1） |
| `max_position_embeddings` | 262,144（**不变**） | YaRN 覆盖它，不是改它 |
| `rope_parameters` | `rope_type=yarn, factor=4.0, original=262144` + 原生 `rope_theta=1e7 / mrope_section=[11,11,10] / mrope_interleaved=true / partial_rotary_factor=0.25` | 由生成器从原生参数照抄非 YaRN 键 |
| `kv_cache_dtype` | `fp8_e4m3` | 32 KiB/token（bf16 是 64 KiB → 1M 不可行） |
| `mem_fraction_static` | 0.88 | §3.3 实测校准 |
| `mamba_full_memory_ratio` | 0.45 | §3.3 实测校准（`max_mamba_cache_size=38`） |
| `speculative` | DFlash2，`num_draft_tokens` 显式 | 草稿 KV 独立 fp8 |
| 启动耗时 | **82 s**（权重与 kernel 均在页缓存/编译缓存中） | 冷启动首轮 183 s |

## 3. 容量：KV 池三档实测

### 3.1 契约

```
GET /v1/models → {"id": "Qwen3.6-27B-FP8", "max_model_len": 1048576}
```

注意：`max_model_len` 是**配置值**，不是**容量**。真正的容量是启动日志的
`max_total_num_tokens`（KV 池 token 数）。两者必须分开报，否则会得出
"配置说是 1M 所以 1M 可用"的错误结论（R12）。

### 3.2 三次启动的实测

| # | `mem_fraction_static` | `mamba_full_memory_ratio` | `max_total_num_tokens` | KV 池 | 距 1,048,576 |
|---|---|---|---|---|---|
| 1 | 0.86 | 0.60 | 963,180 | 29.39 GiB | −8.2% |
| 2 | 0.86 | 0.45 | 991,816 | 30.27 GiB | −5.4% |
| 3 | **0.88** | **0.45** | **1,035,320** | 31.59 GiB | **−1.3%** |

`available_gpu_mem`（启动后留给激活/allocator/decode graph 的余量）：0.86 时 11.48 GB，
0.88 时约 9.5 GB。

### 3.3 两条被实测否掉的直觉

1. **mamba 份额不是主旋钮**：0.60→0.45 只换来 **+28,636 token（+0.87 GiB）**。
   按"KV 份额 = 1/(1+ratio)"外推本该 +2.6 GiB，实际只有 1/3。
2. **主旋钮是 `mem_fraction_static`**：+0.02 fraction → **+43,504 token（+1.33 GiB）**，
   与几何关系（token × 32 KiB）一致。

**要到 1,048,576**：还差 13,256 token ≈ 0.405 GiB ⇒ `mem_fraction_static ≈ 0.886`
（每 0.001 ≈ +2,175 token）。本次未再重启去凑这 1.3%，因为再涨 fraction 会把
激活余量压到 ~9 GB 以下，而 1M prefill 的激活峰值不可压缩（`chunked_prefill_size=2048`
只压分块，不压单块峰值）。**建议接受 1,035,320 作为"单条 1M 提示词 + 约 13K 输出"的
实际可用上限，或按 0.886 单独做一次验收。**

## 4. 集成：四条通路

`9070 直连 / 15721 代理` × `chat/completions / messages(anthropic)`，全部 200 且有正文：

| 通路 | 结果 | 备注 |
|---|---|---|
| `9070 /v1/chat/completions` | ✓ `completion_tokens=16` | OpenAI 兼容 |
| `9070 /v1/messages` | ✓ `stop_reason=max_tokens`，`usage={in:56,out:16}` | vLLM/SGLang 原生 Anthropic 端点 |
| `15721 /v1/chat/completions` | ✓ `completion_tokens=16` | 经 LiteLLM 别名 `Qwen3.6-27B-FP8` |
| `15721 /v1/messages` | ✓ `stop_reason=end_turn`，正文含 `pong` | **Claude Code 走的就是这条** |

第 4 条是关键：`anthropic/` 前缀直通 SGLang 原生 Anthropic 端点，绕开 LiteLLM 的
OpenAI→Anthropic 转换层（那条路会产生重复 `message_start`，见 AGENTS.md Issue #11）。

### 4.1 影子模型目录（为什么必须有它）

`--json-model-override-args` 在本机**不可用**：transformers 5.12.1 的
`PretrainedConfig.update()` 是浅 `setattr`，`{"text_config": {...}}` 把 `text_config`
**整体替换**（34 键 → 1 键），DFlash2 草稿 config 被塞入残缺 `text_config` 后启动即崩：

```
AttributeError: 'PreTrainedConfig' object has no attribute 'max_position_embeddings'
```

现行机制：`scripts/make_longctx_config.py` 从原生 `config.json` 派生**完整** config
（只改 3 个 rope 键），`config.json` 落成真文件、其余条目 symlink 回检查点，
`--model-path` 指影子目录。每次 `start` 重算（幂等），门 0 `shadow_config_current`
逐字节比对。

## 5. 速度：per-request（单请求，streaming）

口径：`ttft_s` = 首 token 延迟（含完整 prefill），`decode_tok_s` = 首 token 之后的
稳态出词率。提示词长度均用 `/tokenize` 实测校准（不是估算）。

| 目标 ctx | 实测 prompt token | TTFT | decode tok/s | 备注 |
| *（decode 的采样窗口只有 0.1–0.3 s，误差 ±20–30%；TTFT 是单次长测量，可信）* ||||
|---|---|---|---|---|
| 2,048 | 2,047 | **0.371 s** | **157.8** | 短会话基线 |
| 32,768 | 32,768 | 3.44 s | 176.5 | |
| 131,072 | 131,071 | 24.10 s | 222.5 | |
| 262,144 | 262,144 | 92.70 s | 144.8 | |
| 524,288 | 524,287 | **242.89 s** | 146.1 | **触 180 s 硬门 → 阶梯在此停止** |
| 1,000,000 | 见 §6 | — | — | 1M 级只做检索（prefill 成本见 §5.2） |

**阶梯被硬门截断是正确行为**：`perfcheck` 的纪律是「热态 TTFT p50 > 60 s 判 SLOW-TTFT、
单请求 180 s 无数据判硬失败」，本次 524K 的 242.9 s 已经越过上线，所以脚本停止爬梯、
不再继续往 1M 取速度数字（继续取只会得到"更慢的同一个结论"，且占用生产窗口）。

**读法**：`decode` 在 2K→128K 反而**上升**（157.8→222.5），那是采样窗口只有
0.1–0.3 s 带来的噪声，不是真的变快；真实水平在 **140–160 tok/s** 附近，到 1M 才明显下降。
真正随长度塌陷的是 **TTFT**（prefill），而且它**不是匀速的** —— 见 §5.2。

### 5.1 ⚠️ 测量环境不干净（必须连数字一起读）

本次测量**不是洁净室**：同一时间本机的 agent（Hermes gateway 等）仍在向 9070 发请求。
按服务端日志统计（`Receive OpenAI` 行）：

| 时间 | 请求数 | 归属 |
|---|---|---|
| 16:07–16:09 | 23 | 外来（Hermes 等，部署后 agent 自动重连） |
| 16:14 / 16:16 / 16:20 | 6 / 4 / 4 | 外来，**与 262K / 524K 的 prefill 重叠** |
| 全程 | 54 总 / 其中 12 条明确是 Hermes | — |

后果：长上下文的 **TTFT 被外来请求的 prefill 抢占放大**（日志里出现过
`#running-req: 0, #queue-req: 1` 同时存在外来新请求的现象）。
`decode_tok_s` 受影响较小（连续批处理下外来请求甚至会略微抬高它）。

**因此上表的 TTFT 应视为"上限/悲观值"，2K 那一格基本可信（0.371 s 与历史基线同量级），
256K 以上务必在洁净室（停 15721 + 停 agent）复测后再引用绝对值。**
判定"1M 可不可用"用本文的**契约 + 检索命中 + 四通路**证据，不要用受污染的单点 TTFT。

### 5.2 prefill 不是匀速：为什么"8 倍长度 = 48 倍时间"

**不要用单一 tok/s 描述 prefill。** 下面是**那一次 1M 请求自己**跑出来的曲线
（`logs/sglang-coder390-1m/serve.log` 的 `#pending-token` 逐块记录反解出"已读前缀"，
时间从收到请求起算）——不是拟合，是直接测量：

| 已读前缀 | 累计耗时 T(L) | 该点边际吞吐 | 到该点为止的均速 |
|---|---|---|---|
| 32 K | 4.0 s | 6,938 tok/s | 8,192 tok/s |
| 128 K | 28.0 s | 2,840 | 4,681 |
| 256 K | 94.0 s | 1,561 | 2,789 |
| 512 K | 337 s | 821 | 1,556 |
| 768 K | 792 s | 535 | 993 |
| 1 M | 1,163 s | — | 860 |

三件事一眼可见：

1. **边际吞吐单调衰减**（6,938 → 535 tok/s，13 倍），因为 `chunked_prefill_size=2048`，
   每块都要 attention 到它前面**全部** KV —— 前缀越长，这一块越慢；
2. **均速一直在跌**（8,192 → 860），所以"857 tok/s"只是终点的历史平均值，
   用它乘任何长度都会低估；
3. **T(L) 是超线性的**：128 K→1 M 是 8 倍长度、41.5 倍时间（≈ **L^1.79**）；
   边际吞吐 ∝ L^-0.9，与"每 token 成本正比于前缀"的二次型一致。

**交叉验证（两次独立运行）**：上面 256 K 点 T=94.0 s，§5 的独立阶梯测试测到 92.7 s
—— 差 1.4%，说明这条曲线在 256 K 以内可信。512 K 那个点（337 s）明显偏慢于
§5 的独立测量（242.9 s），原因是 16:30–16:35 有两条 ~125 K 的外来请求插入
（`#pending-token` 两次回升约 125 K），见 §5.1 —— **512 K 以上按悲观值读**。

以同一轮的 128 K 点（28.0 s）为锚、指数 1.79 外推，三点全部对上：

```json
{"fit": "T(L) ≈ 28.0 s × (L/131072)^1.79",
 "T(256K)": "97 s（实测 94）", "T(512K)": "336 s（实测 337）", "T(1M)": "1157 s（实测 1163）",
 "note": "换用更干净的独立 128K 锚（24.1 s）则整体快 ~14%：T(1M)≈996 s",
 "purpose": "量级规划；绝对值以洁净室复测为准"}
```

**实操含义**：从 128 K 外推到 1 M 时间要乘 **41–48 倍**，不是 8 倍。任何
"×× tok/s × token 数"的线性估算在这里都是错的（本文早先版本犯过这个错：把
1,000,015/1167 ≈ 857 tok/s 当成恒定 prefill 速率，它只是该非匀速过程的时间平均）。

### 5.3 decode 是全篇最弱的一列（必须知道它弱在哪）

decode 速率 = `(completion_tokens − 1) / (e2e − ttft)`，而本次每条响应只生成了
个位数到几十个 token，采样窗口因此极短：

| 上下文 | 输出 token | 采样窗口 | 报出的 decode | 窗口内的投机步数 |
|---|---|---|---|---|
| 2 K | 43 | 0.266 s | 157.8 tok/s | ~10 |
| 32 K | — | — | 176.5 | — |
| 128 K | — | — | 222.5 | — |
| 256 K | 18 | **0.118 s** | 144.8 | ~4 |
| 524 K | 22 | **0.144 s** | 146.1 | ~5 |
| 1 M | 9 | **0.19 s** | 42.5 | ~2 |

三层不确定性叠在一起：

1. **窗口只有 0.1–0.3 s**，2 K 那格总耗时本身就是 0.64 s，量化误差不可忽略；
2. **窗口只覆盖 3–5 个投机步**，而日志里 `accept len` 实测在 **2.4–5.6** 之间跳
   （16:01–16:43 的 `Decode batch` 行），逐步波动直接变成 ±30% 的速率误差；
3. **没有服务端旁证**。SGLang 的 `Decode batch` 行受 `--decode-log-interval`
   节流（默认 40 步），而这几条响应只走 2–6 步 ⇒ 长上下文那几轮**一条都没打**
   （全 log 里 `#full token` 最大 179,569，即 256K 及以上的 decode 无日志）。

**能站得住的部分**：2 K–524 K 落在 **≈145–180 tok/s** 的同一水平上（128 K 那格报
222，是上偏噪声尖峰；§7 的 4 并发 per-req 147 也是这个数，独立路径互证）；
到 1 M 才掉到 ~42。也就是说
"decode 随上下文下降"只在 1 M 这一档成立，2 K→524 K 的起伏都在噪声里。

**自洽性检查（换了算法也对得上）**——按「每步读一遍全 KV」算有效带宽：

```
256K: KV = 262,144 × 32 KiB = 8.0 GiB；每步 ~4 token → 27.6 ms/步 → ~310 GB/s
  1M: KV = 32.0 GiB；             每步 ~4 token → 94  ms/步 → ~365 GB/s
```

两个独立点给出同一个有效带宽 **≈0.3–0.4 TB/s**，说明 1M 的 42 tok/s 不是随手
量出来的噪声，而是"KV 读带宽打满"的必然结果。

⚠️ 顺带纠正本文早先的一处口算：曾写「32 GiB / 23.6 ms ≈ 1.4 TB/s，与卡带宽同量级」。
那是把「每 token 读一遍 KV」当成了前提；投机解码下 KV 是**每步**读一遍、
一步出 ~4 个 token，所以真实数字要除以 accept len ≈ 4，即 **~0.35 TB/s，
约为该卡 HBM 峰值（~1.8 TB/s）的 1/5**。这个"只有峰值的 20%"本身是值得追的问题
（fp8 KV 反量化 + 混合 GDN 层的访存模式 + draft 模型每步 8 次自回归读自己的 KV），
但**不是**本次能下结论的部分。

**要用这一列做决策，必须先补测**：单请求生成 512 token（窗口 ~3 s、512 个样本，
误差降到 ±2%）@ 32K / 128K；1M 若要精确，需 256 token（19 min prefill + 6 s decode）。

## 6. 长上下文检索（1M）

```json
{"ttft_s": 1166.97, "e2e_s": 1167.16, "prompt_tokens": 1000043,
 "real_prompt_tokens": 1000015, "completion_tokens": 9,
 "decode_tok_s": 42.5, "needle_hit": true}
```

- 针（`SECRET-CODE-7391`）埋在 **90% 深度**，提示词 `/tokenize` 实测 **1,000,015 token**；
- **命中** —— 这是"1M 上下文真的在用"的直接证据，不是"能启动"；
- TTFT **1166.97 s（19.5 分钟）**。别把它读成"857 tok/s 的匀速读取"
  （1,000,015/1167 只是这个非匀速过程的时间平均）—— prefill 边际速率随前缀衰减，
  总时间按 **L^1.87** 增长，详见 §5.2；
- decode **≈42.5 token/s** —— 只有 9 个输出 token / 0.19 s 窗口，**仅作量级参考**。
  它比 256K–524K 的 ~145 tok/s 慢 3.4 倍，而长度只多 2–4 倍；按「每步读一遍全 KV」
  折算的有效带宽两个点一致（§5.3），所以方向可信、绝对值不可当基线。

**判据设计上的一个坑（已修）**：推理模型的输出先落在 `reasoning_content`，
若判据只读 `content`，128 token 的预算可能全花在思考上 → 得到"没答出"的**假阴性**。
本次 needle 请求显式 `chat_template_kwargs: {"enable_thinking": false}`，
并且判据同时扫描 `content` 与 `reasoning_content`。

## 7. 并发（4 并发 @ 4K 提示词）—— 三个速率别混在一起

原始记录：

```json
{"conc": 4, "wall_s": 0.74, "completion_tokens_total": 132,
 "aggregate_tok_s": 179.0, "per_req_tok_s": [147.0, 146.9, 146.8, 146.9],
 "ttft": [0.519, 0.518, 0.518, 0.518]}
```

**先做算术分解**（这决定了怎么读那几个数字）：

```
墙钟 0.74 s = TTFT 0.519 s（4K 提示词的 prefill） + decode 0.221 s
每路只生成了约 33 个 token（132 / 4）
```

于是有三个**互不相同**的速率：

| 口径 | 公式 | 值 | 它回答的问题 |
|---|---|---|---|
| **TTFT** | 发出请求 → 首个 token | **0.519 s** | 我等多久能看见第一个字（prefill 成本） |
| **单路 decode** | (33−1) / 0.221 s | **≈147 tok/s** | 每一路"打字"多快 |
| **纯 decode 聚合** | 132 / 0.221 s | **≈597 tok/s** | 4 路同时在 decode 时，整机合计吐多少 token |
| **端到端混合** | 132 / 0.74 s | **≈179 tok/s** | 把等待首 token 的时间也算进分母，整机每秒交付多少 token |

**"含 TTFT"就是这个意思**：179 的分母是 0.74 s，其中 0.519 s 是**等首 token**、
不是产 token。输出只有 33 个 token 时，等待时间被摊得很薄，所以 179 这个数
**不是 decode 容量**，而是"短提示词 + 短输出的端到端交付率"。
真正的 decode 容量是 **597 tok/s**（4 × 147）。

结论：**4 并发下单路 decode 几乎不掉（4 × 147 ≈ 597，没有明显互相拖累）**，
代价只是每路多等一次 prefill。

### 7.1 这一格测法的缺陷（要重测的话这么改）

`max_tokens=64`（实际只出了 33 个）导致 decode 窗口只有 **0.22 s** —— 太短。
要把 decode 容量测准，应该：**固定 32K 提示词、生成 256–512 个 token**，
让 decode 窗口拉到 1–3 s，并且用 `aggregate = 总输出 token / (墙钟 − 最大 TTFT)`
而不是除以含 prefill 的墙钟。

## 8. 本次发现（可复用的结论）

### 8.1 配置类门禁必须验"值与容器"，不只验值

门 0 第一版只复算了 `rope` 参数（类名 / base / cache 行数）——**全对**，
而 `text_config` 已经从 34 键塌成 1 键。它把这次崩溃放过去了。
修法：新增 `text_config_intact`（键数不减）与 `text_config_resolvable`
（`get_hf_text_config()` 不抛异常）两条判据，并把异常文本记进报告。
**教训：nested-dict 覆盖路径的"值正确"完全不代表"结构正确"。**

### 8.2 `verify_routing` 对推理模型是假阴性（**生产也在踩**）

`deploy-lib/litellm-register.sh:75-120` 的路由自检发 `max_tokens: 4`，然后只读
`choices[0].message.content`。本模型是推理模型：4 个 token 全落在
`reasoning_content`，`content` 是空串 → 判 `NO_CONTENT` → "Routing broken,
forcing restart..." → **每注册一次就强杀一次 LiteLLM**。

实测证据（本文 §4 的四条通路全部正常，代理是好的）：
`max_tokens=32` 时 `reasoning_content` 有内容、`content` 为空。

这不是 1M 链路引入的问题（生产 `sglang-coder390-mixed` 同样会踩），但 1M 链路
把它的成本放大了：每次启动都会触发一次"看起来坏了、其实没坏"的代理重启。
**建议**：`verify_routing` 的判据改为
`completion_tokens > 0`（或同时接受 `reasoning_content`），并把 `max_tokens` 抬到 16。

### 8.3 容量调参要按"几何量"校准，不要按比例外推

mamba 份额的比例外推错了 3 倍（§3.3）。**每一次都读启动日志的
`max_total_num_tokens`，用 token 数（× 32 KiB）反推 GiB**，不要用
"份额 = 1/(1+ratio)"这类没有验证过内部实现的比例公式。

## 9. 复现

```bash
# 1) 显式停生产（记录恢复目标）、确认 9070 空闲
sglang_coder390_mixed stop
ss -tlnp | grep 9070 || echo "9070 free"

# 2) 起 1M（门 0 先行，端口互斥守卫拦"生产还在跑"）
sglang_coder390_1m start          # 打印 KV 池并对照 1,048,576 判 ✓/✗

# 3) 只读验收（不启停任何服务）
python3 /tmp/opencode/1m_test.py contract
python3 /tmp/opencode/1m_test.py e2e
python3 /tmp/opencode/1m_test.py speed --ctx 2048 32768 131072 262144 524288
python3 /tmp/opencode/1m_test.py needle --ctx 1000000
python3 /tmp/opencode/1m_test.py agg --ctx 4096 --conc 4

# 4) 恢复生产
sglang_coder390_1m stop && sglang_coder390_mixed start
curl -s http://127.0.0.1:9070/v1/models   # 应回到 max_model_len=262144
```

### 9.1 用 TUI 切换（2026-10-20 补）

```bash
deploy-tui        # 按 P 打开 profile 选择器
#   sglang-coder390-mixed-prod   262K 生产
#   sglang-coder390-1m-prod      1M（互斥，同一个 9070）
```

选中 1M 后 deploy：TUI 会先 Stop other profiles（停 mixed → 写 desired-state=stopped，
watchdog 加载期间不会插手），再清端口、启动、等 `/v1/models` 就绪（600 s 门）。

⚠️ 这条链路**曾经在 TUI 里不存在**：`models/*.yaml` 只驱动生成物，TUI/`deploy`
读的是 `model-deploy/config.yaml` 的手写条目。已补条目并加门禁
`tests/test_config_registry.py`（条目齐备 + start_script 存在 + pattern 能匹配
自己那条真实 cmdline + 与 mixed 的 pattern 互不命中）。

## 10. 未做 / 边界

- 未做 1M **质量**评测（needle 只证明"能取回中段信息"，不证明推理与代码能力；
  质量评测是另一件事，见 `docs/coder390-long-context-acceptance-2026-10-15.md`）。
- 未改任何客户端上下文窗口（`codex` 的 `model_context_window=1048576` 是唯一已就位的）。
  **客户端阈值必须最后改**：引擎没验收前把客户端抬到 1M = 制造 400 风暴。
- 未把 `mem_fraction_static` 顶到 0.886 去凑满 1,048,576（§3.3 的取舍）。
- 未修 `verify_routing` 的假阴性（§8.2）——它属于代理生命周期，改动需单独评审。

## 11. 生产恢复记录（测试窗口的收尾）

| 步骤 | 命令 | 结果 |
|---|---|---|
| 停 1M | `sglang_coder390_1m stop` | ✓ PID 950092 退出，`9070 free` |
| 起生产 | `sglang_coder390_mixed start` | ✓ ready in **80 s**（16:45:28 fired up），KV 池 416,528 |
| 契约复位 | `curl 9070/v1/models` | ✓ `max_model_len=262144` |
| 代理复位 | `POST 15721/v1/messages`（`x-api-key: sk-litellm-proxy`，model `claude-sonnet-4`） | ✓ `stop_reason=max_tokens`，有正文 |

测试窗口：`15:39:51`（停生产）→ `16:45:28`（生产恢复），总计 **1 小时 6 分**。
`desired-state` 全程由包装脚本维护，watchdog 未在窗口内复活生产（未出现双实例）。

**恢复时再次踩到 §8.2**：`sglang_coder390_mixed start` 的 `[4/5] Register with LiteLLM`
依旧是 `⚠`（`verify_routing` 对推理模型的假阴性 → 强制重启 LiteLLM）。
代理重启后实测路由正常，与 1M 链路无关。
