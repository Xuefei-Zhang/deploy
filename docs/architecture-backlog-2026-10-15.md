# 架构优化备选清单（Backlog）— 2026-10-15 架构 review 产出

> **状态**：备选池（parking lot），**不是承诺，不排期**。每条候选都过了删除测试、带 file:line 证据；
> 在未来迭代中按依赖顺序取用。触发背景与证据来源见 §1。
>
> **评审方法**：基于 `codebase-design` 词汇（module / interface / depth / seam / adapter / leverage / locality）
> 与 `GLOSSARY.md` 领域口径（checkpoint / served alias / profile / desired-state / REFUSE-TO-MEASURE）。
> 每条候选的删除测试结论 = 「删掉它，复杂度会消失（浅层，删）还是散落到 N 个调用方（有存在理由，深化）」。
>
> 配套可视化报告（含 before/after 图）：`/tmp/opencode/architecture-review-20261015-215526.html`（临时目录，需另行归档）

---

## 1. 背景与触发

2026-10-15 开机事故链（TUI 秒报「部署成功」→ GPU 只有几百 MB → watchdog 拉错模型竞争 → vllm OOM）
暴露的不是单点 bug，而是一类结构问题：**部署拓扑的事实分布在 6+ 处，每处一套自己的逻辑**。
当日已修 4 个 commit（§4），剩下的是「修了这一次、下次仍然会犯」的结构项，即本清单。

热点区域（近 30 commit 频率）：`model-deploy/`、`scripts/watchdog.sh`、`proxy-switch/core/`、`deploy-lib/`、`scripts/perfcheck/`。

---

## 2. 候选清单（按依赖顺序，非按优先级）

### C1 — 补全生成器的产物模型 【Strong · 前置：无】

**证据**
- `model-deploy/generate-artifacts.py:41-54` 产物表只含 5 项；`model-deploy/config.yaml` 不在其中（AGENTS.md 却称其为 generated view）
- config.yaml 有 10 个 profile，`models/*.yaml` 有 14 个 → `deploy list/status/start/stop` 对 6 个真实 profile 瞎（sglang-prod / coder390-eval / nvfp4-prod / qwen35-9b / qwen25-14b-1m / qwen35-9b-deepseek）
- `~/.local/bin` 符号链接不在产物表：实测缺 `sglang_coder390_eval`、`sglang_fp8`；`sglang_qwen38` 指向 `start.sh`（无 stop/status 子命令）
- CLI 包装不在产物表 → 2026-10-15 TUI `isfile` 失败静默降级 `systemctl start`（fork 即返回，零健康门）
- `check_missing_cli_wrappers`（generate-artifacts.py:167-186）三重盲区：端口豁免 9071、只查存在不查契约、查 folder 路径而非 watchdog 实际调用的符号链接
- `NEW-MODEL-GUIDE.md:227-255` 教新人写无 desired-state / 无 register / 无 readiness 的包装（正确的反模板）
- `model-deploy/config.yaml` 的 pgrep 模式已与 YAML 漂移（:250 无端口锚点 vs models/sglang-coder390-mixed-prod.yaml:45；:144/:55 vs qwen38-fp8-prod.yaml:31）

**方案**：产物表补 config.yaml 条目 + 符号链接 + 包装模板渲染；`--check` 验证存在性、符号链接目标、包装生命周期契约（必须 source desired-state.sh、必须调 set_desired_state、必须有 readiness gate）；同步修 NEW-MODEL-GUIDE 的模板。

**收益**：locality（profile 事实只在一个 YAML）；impossible state（缺包装 = CI 红）；deploy 子命令覆盖全 14 profile。

**删除测试**：包装删了则 readiness/state/register 消失 → 逻辑有存在理由，但应只有一份实现，不该 14 份手抄。

**依赖**：无。**建议排在所有部署类候选之前**。

---

### C2 — 唯一身份预言机：checkpoint 而非 served alias 【Strong · 依赖 C1（config.yaml 回归生成器）】

**证据（六套身份判断，全部实测过后果）**
- `deploylib/models.py:66-92` detect_cli_name（YAML pgrep，longest wins）—— 唯一正确的一支
- 各包装自己的 `MODEL_PATH_PGREP` 子串（如 sglang_coder390_mixed:9 `Coder390-EfficientThink` 同时匹配 9070 mixed 与 9071 eval）
- `scripts/watchdog.sh:137` `pgrep ... | head -1` 不看端口 → 双实例时低 PID 赢，可把 live mixed 记成 eval；而 `sglang_coder390_eval` 根本不在 PATH（无包装/无符号链接）→ restart_vllm 对空气执行
- `run-e2e-all.sh:264-286`、`ci-gpu-lifecycle.sh:53-151`、`litellm-register.sh:79-80` 比对 `data[0].id` = served alias → **任何**通过 alias 的模型都能过「verify」（结构性失效：14 个 profile 共用一个 alias `Qwen3.6-27B-FP8`）
- `common/port9070-guard.sh:33-44` grep 阶梯无 sglang/freetoken/coder390 条目 → 落入「unknown process」BLOCKED
- `test-model.sh:68-75` case 阶梯把 coder390 cmdline（含 `Qwen3.8-27B`）映射到 `sglang_qwen38` → 回滚恢复错误的模型
- **TUI 五个位置硬编码 `vllm_fp8`**（deploy-tui.py:1593-1599/1698/1725/1782-1787）：reset/offload/close 在当前 coder390 生产上停/启**另一个模型**，真后端毫发无损
- `tui_topology.py:196-203` 的 root 字段读取是正确做法，但只用于显示字符串，不进任何决策

**方案**：身份 = checkpoint（GLOSSARY 已规定「记录基线一律以 checkpoint 为准」）。唯一检测路径 deploylib.detect_cli_name，watchdog/TUI/e2e/status/baseline 共用；alias 比对全部换成 checkpoint 比对；删 config.yaml 的模式集（回归 C1）。

**收益**：TUI 不再停错模型；restore 校验被恢复的 checkpoint；一个 /proc 扫描、端口锚定、无 head -1。

**删除测试**：detect_cli_name 删了 watchdog 退回硬编码 KNOWN_MODELS（= 2026-10-15 事故本身）→ 保留；config.yaml 的 pgrep 字段删掉 = 删掉第二个漂移中的预言机 → 删。

---

### C3 — 一个验证身份的健康谓词 【Strong · 无硬依赖，宜与 C2 同批】

**证据（17 份「是否健康」实现）**
- `proxy-switch/core/health_check.py:69-87` 与 :110-124 **`check_llama_server` 定义两次**，后者静默遮蔽前者——改前者 = 无声 no-op（dd8738c「全绿但坏了」同款陷阱）
- `health_check.py:20-44` vs :90-107 同端点不同字典形状；且 parse `vllm:time_to_first_second_seconds_sum`（不存在的指标，拼写错误），真名 `..._token_` 在 `perfcheck/telemetry.py:56` 用对了；**拼写错误被 test_health_check.py:56-71 的 fixture 锁死**
- `health_check.py:48-66` check_backend——watchdog 每周期调用的承重谓词——**零测试**，且读到模型名后从不比对（AGENTS.md 记载的「/health 200 但路由错」在此结构上仍可能）
- `tui_topology.py:136-140` docstring 宣称 routing verification 发真实请求；:160-165 代码明确不发，只做模型清单字符串 diff（:168-172）——「路由坏但 alias 对」可通过
- 其余 10+ 处只是 timeout/header 不同的 /health 或 /v1/models ping；`litellm-register.sh:75-127` verify_routing 是唯一发真实推理的
- `run_all_checks`（health_check.py:160-207）对 sglang/freetoken 无 engine 分支 → `all(...)` 空洞为真 → `python3 -m core.health_check sglang-coder390-mixed-prod` 静默 exit 0

**方案**：谓词 = liveness + checkpoint 身份 +（代理在路径上时）真实推理调用。一个 seam：`healthy(profile, expected_checkpoint)`。删死定义、修/删死指标、给承重函数第一批测试。

**收益**：locality（17 种语义 → 1 + 测试）；路由破损变确定红；「修复」不再落进死代码。

**删除测试**：check_backend 不可删（watchdog 承重）但必须有测试；run_all_checks 删（无调用方且空洞为真）。

---

### C4 — 部署生命周期塌缩成一个深模块 【Strong · 依赖 C1】

**证据（一份契约、10+ 实现、6 种预算）**
- 14 个手抄 bash 包装共 2,235 行；同文件 start/stop 体逐字重复；readiness 预算 120/180/300/600s 各自为政（最大偏差 5 倍）
- `qwen35-9b-prod/qwen35-9b` 与 `qwen25-14b-1m-prod/qwen25-14b-1m` **完全无 set_desired_state**（连 desired-state.sh 都没 source）→ stop 后 watchdog 30s 后复活默认模型
- `qwopus:57` / `qwen35b:39` 在 already-running 分支里打印「Not already running」——3 个文件共存的复制粘贴 bug
- TUI：`deploy-tui.py:766-791` subprocess timeout=720 + 自建 600s 门 + `:1054/1715/1727/1861` 四处 inline 状态文件直写；stop_profile 的意图信号 bash -c 返回值被丢弃（:624）
- `model-deploy/deploy:160-204` 无 readiness 等待；`run_legacy` systemd 兜底是纯 pass-through（事故路径）
- watchdog 420s（今晨修）/ model-ready-check 120s（**低于实测 3 分钟冷启**）/ run-e2e-all 180s / ci-gpu-lifecycle 150s / e2e-test restore_wait 180s / deploy-with-safety 300s
- `deploy:131-145` fetch_metrics 只认 `vllm:` 前缀 → sglang 生产上 KV/Running/Waiting 全 N/A
- `deploy:82-92` port_in_use 自认 latent bug（int in str 恒 False，端口守卫实际只靠 start.sh 里的 guard）

**方案**：一个 lifecycle 模块（start/stop/status/wait_ready），预算读 YAML `startup.timeout_seconds`；包装/CLI/TUI/watchdog 四个薄适配器共用同一 seam；包装改为生成式（依赖 C1）。

**收益**：locality（一份 readiness 契约）；leverage（4 调用方 1 实现）；新 profile = 配置而非 150 行拷贝。

**删除测试**：包装整体删除 → readiness/state/register 无处可去（散落各调用方）→ 深化而非删除。

---

### C5 — perfcheck 请求接缝 + 常数去重 【Worth exploring · 无依赖】

**证据**
- `suite.py:152-153/305-308` 三次直调 `P._chat_stream`（私有符号）→ probe 无法改形状；V1 spec（.scratch/spec-v1-bench-framework.md:98）声称的「请求路径接缝」**并不存在**
- suite 接受 port 参数但 `prompt_for_ctx` 仍用模块级 PORT=9070（suite.py:47-48/136）→ 第二端口 profile 静默验证错引擎
- `PORT/BASE/KEY` 6 个模块各自定义（27 个 9070 字面量 / 13 个 perfcheck 模块）；alias/`sk-litellm-proxy` 共 61 处 / 30 文件，全仓仅 tui_topology.py:66 一处可配置
- Prometheus 解析 6 份实现语义不一致（:metrics_gauges 要求 label vs _extract_metric 不要求；telemetry 全量 vs segments 只留 ALL_KEYS）
- SSE 流式客户端 2 份（probe._chat_stream 与 segments._stream_request）；`_warm_tps` 逐字重复；pct 两份索引数学不同；CSV 读取 2 份
- `env_gate.py:357-358` 条件分发 hack（注入源的参数形状靠约定）
- `perfcheck spec` 名义纯经济学、实际默认打 live GPU（measure_alpha 20s 阻塞窗口）；`cmd_report` 靠 redirect_stdout 捕获 cmd_theory 输出（不可测的模块内接缝）
- `export_datasets` 产出的 custom 数据集**没有任何 suite cell 使用**（full 档长上下文仍走 prompt_for_ctx）

**方案**：把请求 seam 做实（注入 suite），port/key/alias 从 profile 配置单一来源；合并指标解析/百分位/CSV 为一份；spec 默认走离线经济学、live 显式 opt-in。

**红线（不可违背）**：ADR-0002（环境门）/0003（双口径）/0004（不可变指纹记录）/0005（社区 bench 为主标尺）四件套原样保留——本候选只动它们下面的接缝。

**收益**：suite 的挂起检测可离线测试；端口 bug 不再靠字面量漂移；「一份事实一个常数」。

---

### C6 — 接通孤儿测试；修 8 个红测；停掉误入离线 job 的活代理探测 【Strong · 无依赖，快赢】

**证据**
- 178 个已收集测试无任何 workflow 运行：deploy-lib/tests（22）、model-deploy/test_tui_topology（9）、test_tui_health（28）、test-cloudcode-simulation（5）、typesafe_smoke、test-litellm.sh/test_proxy_tool.sh/e2e-litellm-comprehensive.sh
- test_tui_topology 是「路由坏但全绿」检测逻辑的**唯一**测试（test_routing_broken_when_proxy_serves_wrong_model）；无人看守
- test_tui_health **8 个测试今天就是红的**：check_litellm_health 已变第三次 HTTP 调用而 mock 只供 2 个；agents 断言 4 个而 tui_topology:71-77 定义 5 个——红得没人看见
- `proxy-switch/tests/test_health_check.py:140-152` 在名为「pure-unit — never touch 9070/15721」的 CI step 里对**活代理**发请求（:151 `check_proxy_health(15721)`）

**方案**：三个孤儿套件入离线 CI（mock HTTP）；8 个红测按当前接口修；活代理论断移到 GPU job；grep-the-source 测试（test_litellm_lifecycle.py 13 个 assertIn）随 C7 删除或改为行为测试。

---

### C7 — 删除死的浅层 【Strong · 无依赖，与 C6 同批做最顺】

**证据（删除测试逐个通过）**
- `proxy-switch/sse-dedup-proxy.py`（282 行，0 引用；duplicate message_start 已由 anthropic/ 前缀修复，issue #11）
- `core/tool_callback.py` + `core/tool_passthrough_middleware.py`（132 行，两个孤儿各自实现同一 Anthropic→OpenAI 工具转换）
- `core/model_mapping.py`（自称「single source of truth」，实际 generate-litellm-config.py 从不 import 它；DEFAULT_MODEL 停留在几个月前的 profile；连累 168 个测试 test_model_mapping + test_resolve_model）
- `deploy-lib/deploylib/state.py`（0 生产调用方；8 个 shell 站点各保留自己的副本）
- `tui_topology.check_cc_switch_proxy`（返回常数，被两个渲染分支养着）
- `health_check.run_all_checks` + `print_health_result` + `__main__`（对 sglang 空洞为真）
- `perfcheck/theory.py` 3 个死函数 + `flops_per_token_for_active` 重复定义遮蔽（:69 vs :141）
- `test_litellm_lifecycle.py`（11/14 测试对脚本文本 assertIn）
- `proxy-switch/deploy.sh:274-277` 死尾（sys.exit 之后，调未定义函数）
- `proxy-switch/watchdog.sh:98-136` 可为已废弃的 cc-switch 代理**生成 systemd unit** 的分支（dd8738c 事故代理的复活路径）
- `proxy-switch/litellm-rollback.sh:58-69` rollback_to_cc 重启的「cc-switch-proxy.service」正是跑 LiteLLM 的那个单元

**方案**：成批删除；各自保留被遮蔽的活的那一半（真 llama 检查、唯一的 _extract_metric）。git 历史即档案，不留替代物。

---

## 3. 建议取用顺序

```
C1（产物模型） ──┬─> C2（身份预言机，config.yaml 回归后删除其模式集）
                └─> C4（ lifecycle 单模块，包装改生成式）
C3（健康谓词）      宜与 C2 同批
C6（测试接线） + C7（删死层）  任意时点可做，快赢簇
C5（perfcheck 接缝）            独立， measurement 迭代开始时做
```

**不变量**：C1..C4 全部落在部署链路上，动之前先读 AGENTS.md「Test Lifecycle」与端口 9070 独占约束；
任何提交保持 `generate-artifacts.py --check` 绿 + CI 离线群绿。

---

## 4. 已落地，不要重复做（2026-10-14/15 四个 commit）

- `723665e` proxy：output_config.effort 不兼容 → 500 retry 风暴（hook 归一化 + 12 单测 + CI）
- `f2d101e` deploy：TUI 启动就绪门（600s）/ stop 意图信号 / 补齐 coder390-mixed 与 sglang-prod 包装 / watchdog 三修（KNOWN_MODELS 改 deploylib 派生、detect 改 cmdline 匹配、activating 单元补 coder390）/ pgrep 四模式去歧义 / 碰撞检测尾随空格盲区 / CLI 包装存在性门禁 + 6 单测
- `5fd2bd4` 开机默认 → sglang_coder390_mixed（systemd enable/disable + 两处 DEFAULT_MODEL）+ watchdog 恢复预算 120→420s + BOOT_GRACE 300→420
- `0752640` 补提交 coder390-eval 的 proxy profile 产物

---

## 5. 附：30 分钟级快赢（不属于上述任一候选，单独捡）

| 项 | 位置 | 动作 |
|---|---|---|
| `sglang_fp8` 符号链接缺失（其 cli_name 在 watchdog 恢复词表内） | `ln -sf ~/deploy/sglang-prod/sglang_fp8 ~/.local/bin/sglang_fp8` | 一行 |
| `litellm-register.sh` 被当脚本执行（实为 source-only 库），两处静默 no-op 成功 | `scripts/test-model.sh:243`、`model-deploy/test-qwen38-switch.py:85` | 改 source |
| qwen35-9b / qwen25-14b-1m 包装无 desired-state（stop 即被复活） | 两包装头部 | source + set_desired_state |
| qwopus/qwen35b 包装 already-running 分支打印错文案 | :57 / :39 | 删一行 echo |
| proxy-profile.j2 渲染 `"metrics_prefix": "None"` 字符串（应为 null） | `model-deploy/templates/proxy-profile.j2:12` | default 过滤器 |
| proxy-switch/deploy.sh 死尾 + litellm-rollback.sh 回滚错单元 | 前述 C7 证据 | 随 C7 |
| `Movie on 10-14-26 at 5.04….mov` 躺在仓库根目录 | repo root | 移出或 .gitignore |

---

## 6. 红线（取用任何候选时仍有效）

- **ADR-0002**：环境不达标 REFUSE-TO-MEASURE，不出污染数字（C5 不得绕过 env gate）
- **ADR-0003**：per-request 与 aggregate 两个口径必须同时给
- **ADR-0004**：基线带指纹且不可变，指纹不匹配判 STALE-BASELINE 而非 NEUTRAL
- **ADR-0005**：社区 bench serve 为主标尺，四件套纪律套在外面
- **端口 9070 独占**：任何重启走 AGENTS.md Test Lifecycle（Phase 1 记录/停止 → Phase 2 硬超时 → Phase 3 恢复）
- **词汇**：架构讨论用 codebase-design 词汇表；数字口径用 GLOSSARY.md；profile 身份一律 checkpoint 优先
