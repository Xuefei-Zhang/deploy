# Coder390 + YaRN 长上下文验收方案：512K 与 1M

> 日期：2026-10-15
> 被测对象：Qwen3.8-27B-Coder390 NVFP4 W4A4-W8A8 + DFlash2，SGLang
> 状态：**计划/验收规约，尚未执行 GPU 测试；不是部署批准。**
> 技术前置与 issue 链接：[`coder390-yarn-context-extension-2026-10-15.md`](coder390-yarn-context-extension-2026-10-15.md)

## 1. 目标与非目标

目标是回答两个问题：

1. 在 96GB RTX PRO 6000 Blackwell 上，Coder390 是否可正确、稳定地服务 512K 与 1M 上下文？
2. 扩展窗口是否真的能让 agent 找到远端信息、维持长任务质量，代价（首 token 等待、decode、显存/并发）是否可接受？

本方案不会预设“1M 必须上线”，不会将服务启动成功、`/v1/models` 返回 200 或单次短请求当成长上下文验收，也不修改生产 profile/agent compact 阈值。没有通过验收前，生产仍维持当前已配置窗口与调用侧纪律。

## 2. 当前基线与容量前提

- 生产模型当前使用 SGLang Coder390 profile `sglang-coder390-mixed-prod`；服务端配置 `context_length: 262144`，端口 9070，代理 15721。
- 隔离 eval profile `sglang-coder390-eval` 使用 9071，但 GPU 仍是同一张卡；不同端口不代表 GPU 隔离。当前 eval profile 的 `mem_fraction_static: 0.38`、disable decode graph，原本针对最长 32K 学术 benchmark，不适合直接视为 512K/1M 的内存或性能 profile。
- 生产 profile 的模型权重约 22.8 GB，DFlash 草稿约 2.4 GB；实际运行还需 GDN state pool、KV、workspace 与运行时余量。
- 按 16 个全注意力层、GQA 4、head_dim 256 算，原始 full-attention KV 约为 FP8 32.8 KB/token、BF16 65.5 KB/token：512K 一条序列约 16/32 GiB，1M 约 30.5/61 GiB（FP8/BF16）。这不是完整显存预算。
- **优先评估 FP8 KV。** 当前 eval 的 0.38 显存 fraction 不满足 1M FP8 的 KV 粗略量级，开始测试前必须基于实际显存、权重驻留、GDN 状态池、DFlash verify buffer、prefill workspace 制定新的 eval-only memory 配置，并验证真实 KV pool 可容纳目标长度。不能把 fraction 静态值本身作为容量证明。

## 3. 固定测试配置和记录要求

### 3.1 每一档需固定身份

每个 run 记录并归档：

- checkpoint 路径、`config.json` 与权重 manifest SHA256；overlay SHA256、JSON diff；
- SGLang commit/version、Transformers、PyTorch、CUDA、FlashInfer、驱动；GPU 型号/空闲显存、主机 RAM/swap；
- `context_length`、YaRN factor、KV dtype、`mem_fraction_static`、`mamba_full_memory_ratio`、`mamba_radix_cache_strategy`、DFlash block/draft tokens、chunked prefill、CUDA graph 状态、最大并发；
- tokenizer 名称与版本、prompt token 数（必须由本 checkpoint tokenizer 精确计数）、completion token 上限、实际 completion token 数；
- temperature/top_p/top_k/seed/thinking/tool-parser，是否启用 prefix/radix cache，冷/热状态；
- 所有请求的 TTFT、prefill tok/s、ITL/TPOT、端到端耗时、返回 token 数、HTTP 错误、OOM、重启、GPU/RAM 峰值；
- DFlash draft/accepted token counter 的窗口差分和接受长度；计数差分为 0 时先按“speculation 未证明生效”处理，不得引用 DFlash 性能结论。

测性能时关闭共享前缀缓存或为每次 run 明确标识冷/热两种口径；正确性可独立测缓存。随机种子与数据集固定，A/B 用相同 prompt、相同输出上限、相同服务配置除上下文参数外不变。每个性能单元至少 3 次取中位数和范围，不混合生产负载的样本。

### 3.2 数据集与位置覆盖

新增的长提示数据应使用本机 Coder390 tokenizer 精确计数，并冻结 SHA256/manifest；不要改写项目现有冻结 fixture `fixtures/bench/ctx170k.txt`。若从现有 170K fixture 制作扩展样本，必须记录拼接/扩展规则，且真实 needle 答案必须唯一、可独立校验；纯重复填充的样本不能充当质量基准。

每个目标长度至少包含：

1. **位置定位单针**：唯一 ID/事实各放在约 5%、25%、50%、75%、95% 的输入位置；每次单问，要求逐字返回唯一 ID 和 associated fact。
2. **多针组合**：在至少 5 个分散位置放 5 个无歧义条目；询问全部条目、顺序或跨位置关联，答案必须完整，不允许只命中末尾。
3. **诱饵/干扰控制**：提供近似但错误的 decoy ID/事实，核对没有误取、混淆和凭空补写。
4. **长文综合**：基于多段远距离材料回答带引用位置的综合题；至少一半相关证据位于 262K 之后（512K/1M 才能验证扩展部分）。
5. **长代码库任务**：将文件/接口/错误证据分散到不同位置，让模型定位依赖并回答实现约束或指出矛盾；由固定 rubric/人工核对，不以文风判断。
6. **生成与收敛**：Coder390 的 reasoning convergence / coding task 各一组，确认扩展 prompt 下能给出最终答复而非只复述材料或持续思考。

各任务均配 200K 或更短的等价控制组，以区分一般模型错误与扩展位置错误。needle 用确定性短输出、temperature=0、禁止外部工具，避免工具执行污染检索判断。生成型质量题用相同模型参数和盲化 A/B 文本判分。

## 4. 阶段 0：配置正确性门（512K 与 1M 共用，必须先过）

在动用 GPU 跑长 prompt 前，先在独立 overlay / 隔离 SGLang 工作树通过 CPU/config checks：

1. 原始 checkpoint 配置和权重哈希未改变；配置 diff 只涉及 `text_config.rope_parameters` 的 YaRN 字段和必要的 context metadata。
2. 原有 `mrope_interleaved=true`、`mrope_section=[11,11,10]`、`partial_rotary_factor=0.25`、`rope_theta=10000000` 均保留；`rope_type=yarn`、`factor`、`original_max_position_embeddings=262144` 与目标档一致。
3. 被 SGLang 实际选为 language/text config 的配置中可见上述完整参数；不是只在父级 HF config 看见。
4. rotary 初始化 dispatch 到 YaRN/M-RoPE 兼容实现，能打印/检查实际最大 cache positions；factor 与目标长度计算相符。若现版本没有可观测 introspection，先加仅用于测试的检查点/离线 config assertion，不以服务健康端点代替。
5. 负测试：不启用 YaRN、只调大 context 时应明确拒绝或被测试判失败；阻止“请求长度接受了但 RoPE 没扩展”的静默错误。
6. 配置 parse、rotary 构造单测成功后，才允许申请 GPU 窗口。

**失败处理：**任一参数丢失、仍为 native RoPE、overlay 修改了原模型、无法证实 rotary 类型或版本不兼容，立即停止；不继续压力测试，也不升级服务端配置。

## 5. 阶段 1：512K 验收（factor 2）

### 5.1 启动与容量

- 目标 `context_length=524288`，YaRN `factor=2.0`，RoPE 原始长度 262144，FP8 KV。
- eval 专用 profile 在 SoT YAML 里配置；先用实际 allocator/log 证明可分配目标 KV，再发长请求。`mem_fraction_static`、GDN memory ratio、请求数需根据实测 KV pool sizing 调整，不能照抄短 benchmark 的 0.38。
- 初始最大并发 1；先不跑多满长并发。验证 1 条 512K 请求可驻留并能正常完成后，再评估 2 个短/中长度混合请求及队列行为。
- 保持同一目标权重、DFlash 参数、FlashInfer backend、mamba dtype 等生产相关设置。若为诊断而改变其中任一项，另开独立 cell，不与主结果混写。

### 5.2 功能与正确性

1. 完成 4.0 配置门；服务启动后检查 checkpoint 身份、实际 context 和 RoPE 参数。
2. context 边界请求：`prompt_tokens + max_completion_tokens` 分别略低于 524288、恰好到 524288 和超过上限；低于/等于应按接口契约处理，超过必须返回明确 4xx，不允许后台截断后报成功。
3. 先做 300K 左右 smoke，再做精确 512K 含输出预算的完整输入。逐档真实 tokenizer 计数，不能用字符数代替 token 数。
4. 单针位置 5 点至少各 10 次（含随机化位置/ID）；建议通过线：**50/50 精确命中**。多针至少 20 组，所有条目精确命中、零 decoy 混淆；建议通过线 **20/20 全部正确**。
5. 长文综合与代码库任务至少各 20 组盲评；正确性不得比同提示内容的 200K/native 控制组下降超过 5 个百分点，并且无关键事实/引用错误。样本数或 rubric 不足时只标“探索性”，不做通过结论。

### 5.3 性能与稳定

- 分开记录冷前缀与 warm prefix；冷 512K 单请求至少 3 次，输出预算固定（先短 16–64 token 测长 prompt，再做 256–512 token 实际 decode）。
- 记录 prefill tok/s、TTFT、ITL/TPOT、总时长、显存峰值、KV 使用率、GDN 状态池、DFlash 接受长度、温度/功耗及错误日志。
- 上下文增长应无未解释的 hang、服务 crash、CUDA error、OOM、NaN、空输出或错误模型身份。重复请求不得使可用 KV pool 泄漏或持续下降。
- 测试硬门沿用项目规约：有数据的单请求 180s 无首数据为硬失败；**每个模型启动/单次测试 invocation 设置 300s 硬 timeout**，超时后必须执行恢复。将大矩阵拆成有界的独立 cell，不得移除 timeout 来让单次测试“等到成功”。长 prompt 预计可能触发 180s 无首数据门或 300s invocation timeout，应如实记为失败/超时。
- 把 512K 与已测 200K 曲线对照。建议运维通过线：冷首响应 ≤180 秒（项目硬失败上限），无故障重复 3 次；decode 单请求热态持续可测且无逐步退化。若业务需要更紧的 TTFT，则由调用侧/负责人在测试前写明更严格阈值，不能事后移动门槛。

### 5.4 512K go/no-go

**Go 到 1M**：阶段 0 全过；512K 功能/针检索通过；无 OOM/hang/crash；至少 3 次完整冷请求在 180 秒硬门内；结果可重现；FP8 KV 长上下文质量满足规定控制组差值。否则暂停 1M，记录具体失败项；可尝试修正 eval 专属容量参数后从该阶段重跑，不改生产。

## 6. 阶段 2：1M 验收（factor 4）

只有 512K Go 后开展。目标长度统一按 `1,048,576`（2^20）tokens 定义；不要在文档和服务参数中把十进制 1,000,000 与 1,048,576 混称不注明。

### 6.1 启动与资源

- 目标 `context_length=1048576`，YaRN `factor=4.0`，`original_max_position_embeddings=262144`，FP8 KV。
- 最大并发先设为 1；明确输出预留。例如 `max_completion_tokens=2048` 时，prompt 必须不超过 1,046,528 tokens，另为 HTTP/chat template/多模态展开保留 tokenizer 对账余量；对单请求硬顶以服务 tokenizer 最终输入计数为准。
- 当前 eval profile 的 0.38 静态显存比例不能直接用于 1M：FP8 attention KV 原始估算约 30.5 GiB/请求，不含其他池。需要调高到能满足单请求的 eval-only 显存预算，同时为权重、GDN/DFlash 状态、激活、allocator 与系统留足实际空余；若无法同时装下，结论是“本机配置下不支持目标”，不是改成 BF16 或隐藏 OOM。
- 不允许在生产负载活动时运行满长 1M 试验并宣称性能。9071 与 9070 共 GPU，可能争显存带宽、显存和 SM；若需判断生产级速度，须在经确认的维护窗口内按项目生命周期切换并恢复生产模型。

### 6.2 分层长度 ramp

不直接从短 prompt 跳到 1M。每步确认前一步无错误；出现 OOM/硬超时即停止扩长：

1. 300K/接近 native boundary；
2. 400K（检查超过 262K 后位置质量）；
3. 512K（复核阶段 1）；
4. 768K（中间点，factor 3 的独立配置 cell）；
5. 1,000,000 十进制 tokens；
6. 1,048,576 tokens（目标服务上限完整占用测试，输出 token 预算需另行预留）。

factor/context 组合必须一致：512K factor 2、768K factor 3、1M factor 4；中间档用于定位质量/性能拐点，不是把 factor 任意固定为 4 后省略核查。

### 6.3 质量覆盖

- 重做 5 点单针与多针组合；1M 下至少 50 个不同位置单针、20 组多针，必须覆盖 262K、512K、768K、950K 之后区域。
- 建议严格检索门：单针 **50/50** exact match；多针 **20/20** 完整且无 decoy 混淆。任何一次错误都先重复并分类；若复测仍有一例可重现扩展区漏检/错检，不通过检索门。
- 长文综合与长代码库题各不少于 20 组；至少 10 组关键证据只在 262K 后，至少 5 组跨越 512K 前后；盲评 rubric 预先冻结。与 200K/native 对照相比，准确性下降 ≤5 个百分点且不能出现系统性的后段位置退化；关键业务任务应 0 critical errors。
- 压力测试“1M prompt + 2048 completion”不等于质量集；边界满长可以用埋入随机唯一 ID 的非生产 synthetic document，不能把纯填充结果计入自然任务质量。

### 6.4 性能、稳定性及操作门

- 至少 3 次冷 1M prompt、3 次 warm/prefix 命中 1M prompt；每次都记录 actual token count、TTFT、prefill tok/s、ITL、总时长和 GPU/RAM 峰值。完成一组短输出（16–64 tokens）隔离 prefill 与完整较长输出（256–512）观察 decode。
- 项目硬门：单请求 180 秒无首数据判硬失败；**每个模型启动/单次测试 invocation 用 300 秒硬 timeout**，超时后按测试 lifecycle 恢复。把 matrix 拆成独立的有界 cell；因 1M 预填充等待而超过硬门，记录为不通过/超时，不能删除 timeout 或伪造 PASS。
- 无 OOM、CUDA illegal access、scheduler crash、API 400（合法 token 预算内）、意外截断、输出空缺、重复挂起、watchdog kill。达到长度时 sequence length/cache/scheduler logs 必须与请求 tokenizer 计数对齐。
- DFlash 成功/速度报告必须以 draft 与 accepted token counter 非零且算术一致为条件；同时比较同一 1M 请求的 DFlash on/off（如安全、资源允许）各至少 3 次。若 DFlash 在长序列接受长度显著下降，需据实报告 decode 性能，不因短上下文收益保留结论。
- 评估多请求容量只在单请求 1M 完整通过后进行：先 2×256K 或 2×512K，再考虑 2×1M；每一步都单独校验总 KV 和 GDN state pool。不得一开始配置 8 并发 1M。

### 6.5 1M go/no-go

**Go（可考虑提生产变更，仍需单独审批）**：全部 config correctness 门通过；1M 的实际 tokenizer 边界、预填充和输出正确；长位置检索达标且综合任务无关键错误；3 次冷请求都在硬门内完成；没有 OOM/hang/服务错误；FP8 KV 的真实 pool/并发余量有日志证据；使用的 SGLang 配置修复/版本可审查和复现。所有客户端仍需另外调整 compact/max completion 预算，才会实际使用新窗口。

**No-go**：任一 RoPE 配置不能证明、后段 needle 重现失败、严重准确性退化、需要 BF16 才加载但内存无法留余量、冷首数据超过 180 秒、完整请求超过总硬超时、服务不稳定、DFlash 路径异常或内存计量不可信。回退目标为现行 256K profile/config，不删除 overlay/结果记录，不影响数据或源 checkpoint。

## 7. GPU 测试的强制生命周期与授权边界

项目规定模型部署测试前检查 9070 当前模型、记录恢复目标、得到生产操作所需授权、验证可安全开始；每个模型启动/单次测试 invocation 必须有 **300 秒硬 timeout**，结束后无论成功失败均卸载测试模型、确认端口状态、恢复原模型并验证健康。将长矩阵切为独立有界测试 cell，每个 cell 都执行同一恢复规则。

- **不要把 9071 当作硬件隔离。** 共卡并行只可用于经过明确批准的低负载 smoke，不能做独占性能/TTFT 结论；1M 容量测试必须确认 GPU 余量与现有请求影响。
- 如果必须切换 9070：先检查端口、model identity、proxy 15721 和当前运行状态；记录真实 restore profile。按 AGENTS.md 的授权要求获得确认后再 stop/start。设有 `trap`/finally 的 restore 流程，硬 timeout 结束后仍执行恢复；恢复成功要检查原模型身份、实际数据面请求与 proxy routing。
- 若一开始就没有获准执行 GPU 生命周期操作，则只完成离线配置/fixture 构造，不触碰任何服务；文档和报告标记“未运行”。
- 真实测试窗口期间记录开始/结束时间、restore target、测试 profile、return code、日志路径、恢复健康证据；无恢复证据不得称该轮完成。

## 8. 预期产物与报告格式

每一档一个不可变 run record，放到现有 perfcheck 运行记录体系或专用 `reports/bench/long-context/`（实施前确认项目当前的 JSON schema/记录入口；不要手工编辑既有 runs.jsonl 基线）：

1. 环境/模型/config 指纹；
2. RoPE 配置完整 JSON 与 source checksum；
3. 每个任务的 token 数、needle 位置、gold answer、prediction、判分和引用；
4. 冷/热 TTFT、prefill tok/s、ITL、completion tok/s、总延迟、GPU/RAM/KV 状态、DFlash counters；
5. 每个硬门 PASS/FAIL/REFUSED/NOT-RUN，不允许缺样本当成通过；
6. No-go 原因与回退/恢复记录；
7. 最终给两种口径：长请求用户体验（per-request latency/token/s）与容量（aggregate throughput/并发），不能只报其中一个。

## 9. 主要来源

### 项目一手证据

- `AGENTS.md`：9070/15721 生产边界、测试生命周期、超时、恢复和端口约束。
- `model-deploy/models/sglang-coder390-mixed-prod.yaml`：现行 262K Coder390/DFlash2 配置、显存/状态池和 CUDA graph 设置。
- `model-deploy/models/sglang-coder390-eval.yaml`：9071 短基准隔离 profile（`mem_fraction_static: 0.38`、关闭 graph；不应直接用于满长上下文）。
- `docs/coder390-perf-report-2026-10-14.md`：200K 实测曲线与 1M 未验证外推；冷 prefill / DFlash 数据。
- `scripts/perfcheck/suite.py`、`scripts/perfcheck/fixtures.py`、`tests/test_perfcheck_suite.py`：现有 frozen 170K fixture、needle 正确性、hard-failure / timeout / baseline 记录设计。

### 上游/官方

- [Qwen3.8-27B model card](https://huggingface.co/Qwen/Qwen3.8-27B) — native 262K 与 RoPE scaling 建议。
- [SGLang Qwen3.8 cookbook](https://lmsysorg.mintlify.app/cookbook/autoregressive/Qwen/Qwen3.8-27B) — 1M extensibility、16 attention layers、FP8/BF16 KV/token 量级、GDN state 和 DFlash 参数。
- [SGLang server arguments](https://docs.sglang.ai/advanced_features/server_arguments.html) — `--context-length`、KV dtype、memory 参数。
- [SGLang #27974](https://github.com/sgl-project/sglang/issues/27974)、[#27983](https://github.com/sgl-project/sglang/pull/27983)、[#33505](https://github.com/sgl-project/sglang/issues/33505)、[#41227](https://github.com/sgl-project/sglang/issues/41227) — composite config 与 RoPE partial override 风险；截至本文日期 PR #27983 未合并。
