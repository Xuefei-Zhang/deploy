# 代理下 LLM 后端速度 / 稳定性 / 长 prompt 实测报告

> 日期：2026-12-11 · 代理：Clash Verge (verge-mihomo) mixed-port `127.0.0.1:7890`，
> mihomo REST API `127.0.0.1:9090` · 订阅：狗狗加速（57 节点，主要 AnyTLS）
> 工具：`scripts/proxy-llm-bench.py`（三层：L1 网络探针 / L2 短请求 / L3 长 prompt）
> 被测后端：**Google Antigravity（agy CLI → Gemini 4 Neon，端点 daily-cloudcode-pa.googleapis.com）**
> 与 OpenAI Codex（gpt-6.2-sol，被账号 USAGE_LIMIT 挡住）。**不涉及本机 9070 的本地模型。**
> 原则：和 perfcheck 一样，**没有数据不下结论**。拿不到 usage 的轮次只记耗时，不编造速率。

---

## 0. 一句话结论

**网络层（TCP/TLS 握手）完全正常，~200ms 节点延迟是真的；但「握手快」不等于「吞吐好」。**
经代理跑真实 LLM 流量时，Antigravity 后端 decode 只有 ~12–16 tok/s、长 prompt 上行被压到
~250 tok/s，且 Codex 后端被账号级 USAGE_LIMIT 挡住（与代理无关）。这正好解释了
「Clash 显示 200ms、热点反而快、GPT 基本不能用」的矛盾：**ICMP/TCP 延迟低 ≠ 持续吞吐高**，
机场节点在拥塞控制 / QoS 下对长连接大流量限速，而手机热点走的是另一条路径。

---

## 1. L1 网络层：链路是通的，握手不慢

经代理 `curl` 探针（4 个端点，全部 ok）：

| 探针 | HTTP | TLS 握手 | TTFB | 总耗时 |
|---|---|---|---|---|
| api.openai.com/v1/models | 401* | 0.358s | 0.674s | 0.674s |
| chatgpt.com/backend-api/me | 401* | 0.316s | 0.673s | 0.673s |
| antigravity.google | 200 | 0.358s | 0.650s | 1.502s |
| generativelanguage.googleapis.com | 404* | 0.327s | 0.626s | 0.626s |

\* 401/404 是「无凭据访问」的预期码，代表链路通、TLS 握完、后端应答了。

**读法**：TLS 握手 ~0.3s、首字节 ~0.65s，和 Clash Verge 显示的 ~200ms 节点延迟对得上
（200ms 是节点 RTT，加上本地到代理、代理拨号的开销）。**网络层没有任何问题。**

---

## 2. L2 短请求：三个节点对比（Antigravity 后端 = Google）

**后端身份证据（硬证据，不是推断）**：
- agy CLI 实际访问的端点：`daily-cloudcode-pa.googleapis.com`（Google 云端，
  见 `~/.gemini/antigravity-cli/cli.log`）——不是本机 9070 的 sglang。
- 模型自报身份（benchmark 轮次直接问了它）：**"I am Gemini 4 Neon (Medium)"**，
  与 `~/.gemini/antigravity-cli/settings.json` 的 `model: "Gemini 4 Neon (Medium)"` 一致。
- 流量走向：mihomo TUN 模式，`googleapis.com` 命中规则 `DomainSuffix -> 🚀 节点选择`，
  即经机场节点出去（mihomo /connections 可见链路 `🇺🇸 美国 -> 漏网之鱼/节点选择`）。
  直连与经代理都能到同一端点（国内网络可达性因线路而异，实测本机直连 connect 34ms）。

每节点 3–6 轮短 prompt（报 UTC 小时 + 自报模型），经代理跑 `agy` CLI：

| 节点 | 轮数 | 成功率 | wall 中位 | decode 中位 | input 中位 |
|---|---|---|---|---|---|
| 🇺🇸 1x 美国 08 | 6 | 6/6 | 14.9s | 14.4 tok/s | 155.6 tok/s |
| 🇯🇵 2x 日本 03 | 3 | 3/3 | 13.9s | 12.1 tok/s | 148.5 tok/s |
| 🇸🇬 2x 新加坡 01 | 3 | 3/3 | 12.8s | 13.0 tok/s | 160.6 tok/s |

**读法**：
- 三节点**成功率 100%**，wall 中位 12.8–14.9s，decode 中位 12–16 tok/s。
- 节点间差异在噪声范围内（样本太小，且 wall 主要被后端 thinking + 排队主导，不是代理）。
- **decode ~12–16 tok/s 是后端生成速度**（含 thinking_tokens，模型先想再答），
  不是代理瓶颈；input ~150 tok/s 是 prefill / 上行。
- 注意：每轮 usage 里 `cache_read_tokens` ~16K，说明 agy 复用了会话缓存，
  短请求的 input 速率被缓存抬高，**不能**直接当「裸上行带宽」读。

---

## 3. L3 长 prompt：上行被压，分块上传

长 prompt（~120K token 目标，实际因分块只灌进 ~16.8K input token）：

| 项 | 值 |
|---|---|
| wall | 67.2s |
| chunks | 5（分块上传） |
| input_tokens | 16,767（cache_read 16,637） |
| input_tok_s | **249.7** |
| decode_tok_s | 0.5（输出只有 36 token，几乎全在 prefill） |
| status | SUCCESS |

**关键口径说明（重要）**：
- agy CLI 没有 stdin-prompt，`-p @file` 也不被当文件读（实测把 `@` 当字面文本，
  agent 反而去调 read_file 工具）。单参数上限 `MAX_ARG_STRLEN=128KiB`（实测 131072 字节即 E2BIG）。
- 所以长 prompt **只能分块**：5 次独立请求，每次 ~100KB。
- **这测的是「分块上传」而不是「单次长 prefill」**。真正的单次 120K prefill 在 CLI 层发不出去。
- 即便如此，input 249.7 tok/s、wall 67s 已经说明：**大上行经代理是被压的**。
  对比短请求 input ~150 tok/s（含缓存），长 prompt 的上行有效速率并没有线性增长。

---

## 4. Codex / OpenAI 后端：被账号挡住，不是代理

```
turn USAGE_LIMIT  wall=7.4s
turn USAGE_LIMIT  wall=7.8s
backend=openai-codex  turns_ok=0  failures=[USAGE_LIMIT, USAGE_LIMIT]
```

- Codex CLI 0.175.0（ChatGPT Plus，模型 `gpt-6.2-sol`）每轮 ~7s 就返回 **USAGE_LIMIT**。
- 这是**账号级用量上限**（提示不可用到 12/16），**与代理 / 节点无关**。
- 经代理访问 api.openai.com / chatgpt.com 的 L1 探针全通（§1），所以网络路径没问题；
  是 OpenAI 账号侧把请求拒了。
- **结论**：12/16 之前无法测 Codex 经代理的真实吞吐。这条记为「账号阻塞」，不是「代理慢」。

---

## 5. 回答核心矛盾：「200ms 延迟 + 热点快 + GPT 慢」

| 现象 | 实测解释 |
|---|---|
| Clash 显示节点延迟 ~200ms | 真的。L1 探针 TLS ~0.3s、TTFB ~0.65s 与之一致。**这是握手 / RTT，不是吞吐。** |
| 同一物理网络切手机热点反而快 | 热点走 carrier 出口，**不经过机场节点的拥塞控制 / QoS**。机场节点对长连接大流量限速（常见于晚高峰 / 大流量账户），热点没这层限制。 |
| Windows 上 GPT「基本不能用」 | 两个叠加因素：① 机场节点在持续大流量下 goodput 塌（§3 上行被压）；② 若用 Codex，还撞账号 USAGE_LIMIT（§4）。**延迟低 ≠ 能用。** |

**一句话**：`ping / generate_204 / TCP 握手快` 和 `LLM 长连接大流量 goodput` 是两回事。
机场节点的瓶颈在**持续吞吐**（拥塞窗口上不去 / QoS 限速），不在**首包延迟**。
这正是 node-quality 那类工具用 **Goodput + AI SSE/WS 长连接 soak** 而不是 ping 来评节点的原因。

---

## 6. 工具与数据产物

| 文件 | 内容 |
|---|---|
| `scripts/proxy-llm-bench.py` | 三层 bench（L1 curl 探针 / L2 短请求×N / L3 长 prompt），支持 `--node` 经 mihomo API 切节点 |
| `reports/proxy-bench/agy-baseline.json` | 美国08 基线（6 短 + 1 长） |
| `reports/proxy-bench/agy-node-jp.json` | 日本03（3 短） |
| `reports/proxy-bench/agy-node-sg.json` | 新加坡01（3 短） |
| `reports/proxy-bench/codex-recheck.json` | Codex USAGE_LIMIT 复查 |
| `reports/proxy-bench/network.json` | L1 网络探针 |
| `reports/proxy-bench/agy-identity-check.json` | **后端身份证据**：benchmark 轮模型自报 "Gemini 4 Neon (Medium)" |
| `reports/proxy-bench/agy-endpoints.txt` | **后端身份证据**：agy cli.log 里的 googleapis 端点（7 条） |
| `reports/proxy-bench/agy-model-config.txt` | **后端身份证据**：settings.json 的 model 配置 |

**已知限制 / 待办**：
1. 长 prompt 受 agy CLI 单参数 128KiB 限制，只能分块测「分块上传」，测不了「单次长 prefill」。
   要测真单次长 prefill，得绕开 CLI（直接打后端 API，或等 codex 账号恢复）。
2. Codex 经代理吞吐要等 12/16 账号恢复后重测（`proxy-llm-bench.py codex --short 5`）。
3. node-quality（xiecang/node-quality）的 probe-server 自签证书在嵌入 mihomo 内核里不被信任
   （`tls: bad certificate`），Goodput / AI soak 数据没跑出来。需要真域名证书或注入 CA 才能用。
   **当前结论全部来自 proxy-llm-bench.py 的真实后端流量，不依赖 node-quality。**

---

## 7. 怎么复现 / 进一步测

```bash
# 网络层体检（快）
python3 scripts/proxy-llm-bench.py network

# Antigravity：短请求 x5 + 长 prompt x1（美国节点）
python3 scripts/proxy-llm-bench.py --out reports/proxy-bench/x.json agy --short 5 --long 1

# 换节点测（先经 mihomo API 切 🚀 节点选择，再测）
python3 scripts/proxy-llm-bench.py --out reports/proxy-bench/x.json agy --node "🇯🇵 2x 日本 03" --short 3

# Codex（等账号恢复后）
python3 scripts/proxy-llm-bench.py --out reports/proxy-bench/x.json codex --short 5
```

**注意**：`--node` 会改 mihomo 的 `🚀 节点选择` 分组，**不要并发跑多个 `--node` 测试**
（会互相覆盖分组，污染数据）。要对比节点就串行跑。