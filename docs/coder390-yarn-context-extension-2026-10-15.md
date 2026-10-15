# Coder390 + YaRN 长上下文扩展：技术判断与修复路径

> 日期：2026-10-15
> 范围：Qwen3.8-27B-Coder390 NVFP4 W4A4-W8A8 + DFlash2，SGLang 生产 profile 及隔离评估 profile
> 当前结论：**架构上没有 YaRN 冲突；当前阻塞点是本机 SGLang 的 composite-config 覆盖路径未验证，以及 512K/1M 的模型质量、显存与时延尚未验收。本文是研究与实施设计，不代表生产已启用。**

## 1. 执行摘要

Coder390 的语言模型配置沿用 Qwen3.8-27B 的混合 GDN/mRoPE 架构，原生上下文为 262,144。YaRN 修改 RoPE 的位置映射，不与 NVFP4/FP8 混合权重或 DFlash2 投机验证天然互斥。Qwen3.8 上游资料将 YaRN 列为长上下文扩展方式，SGLang 的 Qwen3.8 cookbook 也将 1,000,000 列为可扩展目标。

因此，“Coder390 的技术栈不适合 YaRN”不是现有证据支持的结论。更准确的判断是：

- **模型/引擎能力：**同族架构具有官方长上下文路径；Coder390 自身的 1M 质量仍未证明。
- **配置正确性：**本机 SGLang 版本 `e00930c54` 的通用 `--json-model-override-args` 对 `text_config.rope_parameters` 存在风险，不能仅凭服务启动或 1M context-length 宣告 YaRN 生效。
- **资源：**1M 单请求需认真规划 KV 与 GDN 状态池。FP8 KV 是优先评估项；并发满长请求能力不能从单请求可装载推导。
- **生产策略：**先在隔离配置上验证 RoPE 生效和准确性，再比较 512K 与 1M；不得直接修改现役 9070 profile。

## 2. 项目现状（仓库事实）

- `model-deploy/models/sglang-coder390-mixed-prod.yaml` 与 `sglang-coder390-eval.yaml` 当前均设 `context_length: 262144`，并注释记载 2026-10-14 保持原生长度的决定。
- `docs/coder390-perf-report-2026-10-14.md` 的上下文性能曲线实际测到 200K；1M 的 ITL、prefill、KV 数字均为外推，1M 质量未测试。
- Coder390 本地 `config.json` 的 text config 包含：`max_position_embeddings=262144`、`num_hidden_layers=64`、`full_attention_interval=4`、`num_key_value_heads=4`、`head_dim=256`，RoPE 参数含 `mrope_interleaved=true`、`mrope_section=[11,11,10]`、`partial_rotary_factor=0.25`、`rope_theta=10000000`、`rope_type=default`。
- 本机 SGLang 是开发构建 `0.0.0.dev100+gace731417`，源码 commit `e00930c54`。`python/sglang/srt/utils/hf_transformers/config.py:get_config()` 仍用浅层遍历将 override 赋给顶层配置或已有子对象；该版本没有上游 PR #27983 中的 `apply_model_override_args`。
- 同族 vLLM profile `model-deploy/models/qwen38-fp8-prod.yaml` 已采用 1,048,576、YaRN factor 4、FP8 KV；这是同族可行方向的项目先例，不是 Coder390/SGLang 的兼容性或质量证明。

## 3. 能力边界：支持、兼容、不等于验收

| 命题 | 证据与判断 |
|---|---|
| Qwen3.8 原生支持 262K，推荐 RoPE scaling 处理超长文本 | Qwen 官方模型卡；支持模型族层面的扩展方向 |
| SGLang 有 Qwen3.8 专用部署与 1M 扩展指引 | SGLang 官方 Qwen3.8 cookbook；表明引擎/模型家族有对应路径 |
| Coder390 1M 已通过质量测试 | **没有证据**。项目报告仅实测到 200K；社区微调版的训练数据/长上下文校准也不能由 base checkpoint 替代 |
| 当前本机 SGLang 的任意 JSON override 都能正确设定 YaRN | **不成立/未验证**。本机源码与上游记录均提示 composite `text_config` 有浅层覆盖风险 |
| YaRN 与 DFlash2/NVFP4 架构冲突 | **无证据支持**。它们影响不同环节；但组合性能和准确性仍须实测 |
| `--context-length 1000000` 成功启动即表示 YaRN 生效 | **错误**。SGLang 可允许更长 context，但必须确认被模型读取的 text config 与实际 rotary 实现使用 YaRN 参数 |

SGLang 的 `SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN=1` 只放行高于 checkpoint 推导长度的 context 请求；该开关本身**不会**把 native RoPE 转成 YaRN。必须同时解决正确的 RoPE 配置覆盖。

## 4. KV cache 容量量级

SGLang Qwen3.8 cookbook 给出的文本架构为 64 层中 16 层 full attention，GQA 4 KV heads、head_dim 256；48 层 GDN 的状态池是另一项固定/并发相关成本。按 attention KV 每 token 约 32.8 KB（FP8）或 65.5 KB（BF16）计算：

| 序列长度 | FP8 full-attention KV 估算 | BF16 full-attention KV 估算 |
|---:|---:|---:|
| 262,144 | 约 8 GiB | 约 16 GiB |
| 524,288 | 约 16 GiB | 约 32 GiB |
| 786,432 | 约 24 GiB | 约 48 GiB |
| 1,000,000 | 约 30 GiB | 约 61 GiB |
| 1,048,576 | 约 32 GiB | 约 64 GiB |

这是纯 attention KV 的几何估算，不是完整运行时占用；还需为权重、DFlash 草稿、GDN state pool、临时激活、allocator、预填充和其他 GPU 使用者留空间。不要把“FP8 KV 单条 1M 的原始量级可估算”误写成“1M 并发已安全”。BF16 KV 明显更昂贵；优先从 FP8 KV 的单请求模式评估。

## 5. 可行的配置修复路径（按推荐顺序）

### 路径 A（推荐）：隔离的模型配置 overlay，不改原始 checkpoint

建立仅用于评估的新目录；权重与 tokenizer 文件只读复用/符号链接，使用独立 `config.json` 副本。修改前保存原始 config 的 SHA256，并对比 JSON diff。仅在 `text_config.rope_parameters` 中覆盖 YaRN 所需字段，保留 checkpoint 现有 mRoPE 字段：

- 保留 `mrope_interleaved`、`mrope_section`、`partial_rotary_factor`、`rope_theta`；
- 设 `rope_type: yarn`、对应 factor（512K/768K/1M 候选分别 2/3/4）以及 `original_max_position_embeddings: 262144`；
- 让 server `context_length` 与目标长度严格对应；按 SGLang 的要求显式放行超过 checkpoint 长度的 context；
- 启动后离线/在线检查已加载 HF text config 和 rotary embedding 类型/参数，并确认长度边界请求确实按该配置执行。

这是最小 blast-radius 方案：不改源模型目录、生产 YAML 或全局 SGLang 包。限制：文件 overlay 的路径/权重链接方式必须先验证 SGLang 与 Transformers 都能按预期加载；overlay 只适用于专用 eval profile，不能隐式成为生产默认。

### 路径 B：回移上游修复到隔离 SGLang 工作树

对本地 SGLang 开一个独立 patch/worktree，审查并只回移相关配置合并逻辑（递归进入语言子配置、partial RoPE dict 与 checkpoint 键合并、保留 config 对象身份），运行受影响的配置单测，再在模型评估实例验证真实 dispatch。不要直接改共享 `~/.venv` 中的安装，也不要 cherry-pick 后未经审查就用于生产。

上游 PR #27983 当前未合并；其 PR 描述中的 86 个 CPU/config tests 不是本机 Coder390 完整服务测试或长上下文 benchmark。只有上游合入、版本发布且本地升级通过回归后，才可重新评估直接使用新版。

### 路径 C：等待上游合入并升级 SGLang

升级到包含修复的正式 commit/release，确认 `get_config()` 行为与 PR 目标一致后再执行模型配置验证。好处是减少项目私有 patch；风险是新版本会同时改变 SGLang、Transformers、FlashInfer 等依赖面，需扩展回归。**当前 PR open，不能假设某个发布日期/版本已含该修复。**

### 不推荐：只传 context-length，或只用不验证的 JSON override

- 单独提高 `context_length` 可能触发拒绝启动，也可能借环境开关运行超过 native 长度；这不是 YaRN。
- 在当前 SGLang 源码上，嵌套 dict 可能替换 text_config 对象/丢失模型配置；父级平铺字段也可能没有进入模型读取的 text config。
- 不保留 mRoPE 字段的整体替换可能改变多模态位置编码，导致文本似乎可用但图像/视频路径异常。

## 6. GitHub issue / PR 追踪链接

以下状态按 GitHub API/页面于 2026-10-15 核对。closed 表示 issue 生命周期结束，不自动代表相关缺陷已合入特定安装版本。

1. **[sglang/sglang#27974](https://github.com/sgl-project/sglang/issues/27974)** — composite/VLM 的 `text_config` 中 RoPE 覆盖可能静默无效；嵌套 form 曾导致启动异常。**状态：closed**；关联修复提案见 #27983。最直接对应路径 A/B 的根问题。
2. **[sglang/sglang#27983 (PR)](https://github.com/sgl-project/sglang/pull/27983)** — 对上述配置路径的修复提案：对子 config 递归、partial RoPE 合并并保留 mRoPE 等 checkpoint 键。**截至 2026-10-15：open、未合并**。PR 自述 CPU 配置/rotary correctness tests 通过，不构成全模型服务/性能验证。
3. **[sglang/sglang#33505](https://github.com/sgl-project/sglang/issues/33505)** — `--json-model-override-args` 不递归更新配置的报告；涉及 Qwen3.6/NVFP4 与 Yarn 参数。**状态：closed（inactive）**。与本机浅层覆盖机制相关；按页面不能推断问题已经在本机修复。
4. **[sglang/sglang#41227](https://github.com/sgl-project/sglang/issues/41227)** — Transformers v5 下 `rope_scaling` 覆盖替换 `rope_parameters` 后丢失 `rope_theta` 的报告。**状态：closed**。用于说明 partial override 必须合并并检查 rotary base；该 issue 的模型不是 Coder390。
5. **[sglang/sglang#38793](https://github.com/sgl-project/sglang/issues/38793)** — Qwen3.8-Flash-Next 的多卡启动失败报告。**状态：closed**；涉及特定 H20/CUDA graph 场景，不是 YaRN issue，也不能作为 Coder390 1M 已验证的证据。列在此仅作相邻的 SGLang/Qwen3.8 运行风险参考。

## 7. 官方与项目来源

### 官方/上游

- [Qwen/Qwen3.8-27B 模型卡](https://huggingface.co/Qwen/Qwen3.8-27B) — 原生上下文与长上下文 RoPE scaling 建议（HF 站点在本次抓取环境出现 TLS 抽取问题；相关事实用下方可读取的 SGLang 文档交叉核对）。
- [SGLang Qwen3.8-27B cookbook](https://lmsysorg.mintlify.app/cookbook/autoregressive/Qwen/Qwen3.8-27B) — 模型架构、1M extensibility、FP8/BF16 KV 每 token 量级、SM120 backend 建议及 DFlash2/Mamba 参数关系。
- [SGLang server arguments](https://docs.sglang.ai/advanced_features/server_arguments.html) — `--context-length`、KV dtype 和内存配置参数定义。
- [Issue #27974](https://github.com/sgl-project/sglang/issues/27974) / [PR #27983](https://github.com/sgl-project/sglang/pull/27983) — composite config 的 RoPE 覆盖语义与提议修复。
- [Issue #33505](https://github.com/sgl-project/sglang/issues/33505) / [Issue #41227](https://github.com/sgl-project/sglang/issues/41227) — shallow override 和 partial RoPE 字段丢失案例。

### 项目文件

- `model-deploy/models/sglang-coder390-mixed-prod.yaml`
- `model-deploy/models/sglang-coder390-eval.yaml`
- `model-deploy/models/qwen38-fp8-prod.yaml`
- `docs/coder390-mixed-nvfp4-deployment-research-2026-10-14.md`
- `docs/coder390-perf-report-2026-10-14.md`
- 本机 SGLang：`/home/xuefeiz2/3rd/llm_inference/sglang/python/sglang/srt/utils/hf_transformers/config.py`，commit `e00930c54`（本机只读检查，未修改）。

## 8. 下一步决策门

进入 512K/1M GPU 验收前，先完成路径 A 或 B 的 CPU/config correctness 检查，并满足以下全部条件：

1. 原始权重/config 不被改写；overlay 可复现且 JSON diff 仅触及目标 RoPE fields。
2. 服务日志/诊断明确表明目标 text config 的 RoPE 类型为 YaRN，并保留所有原始 mRoPE 键。
3. 配置读取测试证明 native 262K 与扩展 factor 的计算关系和 max context 一致；负测试证明仅提高 context_length 而未设置 YaRN 会被识别为错误配置/被拒绝。
4. 通过后再按 `docs/coder390-long-context-acceptance-2026-10-15.md` 依序评估 512K，再评估 1M。
5. 任一配置正确性门失败，停止 GPU 长上下文测试；不接受“server ready”或短请求成功作为替代证据。
