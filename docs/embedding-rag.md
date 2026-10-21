# RAG 嵌入服务（Qwen3-Embedding-8B sidecar）

> 2026-10-21 落地。事实源：`model-deploy/models/sglang-coder390-embed-prod.yaml`
> 生 成 物：`sglang-coder390-embed-prod/{start.sh,services/…}`（`generate-artifacts.py --check` 门禁）

## 1. 它是什么，不是什么

它是一条 **sidecar**，不是可切换链路：

| 维度 | 聊天链路 `sglang-coder390-mixed-prod` | 嵌入 sidecar `sglang-coder390-embed-prod` |
|---|---|---|
| 端口 | 9070 | **9075** |
| 模型 | Qwen3.8-27B-Coder390 NVFP4（262K） | Qwen3-Embedding-8B（bf16，4096 维） |
| systemd | `sglang-coder390-mixed.service` | `sglang-coder390-embed.service`（`PartOf` 主链） |
| 切换 | 是（TUI / `deploy`） | **否** —— 没有 CLI，不在 `config.yaml` 注册表里 |
| agent 侧入口 | 15721 `/v1/chat/completions` | 15721 `/v1/embeddings` |

```
agent ──▶ LiteLLM 15721 ──┬──▶ 9070  聊天（anthropic/ → /v1/messages）
                          └──▶ 9075  嵌入（openai/   → /v1/embeddings）
```

LiteLLM 里这条路由叫 `qwen3-embedding-8b`，**由 YAML 派生**：`generate-litellm-config.py`
扫 `model-deploy/models/*.yaml` 里 `kind: embedding` 的 profile，用它的
`model.served_name` + `network.port` 生成 `model_list` 条目。改名字/端口只改 YAML，
`generate-artifacts.py --check` 会抓漂移。

> 为什么不用「探测 9075 是否在跑」来决定是否注入路由：那样 sidecar 每次起落都要
> 重启 15721，等于每次都拿生产聊天链路赌一次。sidecar 没跑时请求会在 LiteLLM 侧
> 得到连接错误（明确），而不是「model not found」（含混）。

## 2. 显存账（实测，非推算）

262K 聊天链路已就绪、卡片空闲 20.6 GiB 时启动 8B sidecar：

| 项 | 实测 | 说明 |
|---|---|---|
| 权重 | **15.27 GiB** | 磁盘上 14.10 GiB；多出的 1.24 GiB 是 `tie_word_embeddings: false` 的 lm_head。SGLang 没有「嵌入模式跳过 lm_head」的开关，只能照付 |
| KV 池 | 1.13 GiB | `--max-total-tokens 8192` × 144 KiB/token（36 层 × 2 × 8 KV 头 × 128 头维 × 2 B） |
| 运行时 | ~1.7 GiB | CUDA context / workspace / 预热缓冲 |
| **合计** | **18.17 GiB** | 起完后卡片空闲 **1.97 GiB**；跑过几轮请求后落到 **1.17 GiB 并进入平台期**（80 s 内四次采样恒定 1,168 MiB —— 那次下滑是一次性惰性分配，不是持续泄漏） |

不封顶会被吃成什么样（实测）：`mem-fraction 0.90` 且不给 `--max-total-tokens` 时
KV 拿到 18,884 token，卡片只剩 **1.1 GiB** 空闲 —— 那才是真正危险的配置。

`min_free_mib: 17000` 是启动前的硬预检：不够就不启动并明确报错。
1M 链路（`sglang-coder390-1m-prod`，`mem 0.88`）只剩 ~9.8 GiB 空闲，sidecar 会被
这一步挡下 —— 这是**设计意图**，8B 只服务 262K 链路。

## 3. 生命周期：独立单元，不随主链自启

**嵌入是「用时才要」的能力，不是链路的一部分。** 主链起来不会带它，需要显式启动：

```bash
qwen3_embed start     # 前提：主链 :9070 已在跑
qwen3_embed stop      # 立刻释放约 19 GiB（训练 / 换模型 / 需要整卡前用这个）
qwen3_embed status
qwen3_embed test      # 冒烟（见 §6）
qwen3_embed logs
```

为什么这么做（2026-10-22 的实测事故）：主链 73 GiB + 8B sidecar 19.5 GiB 一起
长驻 = **92 GiB**，卡片只剩 89 MiB，`~/data/sinsoft/training` 的 YOLO 训练
被挤在 3.7 GiB 里跑不动。所以：

| 关系 | 是不是 |
|---|---|
| 主链 `start` → 自动起嵌入 | ❌ 不是（独立，绝不自动） |
| 主链 `stop` → 嵌入跟着停 | ✅ 是（回收显存，避免孤儿） |
| 主链 `restart` → 嵌入自动回来 | ❌ 不是（起来后自己 `qwen3_embed start`） |
| 嵌入单独 `start`（主链没跑） | ❌ 拒绝（显存顺序，见下） |

### 为什么仍然有「先聊天，后嵌入」的顺序铁律

SGLang 的 `--mem-fraction-static` 是相对**启动那一刻的空闲显存**算的
（`kv_cache_configurator.py`：`slack = pre_model_load_memory * (1 - frac)`），
不是相对整卡显存。所以：

```
✅ 27B 先起（吃掉 ~73 GiB）→ 8B 再起（吃剩下的 ~19 GiB）
❌ 8B 先起（吃 19 GiB）→ 27B 的 KV 池分配失败：Loaded weights leave no GPU memory
```

三处共同保证（缺一不可）：

1. `qwen3_embed start`：先判主链在跑（systemd active 或 9070 在听），否则直接拒绝
2. `sglang-coder390-embed/start.sh`：先等主链 unit `active|activating` 且 9070 就绪，
   再做 `min_free_mib` 预检
3. unit 里的 `PartOf=sglang-coder390-mixed.service`：停主链 → sidecar 一起停

> 判主链用的**不是** `/health`：GPU 被别的活（训练）压住时，9070 的 `/health`
> 实测要 7 秒才回。拿它当门禁会把「主链好好跑着」误判成「主链没起」。

> 日志目录 `~/deploy/logs/sglang-coder390-embed/` **必须预先存在**：unit 用的是
> `StandardOutput=append:`，systemd 在 ExecStart 之前就要打开文件，目录缺失会以
> `status=209/STDOUT` 立即失败。新机器部署时先 `mkdir -p`。

### 要跑训练 / 需要整卡时

```bash
qwen3_embed stop                # 先回收 19 GiB
sglang_coder390_mixed stop      # 再释放主链的 73 GiB（训练真正需要的是这一步）
nvidia-smi --query-gpu=memory.free --format=csv,noheader
```

训练完再反向来一遍：`sglang_coder390_mixed start` →（要 RAG 就）`qwen3_embed start`。

## 4. 怎么调

```bash
# agent / 脚本统一走代理（推荐）
curl -s http://127.0.0.1:15721/v1/embeddings \
  -H 'Authorization: Bearer sk-litellm-proxy' -H 'Content-Type: application/json' \
  -d '{"model":"qwen3-embedding-8b","input":["第一段文本","第二段文本"]}'
```

```python
from openai import OpenAI          # 也可以不带 key 直连 9075
c = OpenAI(base_url="http://127.0.0.1:15721/v1", api_key="sk-litellm-proxy")
vecs = c.embeddings.create(model="qwen3-embedding-8b", input=chunks).data
```

响应里 `usage.prompt_tokens` 是真实 token 数，`data[i].embedding` 是 4096 维。

## 5. 实测性能

8B（bf16，`--disable-cuda-graph`，`max_total_tokens 8192`）：

| 场景 | 结果 |
|---|---|
| 短句（14 tok） | **46 ms**（走 15721 端到端 47 ms） |
| 6,001 tok 单请求 | 220 ms（~27K tok/s） |
| 2,251 tok 单请求 | 110 ms（~20K tok/s） |
| 语义区分度 | 同义 0.8891 / 相关 0.6166 / 无关 0.4157 |

0.6B 同机对比（`--mem-fraction-static 0.20`，KV 24,786 tok，冷启 34 s，整机 5.42 GiB）：
504 tok→19 ms、5,041 tok→70 ms（72K tok/s）、13,408 tok→311 ms、32 并发 ×200 tok
→165 req/s；语义区分度 0.819 / 0.508 / 0.261。

**选型结论**：0.6B 更快更省（5.4 GiB），8B 的分辨率更好但代价是 18 GiB 和卡片留白
只剩 ~2 GiB。当前默认 8B（用户指定）。

> 压测注意：嵌入服务有 radix 前缀缓存，**重复文本会被缓存命中**，测出来是假速度。
> 压测必须用内容唯一的文本。

## 6. 验证：`/health` 200 不等于在嵌入

嵌入服务有三种「全绿但坏」的方式，所以判定必须落在数据上：

1. **路由没接上** —— 15721 里没有这个 model_name，或把它转给了聊天后端（那边 400）
2. **没真在算** —— 维度对但所有输入返回同一个向量（`--is-embedding` 漏了/量化坏了）
3. **语义坏了** —— 不报错，但相似度排序乱（RAG 会静默召回垃圾）

```bash
qwen3_embed test                  # 独立 CLI（推荐）
deploy embed test                 # 同一个脚本，deploy 入口
deploy embed test --proxy-only    # 只测 agent 实际走的那条路
deploy embed test --json          # 给 CI / 脚本吃
sglang_coder390_mixed embed-test   # 同一件事，走主链 wrapper
```

判据（缺一不可）：`usage.prompt_tokens > 0`、维度 == profile 的 `embedding_dim`、
向量非常数、`同义 > 相关 > 无关` 且同义-无关 ≥ 0.15、5 篇文档里检索 top-1 命中、
过代理时 `response.model` == 请求别名（这才是「路由」而不是「能连上」），
再加一条**按 KV 池大小（profile 的 `max_total_tokens` × 0.8）发一个大块**，
证明「池确实是这个数」，而不是挑一个好通过的小文本。

退出码沿用 perfcheck 约定：**0 PASS / 3 NO-DATA（服务没跑，不下结论）/ 1 FAIL**。
「没数据」绝不报通过。

实测输出（262K 链路 + sidecar 都在跑时）：

```
  ── 直连 9075 ──   4096 维，单请求 18 ms，同义/相关/无关 0.77/0.55/0.36，检索 top-1 2/2
  ── 代理 15721 ──  4096 维，单请求 25 ms，同义/相关/无关 0.77/0.55/0.36，检索 top-1 2/2
  · 7,131 tok 大块单请求：空载 360–372 ms（19–20K tok/s）；主链同时有负载时 ~900 ms（7.9K tok/s）
  · 并发 4 路 60–100 req/s（每个请求只有几十 token，测的是调度不是算力）
```

> 脚本会在每段文本后追加随机后缀（`nonce`），`--probe-ceiling` 之外的大块在两层
> 之间还各带一个层标签 —— 嵌入服务有 radix 前缀缓存，两层用同一段文本时后跑的那层
> **整段命中缓存**（同样 7,121 tok：直连 366 ms vs 代理 29 ms，后者是假的）。
> 脚本对「快得不合理」（> 100K tok/s）会打一条不可信的警告。
> 这也是同义分数看起来比 §5 低（0.77 vs 0.89）的原因。

离线回归网（不需要 GPU）：`tests/test_embedding_smoke.py` —— 它用假后端构造
「维度不对 / 向量全一样 / 端口没人听」三种坏法，断言冒烟脚本**必须失败**。
一个只会打印 PASS 的冒烟脚本比没有还糟。

## 7. 已知限制

- **MRL 截断不可用**：`dimensions=256` 之类会被拒
  （`does not support matryoshka representation`）—— checkpoint 未声明
  `matryoshka_dimensions`。要小维度只能客户端截断前 N 维再重新归一化。
- **单请求有硬上限 = KV 池大小（8,192 token），且超出不报错**（2026-10-22 实测）：

  | 单请求 token | 结果 |
  |---|---|
  | 7,508 / 8,135 | `200`，0.0–0.4 s |
  | ~9,174 / ~10,013 | **永不返回**：客户端挂到超时；服务端无任何日志 |

  原因是调度器只在请求能**整段**放进 KV 池时才排它（`allow_auto_truncate: False`），
  放不进就永远排队 —— 不返回 400、不 OOM、也不影响别人（同期的其他请求仍 16 ms）。
  所以「客户端超时」在这里的正确读法是「**块切太大**」，不是「服务挂了」。
  两条出路：调大 `max_total_tokens`（代价是卡片留白变小），或客户端切块
  （RAG 本来就该切块，8K token ≈ 5–6 千汉字，已经比常规 chunk 大得多）。
  复现：`deploy embed test --probe-ceiling`。
- **没有 rerank**（见下节）。嵌入负责「海选」，精排是另一件事。

## 8. 关于 rerank

嵌入是**双塔**（query 和文档各自独立编码），只能算「语义相似」，快但粗；
rerank 是**交叉编码**（query 和文档拼在一起过一遍模型），直接输出相关性分数，
慢但准。标准两段式检索：

```
query ──▶ 嵌入检索 top-100（向量库，毫秒级）
              └──▶ rerank 精排 top-10（交叉编码，几十~几百毫秒）
                        └──▶ 塞进 prompt
```

- 嵌入模型给的是「可比较的向量」，靠 ANN 索引在海量文档里**召回**；
- rerank 模型给的是「这一对到底相关吗」的**排序分**，只在候选集（几十~几百条）上跑，
  所以贵一点也能接受；
- 只用嵌入的常见症状：top-5 里有几条「语义相近但答非所问」。

本机目前**没有** rerank 服务：需要一个 reranker checkpoint（如
`Qwen3-Reranker-0.6B/4B`、`bge-reranker-v2-m3`），SGLang 侧走 `/v1/rerank`
（`--is-embedding` + rerank 模型），再在 LiteLLM 加一条 `mode: rerank` 路由。
显存账：0.6B reranker ≈ 1.5–2 GiB，可以再挂一个 sidecar；4B 约 9 GiB，当前 2 GiB
留白放不下，需要先用 0.6B 或降 `max_total_tokens`。

## 9. 排障

| 症状 | 先看什么 |
|---|---|
| 9075 起不来，日志说主链状态不对 | 主链没跑。先 `sglang_coder390_mixed start`，再 `qwen3_embed start`（不自动连带） |
| 9075 起不来，`FATAL: 显存不足` | 当前链路不是 262K（1M 只剩 ~9.8 GiB）。切回 262K，或降 `min_free_mib` 并接受 OOM 风险 |
| `status=209/STDOUT` | `~/deploy/logs/sglang-coder390-embed/` 目录不存在 |
| 15721 请求嵌入报连接错误 | sidecar 没跑（主链起来也不带它）；`qwen3_embed start` |
| 15721 说 model not found | 落盘配置缺路由；重跑 `register_litellm 9070 true`，并确认 YAML 有 `kind: embedding` |
| 卡片空闲 < 1.5 GiB | 把 `sglang.max_total_tokens` 降到 4096（省 1.13 GiB），重新生成并重启 sidecar |
| 想确认有没有抢显存顺序 | `nvidia-smi` 看 9075 进程是否在主链 ready 之后才出现；日志里有 `main chain ready on :9070 (waited Ns)` |
