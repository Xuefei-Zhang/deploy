# Agent 上下文窗口：事实源、判定线与同步

> 2026-10-20 · 配套实现 `model-deploy/ctx_check.py` / `model-deploy/ctx_sync.py`

## 1. 问题

服务端有一个硬事实，客户端有一堆软约定，两者之间没有任何自动通道：

```
引擎 max_model_len = 262144        ← 唯一事实（/v1/models 里就有）
agent 侧 6 份配置各自写着 200000/196608/1048576…   ← 策略，散落各处
```

一旦某份配置报大了，后果不是"变慢"而是**请求直接 400、会话断掉**；报小了只是
提前 compact。所以这是一条**单向危险**的边界。

## 2. 为什么 agent 不能自己发现

三个候选方案都走不通，这也是为什么最终形态是"派生 + 事后核对"，而不是"自动同步"：

| 方案 | 结论 |
|---|---|
| (b) 协议层自动发现 | **不存在**。Anthropic Messages / OpenAI Chat Completions 都没有"返回上下文窗口"的字段；`/v1/models` 里的 `max_model_len` 是引擎私有扩展，四家客户端都不读 |
| (c) 代理层下推 | **做不到**。LiteLLM 只能在自己的 `/model/info` 里**公告** `model_info.max_input_tokens`，客户端不会据此调整；它能做的是**闸门**（超限返回 400 而不是崩） |
| (a) 配置派生 | **唯一可行**。我们算出目标值写进各客户端配置 —— 也就是 `ctx sync` |

特例：**Claude Code 没有窗口键**。它对不认识的模型名自带一个假设值（200000），
并据此强制 auto-compact。这个值不在任何配置文件里，只能靠
`CLAUDE_CODE_MAX_CONTEXT_TOKENS` 覆盖。`ctx check` 把它显示成 `~200,000`，
`~` 就是"这个数不是我们写的"的意思。

## 3. 判定线

```
OVER    window + output_reserve > server_ctx      → 硬 400（会话断），exit 1
THIN    window + output_reserve > 95% × server_ctx → 余量过薄，exit 1
UNDER   window < 50% × 可用预算                    → 浪费，仅提示
UNKNOWN 读不到 server_ctx                          → exit 2，不下结论
```

**严重性不对称是设计核心**：报大必拦，报小只提示。`UNDER` 的参照系是
`min(server_ctx − output, INTERACTIVE_CAP)`，不是裸的 `server_ctx` —— 否则
1M 服务端上按策略停在 256K 的 agent 会被误判成"浪费"。

## 4. 策略：目标值怎么算

```
target = floor_8K( min(INTERACTIVE_CAP, server_ctx − output_reserve − SAFETY) )

INTERACTIVE_CAP = 262144    # 交互式会话的窗口上限
SAFETY          = 32768     # 输出预留之外再压的固定余量
```

- **为什么用减法不用比例**：余量要吸收"一个工具结果突然 30–50 K"，那是绝对量。
  262144 下：`262144 − 32768 − 32768 = 196608`（192 K），正好比现役的 200 K 略保守。
- **为什么有 INTERACTIVE_CAP**：decode 每步耗时 = `22.3 ms + 24.4 ns × L`。
  1M 的代价集中在冷启动（19.5 min）与边际 prefill（1.9 ms/token），那是**批处理**
  形态，不是交互式会话该付的钱（见 `docs/coder390-1m-acceptance-2026-10-20.md` §5.3/§5.4）。
  1M 链路上跑 agent 时窗口自动截到 256 K。
- **只修越界的**：`OVER`/`THIN` 才改；已经合规的值一律不动，自动抬高窗口是策略
  决定，得显式 `--apply-under`。

## 5. 同步的安全网

写别人的配置文件是本项目里最容易造成"看不见的故障"的操作，所以三道网缺一不可：

1. **备份**：`<file>.bak-ctx-<ts>`，写在原目录（`.bak` 不会被工具当配置读）。
2. **外科式编辑**：正则只替换那**一个数字**，注释、缩进、键顺序原样保留。
   TOML 按 section 定位（grok 有两张 `[model.*]` 表、jcode 有多个 models block、
   openclaw 有 6 个同名 `contextWindow`），JSON 锚到目标模型的 `id`。
3. **写后验证**：重新结构化解析，要求「整份配置里**唯一变化的叶子**以目标键结尾」
   且「值 == target」；任一不满足则**回滚备份并报错**。

`deploy ctx sync` 默认只出计划，`--yes` 才写 —— 与 `deploy test sweep` 同一约定。

## 6. 首次运行就抓到的东西

```
✗ codex   1,048,576 + 32,768 = 1,081,344 > 262,144（超 819,200）
```

`~/.codex/config.toml` 的 `model_context_window = 1048576` 是 10-11 那次 1M 实验的
残留，**过报 4 倍**：codex 永远等不到该 compact 的时机，会一头撞上硬 400；而且它
**直连 9070**，绕过 LiteLLM，中间层拦不住。已 `ctx sync --yes` 修为 196608
（备份留在同目录）。

## 7. 现状（2026-10-20 修复后）

| agent | 窗口 | 输出预留 | 合计 | 端点 |
|---|---|---|---|---|
| opencode | 200,000 | 32,768 | 232,768 | 15721 |
| grok | 200,000 | 32,768 | 232,768 | 15721 |
| jcode | 200,000 | 8,192 | 208,192 | **直连 9070** |
| openclaw | 200,000 | 8,192 | 208,192 | 15721 |
| codex | 196,608 | 32,768 | 229,376 | **直连 9070** |
| claude-code | ~200,000（隐式） | 32,768 | 232,768 | 5577 (ccxray) |

48 K 的去向：`262144 − 200000 = 62144`，其中 32768 是输出预留、29376 是余量
（token 估算误差 + 工具结果洪峰 + thinking token）。

## 8. 边界 / 未做

- **LiteLLM 的 `model_info` 还是空的**（`/model/info` 里 `max_input_tokens` 为 null）。
  填上不会让客户端自动调整，但能让"闸门"和观测有据可依。
- **`verify_routing` 对推理模型是假阴性**（`max_tokens=4` 全落在 `reasoning_content`），
  与本文同源：都是"用了一个不代表全貌的信号"。
- **直连 9070 的两条链路**（jcode / codex）绕过了代理，代理侧的闸门对它们无效 ——
  这类配置只能靠 `ctx check` 事后发现。
