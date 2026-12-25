# Loop Shadow Triage — 大白话说明 + 完整 Trace（2026-09-22）

## 0. 一句话版本

这是一个**"读 issue 列表、贴标签"的循环**：看 deploy 仓库当前所有 open 的
GitHub issue，每个 issue 让 TypeSafe 的云模型（Jev）回答 6 个问题，按硬规则
定出 4 分类之一（Fix / Quarantine / Escalate / Noise），结果追加到
`.loop/triage-answers.jsonl`。**它不部署、不启动、不调用任何本地模型**——
不碰 9070，不碰 15721 代理，不用 GPU，和 vLLM/SGLang/llama-server 完全无关。

## 1. 一次运行到底做了什么（逐步，用本项目关键词）

入口是 6 小时一次的 systemd timer → `scripts/loop-harness.py`，harness 的
Step 5.5 把它作为子进程拉起（硬超时 180s）。**但见 §5：目前 timer 实际到不了
这一步，至今 14 条结果全部来自手动 CLI。** 它自己的步骤：

1. 检查 API key（env `TYPESAFE_API_KEY` 或 `~/.config/deploy/typesafe.key`），没有就静默跳过
2. 找要看哪些 issue：`task_list.md` 里有就用里面的；没有就 `gh issue list --state open`（仓库当前全部 open issue）
3. `.loop/triage-answers.jsonl` 里已经判过的 issue → 跳过（去重，不重复花钱）
4. label 带 `proxy-ci` 的（就是 "❌ Proxy Smoke Test Failed" / "❌ SSE Streaming Integrity Failed" 这类 CI 失败通知）→ **直接记 Noise，零 API 调用**
5. 其余的，每个 issue 打包：标题 + 正文 + frozen areas 清单（nvfp4-prod/ 等）+ 铁律（别装 flash-attn、9070 独占等）+ STATE.md 前 1500 字 → 发**一次**请求到 `api.typesafe.ai`，同时问 6 个问题：
   - **bucket**：Fix / Quarantine / Escalate / Noise 哪个？（返回选中项 + 每项概率 + 置信度）
   - **priority**：High / Medium / Low？
   - **readiness**：Ready / Needs Discussion / Blocked？
   - **effort**：small / medium / large？
   - **touches_frozen_area**：修复会不会碰到 frozen 区域？（0–1 概率）
   - **needs_human_safety**：是不是 GPU OOM / 模型 restore 失败 / proxy 路由坏，必须人来？（0–1 概率）
6. 代码按硬规则做最终裁定（可以推翻模型的回答）：
   - touches_frozen_area > 0.7 → **Noise**
   - needs_human_safety > 0.7 → **Escalate**
   - bucket 置信度 < 0.5 → **Quarantine**
7. 每个 issue 追加一行 JSON 到 `.loop/triage-answers.jsonl`（6 个答案 + 概率 + 触发了哪条 override）
8. **到此为止。** 不评论 GitHub、不改 STATE.md、不碰模型/代理/进程、不 spawn 任何 agent。

## 2. 它到底"跑"了哪些模型/推理引擎？

**本地一个都没有。** 这是最容易误解的点：

| 它做了什么 | 它没做什么 |
|---|---|
| 发 HTTP 给 `api.typesafe.ai`（云判断模型 Jev，JSONL 里的 `"model": "jev-1.13.0"`） | 不启动 vLLM / SGLang / llama-server，不加载任何权重 |
| 调 `gh` CLI 读 GitHub issue | 不用 GPU，不占 KV cache |
| 读写 `.loop/` 下两个纯文本文件 | 不走 9070 / 15721（harness 每轮开头对 9070/15721 做一次"活着没"的 HTTP GET，那是 harness 的既有步骤，与 shadow 无关） |

`jev-1.13.0` 是 TypeSafe 的判断模型：给文本、回概率，不是我们部署的生成式
模型。整个流程唯一的外部出网就是 `api.typesafe.ai`（AGENTS.md 里已记录的
唯一例外）。

## 3. 串行还是并行？阻塞吗？

- timer 每 6h 拉起一个 harness（短命 systemd service，干完即退）
- shadow 相对 harness：**阻塞**（harness 等它跑完才走下一步，上限 180s）
- shadow 内部对 issue：**串行**（一个一个判，无并发）——open issue 最多十几个，
  CI 通知秒过，串行足够简单
- 相对整机：**非阻塞**——不占 GPU、不 spawn agent，9070 的 Qwen3.8-27B-FP8
  全程正常服务 Claude Code
- 结果形态：每个 issue 一行 JSON（下表）+ 一行 stdout（写入
  `/tmp/deploy-loop-harness.log`）

## 4. 跑出来的结果长什么样

`.loop/triage-answers.jsonl`，一行一个 issue，示例（#11，真实数据）：

```json
{"ts": "2026-09-22T10:29:31Z", "issue": "11",
 "title": "[线A] 诊断本机 Claude Code streaming 断流根因",
 "model": "jev-1.13.0", "bucket": "noise", "bucket_raw": "noise",
 "confidence": 0.8, "probabilities": {"noise": 0.84, "fix": 0.12, "quarantine": 0.03, "escalate": 0.01},
 "priority": "medium", "readiness": "blocked", "effort": "small",
 "frozen_area": 0.09, "human_safety": 0.23, "override": null,
 "usage": {"input_tokens": 1850, "output_tokens": 203}}
```

## 5. 今天改了之后跑过吗？完整 Trace

### 5.1 全部 14 条记录（全部手动 CLI，无一条来自 timer）

| # | 时间 (UTC) | issue | 最终 bucket | override | 置信度 | 来源 |
|---|---|---|---|---|---|---|
| 1 | 09-21 12:04 | #36 | quarantine | low_confidence | 0.15 | TypeSafe API |
| 2 | 09-21 12:04 | #37 | quarantine | low_confidence | 0.44 | TypeSafe API |
| 3 | 09-21 12:04 | #38 | quarantine | low_confidence | 0.29 | TypeSafe API |
| 4 | 09-21 12:04 | #39 | escalate | — | 0.51 | TypeSafe API |
| 5 | 09-21 12:04 | #13 | quarantine | — | 0.99 | TypeSafe API |
| 6 | 09-21 12:04 | #17 | quarantine | — | 0.98 | TypeSafe API |
| 7 | 09-21 12:04 | #18 | escalate | — | 0.99 | TypeSafe API |
| 8 | 09-21 12:04 | #19 | escalate | — | 0.82 | TypeSafe API |
| 9 | 09-21 12:15 | #36 | noise | ci_notification | n/a | CI 快路径（零调用） |
| 10 | 09-22 10:29 | #11 | noise | — | 0.80 | TypeSafe API |
| 11 | 09-22 10:30 | #36 | noise | ci_notification | n/a | CI 快路径（零调用） |
| 12 | 09-22 10:30 | #37 | noise | ci_notification | n/a | CI 快路径（零调用） |
| 13 | 09-22 10:30 | #38 | noise | ci_notification | n/a | CI 快路径（零调用） |
| 14 | 09-22 10:30 | #39 | noise | ci_notification | n/a | CI 快路径（零调用） |

读法：
- **#1–8**（9-21 晚首跑）：#18/#19 escalate、#13/#17 quarantine 与当时人工 triage
  **4/4 一致**；#36–39（CI 通知）当时被误判成 quarantine/escalate——正是这个
  失误催生了 `proxy-ci` 快路径
- **#9**：快路径上线后 #36 重判 → Noise（正确）
- **#10–14**（今天，复验）：#11 `noise`@0.80 与人工结论一致；#36–39 全走快路径
  零 API 调用

### 5.2 今天的 3 次 timer 运行（都没到 shadow）

来自 `/tmp/deploy-loop-harness.log`（service 的 StandardOutput=append 到该文件）
+ systemd journal：

```
[11:20:38] Deploy Loop Harness — Starting      → [11:24:04] No pending tasks — exiting
[14:01:57] Deploy Loop Harness — Starting      → [14:01:59] No pending tasks — exiting
[20:01:29] Deploy Loop Harness — Starting      → [20:01:30] No pending tasks — exiting   ← 这次在 commit 之后
```

3 次全是秒级 no-op，日志里 **0 行 shadow**。

### 5.3 为什么 timer 到不了 shadow（本次核查发现的缺口）

`loop-harness.py` 里的代码顺序：

```
321:  tasks = read_task_list()
323:  没有任务 → "No pending tasks — exiting" → return 0   ← 每次都从这里退出
...
364:  # Step 5.5: TypeSafe shadow triage                   ← 永远执行不到
```

`task_list.md` 目前没有任何生产者（`daily-triage.yml` 已禁用），所以 harness
每 6h 都在 323 行提前退出，364 行的 shadow 从未被 timer 执行过。
（shadow 内部"task_list 缺失就改用 `gh issue list`"的回退已经写好了，
但 harness 在调用它之前就退出了。）

### 5.4 日志都在哪

| 内容 | 位置 |
|---|---|
| 判断结果（14 行 JSON） | `.loop/triage-answers.jsonl` |
| 过程日志（`[shadow]` 前缀行；当前 0 行） | `/tmp/deploy-loop-harness.log` |
| 每轮一行摘要 | `.loop/loop-run-log.md` |
| service 启停 | `journalctl --user -u deploy-loop-harness.service` |

## 6. 缺口与修复方案（**未改代码**，等你拍板）

**改法 A（推荐，3 行）**：把 Step 5.5 挪到 323 行的"无任务提前退出"之前
（或在该分支里也调一次）。效果：下一个 6h timer 起 shadow 真正自动运转——
只判新 issue（去重防重复）、CI 通知零调用、无 key 静默跳过。
风险：shadow 本身不改任何行为，最坏给 harness 单次运行加 180s 上限内的等待。

**改法 B**：给 shadow 单独建一个 systemd timer（每 6h 直接跑
`triage_judgments.py --shadow`），完全不碰 harness。代价：多一个 timer 要管。

## 7. 自己查的命令

```bash
tail -5 .loop/triage-answers.jsonl                      # 最新判断结果
tail -30 /tmp/deploy-loop-harness.log | grep shadow     # shadow 过程日志
systemctl --user list-timers | grep deploy-loop         # 下次 timer 何时跑
~/.venv/bin/python3 scripts/triage_judgments.py --selftest   # 离线规则自检
~/.venv/bin/python3 scripts/triage_judgments.py --shadow     # 手动跑一次
```
