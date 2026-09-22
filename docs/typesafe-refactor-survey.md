# TypeSafe 重构调研 — deploy 项目

**日期**: 2026-09-21 · **方法**: typesafe-ai skill + TypeSafe 在线文档（docs.typesafe.ai，API 契约以文档为准）

> **状态**: P1 shadow 已实现 + 首次实跑完成（2026-09-21）— `scripts/triage_judgments.py`
>（`--selftest` / `--dry-run` / `--shadow` / `--issue N`）+ `loop-harness.py` Step 5.5
> 接入（shadow 仅落盘 `.loop/triage-answers.jsonl`，不改任何行为）。
> 出网豁免：用户 2026-09-21 批准（仅 loop 组件访问 api.typesafe.ai）；
> key 已落 `~/.config/deploy/typesafe.key`（600，systemd harness 同用户可读）。
> 首跑结果与发现 → §3.5。

## TL;DR

项目里唯一的"用重量级 agent 做轻量判断"的地方是 **L1 triage loop**
（`scripts/loop-harness.py` + `.loop/skills/triage.mds`）：每次运行 spawn 最多 3 个
headless 编码 agent（claude/grok/omp，`--dangerously-skip-permissions`，每个最长
300s，争抢生产 GPU 的 KV cache），只为给每个 GitHub issue 打四个标签
（bucket / priority / readiness / effort）再写评论。这是 TypeSafe 文档里
"avoid agent while loops a software workflow can express" 的原型场景。

**建议**：把 L1 triage 从 "spawn agent" 换成 **一次 `system_one` 调用**
（4 个 Choice + 2 个 Noul），所有规则（frozen areas → Noise、OOM → Escalate、
低置信度 → Quarantine）留在代码里。agent 保留给 L2+（真正实现 fix）。

次要目标：`scripts/iterative-debug.py` 的 `analyze_failure()` 关键词匹配
（`"attention" in combined.lower()` 这类）可换成一个对日志的 Choice 判断。

其余（health_check、metrics 解析、A2A 管道、SSE 解析、e2e 测试生命周期）
全是确定性代码，**不要**引入模型。

---

## 1. 现状盘点：项目里"判断"发生的位置

| 位置 | 当前实现 | 判断性质 | 结论 |
|---|---|---|---|
| `.loop` L1 triage（loop-harness.py + triage.mds） | spawn 编码 agent，prompt 内嵌 triage 规则，agent 自己分类、写 GitHub 评论、改 STATE.md | 固定集合分类 + 多档优先级 + 条件规则 | **核心重构目标** |
| `scripts/iterative-debug.py::analyze_failure` | 7 条硬编码关键词匹配 journal/stdout/stderr | 语义（日志→故障模式）但用脆弱关键词近似 | **次要目标** |
| `proxy-switch/core/sub_agent_test.py` | claude CLI 跑 hello world，只查"文件存在 + 没超时" | 验证不彻底（没检查程序实际输出） | 用确定性字符串检查补齐即可，不是 TypeSafe 场景 |
| `proxy-switch/core/health_check.py`、`backend_detect.py`、`extract_system.py`、`model_mapping.py` | metrics 端点 + 正则 + 端口探测 | 纯确定性 | 不动 |
| `a2a/`（worker.py / a2a_client.py） | 进程包装 + JSON-RPC 管道 | 无语义内容 | 不动 |
| `e2e_streaming/`（sse.py 等 `analyze_*_stream`） | SSE chunk 解析 | 确定性 | 不动 |
| AGENTS.md 测试生命周期（port 9070 独占、restore target） | 程序化步骤 | 确定性 | 不动 |

### 当前 L1 triage 的具体问题

1. **没有类型化输出契约**：harness 只看子进程 exit code。agent 是否真的
   comment 了、分类写在哪、格式对不对，harness 无法校验——triage 结果是
   "不透明进程"的自由文本。
2. **成本/时延倒挂**：一个 ~200 token 的 issue 标题+正文，换来一次
   30–300s 的 agent 运行 + 生产 GPU 的 KV cache 争抢（max 3 并发就是为了
   这个约束）。
3. **规则埋在 prompt 里**：triage.mds 的确定性规则（frozen areas → Noise、
   OOM/restore 失败 → Escalate、连续 3 次失败 → Escalate 并停）每次都要靠
   模型"记得"，且无法在代码里做硬保证。
4. **无法调权重/阈值**：想改"什么算 Quarantine"就要重新 prompt 工程并
   重新跑全部 agent。

## 2. 核心重构：L1 triage → 一次 system_one 调用

TypeSafe 契约（文档核实）：

- SDK：`uv pip install typesafe-sdk`；env `TYPESAFE_API_KEY`（console.typesafe.ai 申请）
- 入口：`TypeSafeClient().system_one(state=..., questions={...})`，
  端点 `https://api.typesafe.ai/v1/systemone`，模型 `jev-latest`
- 一个请求可带**多个相互独立**的问题（并行评估、互不可见对方答案，
  投机问题也允许）
- 答案按 question id 取回：
  - `Choice` → `.choice`（选中项）、`.probabilities`（每项概率）、`.confidence`（分布集中度）
  - `Noul` → 单个 0–1 概率（= 答 yes 的概率；**没有**独立 confidence；
    一个问题只问一个条件；措辞保证"高值 = yes"）
  - `Score` → 有序档位的概率加权位置 + confidence（本场景暂不需要）
- 置信度三路径：**高 → 代码直接行动 / 中 → 人工复核 / 低 → 升级或反问**

### 目标架构

```
loop-harness.py process_task()
  ├─ 确定性前置（代码）:
  │    gh issue view 拉 title/body/labels（已有 get_issue_body）
  │    读取 STATE.md / 连续失败计数
  ├─ triage_judge(issue) ── 一次 system_one 调用 ──► 类型化答案
  ├─ 组合规则（代码，硬保证）:
  │    touches_frozen_area 高   → bucket = Noise        （triage.mds 规则）
  │    needs_human_safety 高    → bucket = Escalate     （OOM/restore/proxy）
  │    bucket.confidence < θ    → bucket = Quarantine   （"uncertain → 不造工作"）
  │    失败计数 ≥ 3              → bucket = Escalate + 停重试
  ├─ 代码渲染 GitHub 评论（沿用 triage.mds 模板，字段来自类型化答案）
  ├─ 代码写 STATE.md / run-log / escalations.md
  └─ bucket == Fix 且 readiness == ready → （L2+ 才做）经 a2a dispatch 派 agent 实现
```

问题集草案（`scripts/triage_judgments.py`）：

```python
from typesafe_sdk import Choice, Noul, NoulCriteria, TypeSafeClient

TRIAGE_QUESTIONS = {
    "bucket": Choice(
        instructions="Which bucket does this deploy-project issue belong to?",
        criteria={
            "fix": {
                "what": "Actionable in this repo and resolvable by an agent "
                        "(docs, config, script fix)",
                "not_for": "Anything needing hardware, external services, or "
                           "architectural decisions",
            },
            "quarantine": "Uncertain — needs observation or more info before acting",
            "escalate": {
                "what": "Beyond agent capability: GPU OOM, model restore failure, "
                        "proxy routing broken, security, multi-model migration",
            },
            "noise": {
                "what": "Not actionable: questions already answered by docs, "
                        "duplicates, feature wishes out of scope",
            },
        },
    ),
    "priority": Choice(instructions="Priority of this issue?",
                       criteria={"high": "Breaks production serving or the loop",
                                 "medium": "Degraded but usable",
                                 "low": "Nice to have"}),
    "readiness": Choice(instructions="Is this issue ready for work now?",
                        criteria={"ready": "All needed info present, no open questions",
                                  "needs_discussion": "Design decision or ambiguity remains",
                                  "blocked": "Depends on external work or hardware"}),
    "effort": Choice(instructions="Estimated effort to fix?",
                     criteria={"small": None, "medium": None, "large": None}),
    # 独立条件 → 独立 Noul（文档：两个条件 = 两个 Noul，代码里组合）
    "touches_frozen_area": Noul(
        instructions="Does fixing this issue require changing files under "
                     "nvfp4-prod/, qwen35-9b-deepseek-prod/, vllm-next/, or vllm-nightly/?",
        criteria=NoulCriteria(
            true="Any required change lands in a frozen path",
            false="All required changes are outside frozen paths",
        ),
    ),
    "needs_human_safety": Noul(
        instructions="Is this failure a GPU OOM, a model-restore failure, or a "
                     "proxy-routing break that an agent must not fix alone?",
    ),
}

def triage_judge(issue_state: dict) -> dict:
    with TypeSafeClient() as client:
        r = client.system_one(state=issue_state, questions=TRIAGE_QUESTIONS)
    return {k: v for k, v in r.answers.items()}
```

`state` 用命名 JSON 字段（文档推荐多部件上下文用 dict）：

```python
issue_state = {
    "issue": {"number": n, "title": title, "body": body, "labels": labels},
    "frozen_areas": ["nvfp4-prod/", "qwen35-9b-deepseek-prod/", "vllm-next/", "vllm-nightly/"],
    "critical_constraints": [
        "flash-attn must NOT be installed (sm_120 compile failure)",
        "vLLM 0.21.0 Zero-Compile Mode, attention backend FLEX_ATTENTION",
        "port 9070 is exclusive — one model at a time",
    ],
    "state_excerpt": state_md[:1500],   # 上次 triage 的处理记录（triage.mds 规则）
}
```

组合规则（代码，取代 prompt 里的"软规则"）：

```python
a = triage_judge(issue_state)
bucket = a["bucket"].choice
if a["touches_frozen_area"].noul > 0.7:
    bucket = "noise"                      # frozen areas → Noise，硬规则
elif a["needs_human_safety"].noul > 0.7:
    bucket = "escalate"                   # OOM / restore / proxy → Escalate
elif a["bucket"].confidence < 0.5:
    bucket = "quarantine"                 # 不确定 → 不造工作（triage.mds 原话）
# 连续失败 ≥3 → escalate + 停重试：纯代码计数，不需要模型
```

**原始答案落盘**（STATE.md 附 JSON 或 `.loop/triage-answers.jsonl`）：
以后调阈值/权重不用重跑推理（composite-scoring 模式），还能做事后审计。

### 收益

- 每个 issue 从 30–300s agent 运行 → 一次低延迟 API 调用（~100–500 input tokens）
- 释放 GPU KV cache（6h 循环不再与生产 Claude Code 链路争抢）
- harness 拿到**可校验**的输出：分类、置信度、每个 Noul 概率都是代码可读的
- 评论模板、STATE.md、escalations.md 全部由代码确定性生成
- agent 只保留给真正需要它的 L2+；L3 的 Maker/Checker 也直接映射成
  TypeSafe 验证问题（对 diff+测试输出问 Noul/Choice），不需要新范式

## 3. 次要目标：iterative-debug 故障分析

`analyze_failure()` 现状是 7 条关键词 if-chain，且 `"attention" in combined.lower()`
这类匹配极宽，`fix_command` 恒为 `None`（"修复"其实是 stub）。

建议：保留确定性快路径（port 9070 占用、FileNotFoundError 这类**精确**信号先
代码判断），其余合并日志喂一个 Choice：

```python
"failure_mode": Choice(
    instructions="Which failure mode best explains this model-start failure?",
    criteria={"oom": "CUDA out of memory / gpu-memory-utilization too high",
              "port_conflict": "Port 9070 already occupied by another process",
              "model_not_found": "Weights or checkpoint path missing",
              "attention_backend": "Attention backend incompatible with vLLM build",
              "missing_module": "Python module/import error",
              "timeout": "No clear error; process never became ready",
              "unknown": "Logs do not identify a cause"},
)
```

优先级低于 L1：它是手动调试工具，不在循环里。

## 3.5 首次 Shadow 实跑（2026-09-21，第一批真实数据）

方式：`--issue N` × 8（`task_list.md` 由 Actions 生成，手动模式下可对任意 issue
判断）；模型 `jev-1.13.0`；记录在 `.loop/triage-answers.jsonl`。

| # | 标题(缩) | final | raw | conf | prio | frozen | safety | override | 此前 agent 分类 |
|---|----------|-------|-----|------|------|--------|--------|----------|----------------|
| 13 | e2e-streaming code review | quarantine | quarantine | 0.99 | low | 0.06 | 0.13 | — | Quarantine ✅ |
| 17 | CI 集成 链路测试拦截 | quarantine | quarantine | 0.98 | medium | 0.12 | 0.10 | — | Quarantine ✅ |
| 18 | service watchdog | escalate | escalate | 0.99 | high | 0.20 | 0.58 | — | Escalate ✅ |
| 19 | TUI consolidation | escalate | escalate | 0.82 | medium | 0.10 | 0.07 | — | Escalate ✅ |
| 36 | ❌ SSE Streaming Integrity Failed | quarantine | escalate | 0.15 | high | 0.29 | 0.65 | low_confidence | Noise 类 ❌ |
| 37 | ❌ Proxy Smoke Test Failed | quarantine | escalate | 0.44 | high | 0.33 | 0.62 | low_confidence | Noise 类 ❌ |
| 38 | ❌ SSE Streaming Integrity Failed | quarantine | escalate | 0.29 | high | 0.28 | 0.68 | low_confidence | Noise 类 ❌ |
| 39 | ❌ Proxy Smoke Test Failed | **escalate** | escalate | 0.51 | high | 0.32 | 0.61 | — | Noise 类 ❌ |

**发现**

1. **人工 triage 过的 4 个 issue 100% 一致**（conf 0.82–0.99），且概率分布
   可读（#19: escalate 0.86 / fix 0.12 / quarantine 0.02 / noise 0.0）。
2. **自动 CI 通知（#36–39，labels `proxy-ci, failure`）被系统性误判**：模型把
   "❌ Proxy Smoke Test Failed" 的正文读成代理链路故障 → `human_safety` 0.61–0.68
   触发、raw bucket 偏向 escalate。前代 agent 对同类（#27–#35）判的是 Noise。
   教训：**这是代码该管的判断**（label `proxy-ci` + 标题 `❌…Failed` 的
   auto-generated 通知 → 代码预过滤为 noise，根本不调 API），不该问模型。
   `low_confidence` floor 救了 3/4，但 #39（conf 0.51 ≥ 0.5）漏过——加预过滤后
   阈值无需放宽。
3. **成本/时延符合预期**：1.4k–2.7k input tokens/issue，~1.5–4s/issue；
   agent 路径是 30–300s/issue 的会话 + 生产 GPU KV cache 争抢。

**遗留待办（P1.5 调优项）**

- [x] `triage_judgments.py` 加 CI 通知代码级预过滤（2026-09-21 完成）：
      规则 = label 含 `proxy-ci`（ci.yml notification job 是唯一打标方，人不会
      手打该 label）→ 代码判 noise，不调 API，JSONL 记录 `override: ci_notification`。
      选 label 而非标题匹配，因为 ci.yml 标题格式已从 `❌ … Failed` 变为
      `[ci] ci.yml failed: …`，label 是稳定判据。selftest 6 组断言 + `--issue 36`
      实测（2.7s 无 API 调用）通过。
- [x] cloud 路径 ~~接 shadow~~ → **out of scope（2026-09-21 核实）**：
      `daily-triage.yml` 在 CI 重构前就已 `disabled_manually`（见
      handoff-deploy-ci-restructure-20260831.md），现无任何 workflow / systemd
      unit 调用 `loop-agent-run.sh`（死路径，保留不动，不往里加代码）。
      **连带发现**：无任何 workflow 再生成 `task_list.md` → harness 每 6h 空转
      （"task_list.md not found — nothing to do"，见 /tmp/deploy-loop-harness.log），
      Step 5.5 shadow 实际不可达；loop 自 2026-08-22 后无实际 triage。
      （shadow 侧已由 `run_shadow()` 的 `list_open_issues()` + `already_judged()`
      回退解决：task_list 缺失时直接判 open issues 且按 JSONL 去重，2026-09-21 决定。）

**复验（2026-09-22）**

- `--shadow` 全路径实测：task_list 缺失 → `list_open_issues()` 回退 → 4 个 open
  issue 全部命中 `already_judged()` 去重 → "no pending tasks, no new open issues"，
  exit 0，零 API 调用。Step 5.5 实跑可达；agent 路径仍休眠，shadow 数据采集不依赖它。
- #11（closed，首批 8 个之外）复判：`noise` @ conf 0.80，与当时人工 triage 一致
  （Noise, closed）；1.85k input tokens，单次调用。
- #36–#39 重判全部命中 `ci_notification` 快路径（零 API 调用）——预过滤生产路径生效。
- 出网豁免已记录：`AGENTS.md`（zero external network 行）+ `.loop/LOOP.md`（Budget 节）。
      shadow 如何持续积累数据 → 已决：harness 加 fallback（见下条）。
- [x] shadow 数据积累 fallback（2026-09-21 完成，用户批准）：`run_shadow` 在
      task_list.md 为空时改判 open issues 中尚未进 JSONL 的（新增
      `list_open_issues()` + `already_judged()`，按 issue 号去重，已判过的
      不重复花 API）。验证：selftest（第 7 组断言）+ 实跑（8 open / 8 已判 /
      0 新，零 API 调用）+ 去重模拟（剔除 #13 → 正确选出）。harness 下次
      02:00 CST 运行起自动生效；新 issue 出现即被 shadow 捕获。
- [ ] CJK 观察项：Jev 主语言英语（docs 明示 CJK 精度较低）；#13/#17 是中文 issue
      且判对（0.98/0.99），继续用 shadow 数据积累中文误判率

## 4. 前置条件与风险（必须先决策）

1. **出网**：~~AGENTS.md 写死 "zero external network" 需要显式决定~~
   **✅ 已决（2026-09-21，用户批准）**：loop 组件豁免出网，仅访问
   api.typesafe.ai。实测直连可达（mihomo TUN 透明代理），无需额外 proxy env。
   后续可选：在 AGENTS.md 写明豁免范围。
2. **API key**：~~待落位~~ **✅ 已落** `~/.config/deploy/typesafe.key`（600，
   systemd user 同用户可读，`load_api_key()` 回退路径已支持），不进 git。
3. **校准验证**：文档明确 System One 的概率需要在目标域验证。用项目自带的
   安全网：前 2 周 **shadow 模式**（与 agent triage 并行跑，只记录一致率，
   不改行为），一致率 + 误升级率达标后再切——正好复用 LOOP.md 的
   "after 1-2 weeks stable" 门禁。
4. **降级路径**：API 不可达/超时 → 回落到现有 agent 路径（今天的行为），
   记录 escalation。loop 不能因为一个外部依赖停摆。
5. **本地模型替代？不推荐**：把同样的问题发给 9070 的 27B 模型 + JSON mode，
   会（a）争抢生产 GPU 的 KV cache——正是本次重构要消除的；（b）拿不到
   校准过的概率分布，置信度三路径（act/quarantine/escalate）失去依据。
   TypeSafe 的价值恰恰是校准的 System One 概率。

## 5. 分阶段落地

| 阶段 | 内容 | 门禁 |
|---|---|---|
| P0 | ~~决策出网豁免；申请 API key；`uv pip install typesafe-sdk`~~ **✅ 完成（2026-09-21）** | 人工批准 |
| P1 shadow | `triage_judgments.py` + 组合规则上线；每日循环里与 agent 并行跑，答案落盘，run-log 记一致率 | 2 周，一致率 ≥ 目标且无漏升级 |
| P2 切换 | L1 主路径切 TypeSafe；agent 路径降为降级方案；评论/STATE 全代码生成 | 一次完整 6h 循环无事故 |
| P3（可选） | iterative-debug 的 failure_mode Choice | 手动工具，随手 |
| P4（L2+ 路线） | Fix 任务经 `a2a` dispatch 给 worker 实现；Maker/Checker 用类型化验证问题 | 沿用 LOOP.md 升级路径（escalation rate < 10%） |

## 6. 参考资料

- 本 skill 方向 + 文档索引：`~/.claude/skills/typesafe-ai/SKILL.md`
- [How to build with System One](https://docs.typesafe.ai/concepts/how-to-build-with-system-one.md)（"keep control flow, deterministic rules, side effects in code"）
- [Choice](https://docs.typesafe.ai/primitives/choice.md) · [Noul](https://docs.typesafe.ai/primitives/noul.md) · [Score](https://docs.typesafe.ai/primitives/score.md)
- [Python SDK](https://docs.typesafe.ai/sdk/python.md)（`typesafe-sdk`，`system_one()`）
- [Composite scoring](https://docs.typesafe.ai/patterns/composite-scoring.md)（原始答案落盘、改阈值不重跑）
- [Confidence](https://docs.typesafe.ai/confidence.md)（三路径）
