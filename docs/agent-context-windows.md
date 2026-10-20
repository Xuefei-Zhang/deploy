# Agent 上下文窗口：事实源、判定线与同步

> 2026-10-20 起 · 配套实现 `model-deploy/ctx_check.py`（只读核对）、`ctx_sync.py`（写入）、
> `ctx_plan.py`（离线矩阵）、`ctx_profiles.py`（profile → 窗口/策略）

## 1. 问题

服务端有一个硬事实，客户端有一堆软约定，两者之间没有任何自动通道：

```
引擎 max_model_len = 262144        ← 能力（/v1/models 里就有）
profile YAML 的 context_length     ← 意图（同一件事的声明）
agent_ctx_cap（可省，默认 262144）  ← 策略（agent 该用多少）
agent 侧 6 份配置各自写着 200000/196608/1048576…   ← 实际值，散落各处
```

前三行必须一致地收敛到第四行。所以有两条命令、一个矩阵：

| 命令 | 性质 | 回答的问题 |
|---|---|---|
| `deploy ctx check` | 只读 | 现在这套配置，和**正在跑**的引擎对得上吗？ |
| `deploy ctx sync` | 会写 | 把窗口改成（当前/指定 profile 的）目标值 |
| `deploy ctx plan` | 只读、离线 | 我切到**别的**链路时，窗口会变成多少？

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
`~` 就是"这个数不是我们写的"的意思。2026-10-21 起 `ctx sync` 会把这个 env 键
写进 `~/.claude/settings.json`（该字符串在 2.1.303 二进制与官方 changelog 里都确认
存在），所以它跟其他 5 个 agent 一样由 profile 派生。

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
target = floor_8K( min(cap, server_ctx − output_reserve − SAFETY) )

cap    = profile YAML 的 agent_ctx_cap，缺省 INTERACTIVE_CAP = 262144
SAFETY = 32768     # 输出预留之外再压的固定余量
```

`cap` 是**策略**，`server_ctx` 是**能力**，两者写在同一个 profile YAML 里但含义不同：
改能力要重新部署模型，改策略只影响 agent 配置。

| profile | 引擎窗口 | agent_ctx_cap | agent 派生窗口 |
|---|---|---|---|
| 262K 各条（默认） | 262,144 | 未写 ⇒ 262,144 | 196,608（jcode/openclaw 221,184） |
| 1M 三条（coder390-1m / qwen38-fp8 / qwen35b） | 1,048,576 | 1,048,576（显式） | 983,040（jcode/openclaw 1,007,616） |

1M 那三条 2026-10-21 由 262,144 放开到 1,048,576 —— **代价是实测过的**：冷启动
prefill 19.4 分钟、47.2 ms/步（55 tok/s）、一条 983K 请求占 KV 池 95%（只能单条，
再来一条就 LRU 挤掉前缀、重付 19.4 分钟）。所以它适合"一次性长文档摄入"，
不适合多开 agent 并行；想让 agent 退回保守值就把那一行改回 262144。

- **为什么用减法不用比例**：余量要吸收"一个工具结果突然 30–50 K"，那是绝对量。
  262144 下：`262144 − 32768 − 32768 = 196608`（192 K），正好比现役的 200 K 略保守。
- **为什么有 INTERACTIVE_CAP**：decode 每步耗时 = `22.3 ms + 24.4 ns × L`。
  1M 的代价集中在冷启动（19.5 min）与边际 prefill（1.9 ms/token），那是**批处理**
  形态，不是交互式会话该付的钱（见 `docs/coder390-1m-acceptance-2026-10-20.md` §5.3/§5.4）。
  这是**缺省**策略：262K 链路上 agent 停在 256 K，切回 1M 链路才付那份钱 ——
  见下面的 cap 表。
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

两个方向的区别很重要：

| 模式 | 行为 | 用在哪 |
|---|---|---|
| 默认（保守） | 只修 `OVER`/`THIN`，合规不动 | 日常体检、CI |
| `--exact` / `--auto` / `--from-profile` | 两个方向都对齐到 target | **切换链路**：小窗口切回大链路要抬回来 |

没有 `--exact` 就会出现"从 131 K 链路切回 262 K 链路后，agent 永远停在 131 K"——
因为 131 K 是合规的（`UNDER` 不算危险），保守模式不会抬。

## 6. 首次运行就抓到的东西

```
✗ codex   1,048,576 + 32,768 = 1,081,344 > 262,144（超 819,200）
```

`~/.codex/config.toml` 的 `model_context_window = 1048576` 是 10-11 那次 1M 实验的
残留，**过报 4 倍**：codex 永远等不到该 compact 的时机，会一头撞上硬 400；而且它
**直连 9070**，绕过 LiteLLM，中间层拦不住。已 `ctx sync --yes` 修为 196608
（备份留在同目录）。

## 7. 现状（2026-10-21 起）

| agent | 窗口 | 输出预留 | 合计 | 端点 |
|---|---|---|---|---|
| opencode | 196,608 | 32,768 | 229,376 | 15721 |
| grok | 196,608 | 32,768 | 229,376 | 15721 |
| jcode | 221,184 | 8,192 | 229,376 | **直连 9070** |
| openclaw | 221,184 | 8,192 | 229,376 | 15721 |
| codex | 196,608 | 32,768 | 229,376 | **直连 9070** |
| claude-code | 196,608（显式写入 env） | 32,768 | 229,376 | 5577 (ccxray) |

现在 6 条**全部**是 `229,376`，余量统一 32,768 —— 不是"顺手凑齐"，而是同一个公式
在 `262144` 上的唯一解；jcode/openclaw 的窗口高 8 K，正因为它们的输出预留低 8 K。

## 8. 切换链路时自动对齐（2026-10-21）

手动敲 `deploy ctx sync` 是**兜底**，不是常态。常态是：切到哪条链路，配置就跟到哪条。

```
TUI / CLI 选链路
      → wrapper wait_for_ready（引擎真的起来了）
      → set_desired_state "running"        ← common/desired-state.sh
      → ctx_sync --auto --yes              ← 唯一的挂载点
```

为什么挂在 `set_desired_state` 而不是每个 wrapper 里：每个 CLI wrapper 都在
`wait_for_ready` 之后调它一次，它同时是"引擎已经可用"的唯一信号，也是 TUI、
`deploy start`、直接敲 `sglang_coder390_mixed start` 三条路径的交点。挂在这里，
新增一条链路也不会漏。

判定"切到哪条"用的是 profile 的 `pgrep_pattern`（与 `deploy status` 同一套，
`tests/test_config_registry.py` 保证它精确匹配自己的 cmdline）：

| 情况 | 行为 |
|---|---|
| 唯一命中 | 以**实测** `/v1/models` 为准，YAML 声明不一致就喊 DRIFT |
| 命中多条 / 一条都没 | 不猜：退回默认端口 + 默认策略，或直接跳过 |
| `CI=true` | **跳过**（CI 起的常是小窗口测试链路，不该把用户配置改成测试值） |
| `DEPLOY_CTX_SYNC=0` | 跳过（应急开关） |

失败**不阻断启动**：模型已经起来了，配置没对齐只是"窗口可能越界"，不该把一次
成功部署变成失败。日志固定写 `/tmp/ctx-sync-last.log`。

一个容易忽略的细节：预览别的链路时**不能**拿当前在跑的引擎去算。所以
`--from-profile <id>` 只在 `<id>` 自己真的在跑时才取实测，否则纯读 YAML ——
否则你会得到"A 的窗口"被当成"B 的窗口"，那正是最危险的那种错（看起来有数）。

## 9. 边界 / 未做

- **LiteLLM 的 `model_info` 还是空的**（`/model/info` 里 `max_input_tokens` 为 null）。
  填上不会让客户端自动调整，但能让"闸门"和观测有据可依。
- **`verify_routing` 对推理模型是假阴性**（`max_tokens=4` 全落在 `reasoning_content`），
  与本文同源：都是"用了一个不代表全貌的信号"。
- **直连 9070 的两条链路**（jcode / codex）绕过了代理，代理侧的闸门对它们无效 ——
  这类配置只能靠 `ctx check` 事后发现。
- **窗口值不会自动发现**：`ctx plan` 的每一行都来自 YAML 声明，声明错了矩阵就错，
  所以 `--from-profile` 在链路真在跑时会拿实测核对并喊 DRIFT。
- **`model` 名不跟着切**：切到 qwen35b 时 agent 配置里的模型名仍指向旧别名，
  `ctx check` 会以旁注（`模型名 X ≠ 服务端 Y`）提示，但不改 —— 改模型名是另一件事，
  混进来会让"窗口同步"这个动作变得不可解释。
