# Coder390 链路启用 1M 上下文：实施构架与验证方案

> 日期：2026-10-19 · 机器：xuefeiz2-server · 服务：`sglang-coder390-mixed` (9070) + `cc-switch-proxy` (15721)
> 状态：**代码已实现（一条新的 1M 链路 + 门 0 配置门 + 回归测试），尚未执行任何服务变更**。本文不改生产 profile、不改 agent compact 阈值、不做 GPU 长上下文测试，**没有 offload 现役 coder390**。
> 被这套方案的对象是**当前在役的 SGLang + DFlash2 链路**，不是 HANDOFF-9070 所描述的旧 vLLM 链路。
> 实现落地为**生产链路的同级兄弟** `sglang-coder390-1m-prod`（同端口 9070 + 端口互斥守卫，见 §3.5），与生产 profile 的差异**只有 1M 相关的那些位**（干净的 A/B 单变量）。
> 本次会话新增的两个发现（原文没有，实测踩到）：**§3.4 草稿 config 被 override 污染的实测确认**、**§3.6 同模型同端口下的链路身份消歧**。后者差点让 watchdog 把生产记成 1M。

## 0. 与其他文档的关系（避免重复）

| 文档 | 它回答 | 本文的增量 |
|---|---|---|
| [`coder390-yarn-context-extension-2026-10-15.md`](coder390-yarn-context-extension-2026-10-15.md) | 语义层：YaRN 与 NVFP4/mRoPE/DFlash 是否冲突、上游 issue/PR 状态、三条修复路径 A/B/C | **把路径 A 落到本仓库的具体字段与文件**，并给出可执行的配置正确性判据 |
| [`coder390-long-context-acceptance-2026-10-15.md`](coder390-long-context-acceptance-2026-10-15.md) | 验收层：512K/1M 的数据集、位置覆盖、质量门、性能门、硬 timeout、恢复纪律 | **把每一道门映射到本机已有工具与具体命令**，并标出工具缺口与"哪些门可以零 GPU 走完" |
| 本文 | 链路层：四跳各自的变更清单、RoPE 覆盖的实测语义、容量与共卡约束、推进顺序与决策门 | — |

**本文不重复**：512K/1M 的数据集设计、needle 位置分布细则、盲评 rubric（见验收文档 §3/§5.2/§6.3）；上游 issue/PR 追踪（见研究文档 §6）。

---

## 1. 现状链路实测（2026-10-19）

| 跳 | 实测事实 | 证据 |
|---|---|---|
| 引擎 9070 | `sglang` pid 9125 = profile `sglang-coder390-mixed-prod`；`/v1/models` → `max_model_len: 262144` | `ss -tlnp`、`curl 127.0.0.1:9070/v1/models` |
| SGLang 接口面 | **原生提供** `/v1/messages`（Anthropic）、`/tokenize`、`/v1/messages/count_tokens`；三者均 200 | 直连与经 proxy 各发一次 `max_tokens=4/8` 小请求，均 200 且带 `usage` |
| 代理 15721 | litellm pid 699301；模板对三条 route 均 `timeout: 600`、`max_retries: 2`，**无任何 token 窗口约束** | `proxy-switch/litellm-proxy-config.template.yaml` |
| 客户端阈值 | grok `context_window=200000` / `max_completion_tokens=32768`；opencode.json `context:200000`；jcode `context_window=200000` + compaction 阈值 200000；OpenClaw 6 处 `contextWindow:200000` | `~/.grok/config.toml:32-33`、`~/.config/opencode/opencode.json:14`、`~/.jcode/config.toml:109,135`、`~/.openclaw/openclaw.json:22,38,54,70,86,102` |
| **两处必须单独记账** | codex `model_context_window = 1048576`（1M 时代遗留，**高于当前窗口 5 倍**）；codex 与 jcode 的 `base_url` **直连 9070，绕过 15721** | `~/.codex/config.toml:4`、`~/.jcode/config.toml:122` |

> 与 HANDOFF-9070 的关系：那份文档的核心结论（vLLM engine 主线程单核 CPU 簿记锁死长上下文，每步 ~26ms + 0.6ms/1K ctx）**不适用于当前链路**。SGLang + decode CUDA graph 已把 2K→200K 的退化从 ~7× 压到 ~2×（`docs/coder390-perf-report-2026-10-14.md` §7：168 → 81 tok/s，ITL 仅 +30%）。
> 因此 1M 的可行性问题**不再是 CPU 悬崖**，而是本文 §3（RoPE 配置能否被证明生效）与 §4（显存/状态池能否装下）两件事。

---

## 2. 链路变更清单（四跳）

| 跳 | 现状 | 1M 需要 | 改动落点 | 风险 |
|---|---|---|---|---|
| **① 引擎 9070** | `context_length: 262144`、原生 RoPE、bf16 KV | YaRN factor 4 + `context_length: 1048576` + `SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN=1` + `kv_cache_dtype: fp8_e4m3` + 重算 `mem_fraction_static` | **已落地**：`model-deploy/models/sglang-coder390-1m-prod.yaml`（新链路，同端口 9070），**不手改生成物** | **高** |
| **② 产物生成链** | sglang 分支原无 `json_model_override_args` 字段（**已补**） | 补该字段 + env 注入 + 漂移门禁测试 | **已落地**：`model-deploy/templates/start.sh.j2`、`service.j2`、`e2e-test-config.j2` | 中（已完成） |
| **③ 代理 15721** | 无窗口约束；`timeout: 600` | 原则上**不需要改**；需复验 1M 冷请求不撞 600s（外推冷 prefill ~150s + decode 尚可），并把 compact 纪律写进运维文档 | `proxy-switch/litellm-proxy-config.template.yaml`（仅当实测撞线） | 低 |
| **④ 客户端 ×5** | 全部 200K；codex 单方 1048576 | 统一抬到"新窗口 − 输出预算 − 余量"；**纠正 codex 的 1048576** | 见 §6 门 5 清单 | 中（改早 = 大批 400） |

**顺序铁律（不可颠倒）**：本链路超窗是**硬 400，不是变慢**（`model-deploy/models/sglang-coder390-mixed-prod.yaml:89`）。

- 只改引擎不改客户端 → 零收益（客户端仍在 200K 就 compact）；
- 只改客户端不改引擎 → 立刻 400 风暴；
- 所以必须：**引擎 → 隔离验证 → 生产切换 → proxy 复验 → 最后开客户端阈值**。

---

## 3. 引擎侧的正确构架（本次实测量化的核心）

### 3.1 `--json-model-override-args` 是**整体替换**，不是合并

本机 transformers **5.12.1** 的 `PretrainedConfig.update` 是纯 `setattr` 循环；SGLang `srt/utils/hf_transformers/config.py:330-335` 只做到「子 config 不被替换成 dict」（`isinstance(current, PretrainedConfig)` 时调 `current.update(value)`），**没有**递归合并嵌套 dict —— 上游 PR #27983 的 partial-RoPE 合并逻辑**不在本机版本里**。

而本 checkpoint 的 `text_config.rope_parameters` 同时承载 4 个非 YaRN 键，且 **`rope_theta` 只存在于这里**（`text_config` 顶层没有该键）：

```json
"rope_parameters": {"mrope_interleaved": true, "mrope_section": [11,11,10],
                    "partial_rotary_factor": 0.25, "rope_theta": 10000000,
                    "rope_type": "default"}
```

CPU 实测（`get_config` + `get_rope`，零 GPU 成本）：

| 覆盖方式 | 实际选中类 | base | cos/sin cache 行数 | 判定 |
|---|---|---|---|---|
| A 基线（原生） | `MRotaryEmbedding` | 1e7 | 262144 | 正常 |
| B **只加 yarn 三键** | `YaRNScalingRotaryEmbedding`（**1-D，mrope 丢失**） | **1e4** | 1048576 | **静默错**：位置编码从 interleaved mRoPE 退化成 1-D，且频率基址错 1000 倍；服务照常启动、照常出 token |
| C 全量 7 键（推荐） | `YaRNScalingMRotaryEmbedding` | 1e7 | 1048576 | ✅ 正确 |
| D 保 mrope 但漏 `rope_theta` | `YaRNScalingMRotaryEmbedding` | **1e4** | 1048576 | 静默错（频率错） |

**结论（2026-10-19）**：override 串必须写全 7 个 key，不能依赖任何"引擎会帮我合并"的假设。

**结论修正（2026-10-20，真机启动后作废）**：上表 C 行只保证了 **rope 参数**正确，没有保证
**config 结构**正确。`{"text_config": {...}}` 这个容器本身就是被整体替换的对象 —— 7 键写得再全，
`text_config` 里另外 27 个键（`hidden_size` / `num_hidden_layers` / `layer_types` …）一样会消失，
服务**启动即崩**。完整经过与证据见 **§3.7**。这条机制已被放弃，现行实现是「完整 config 文件 + 影子
模型目录」（§3.5）。上表仍有价值：它量化了"rope 参数少写 key"的静默错法，门 0 的对应判据保留。

（历史形态，**不要再使用**：

```json
{"text_config": {"rope_parameters": {
  "rope_type": "yarn", "factor": 4.0, "original_max_position_embeddings": 262144,
  "rope_theta": 10000000, "mrope_interleaved": true,
  "mrope_section": [11, 11, 10], "partial_rotary_factor": 0.25}}}
```

512K 用 `factor: 2.0`、768K 用 `3.0`；factor 与 context_length 必须成对，见验收文档 §6.2。）

### 3.2 三个条件必须同时成立

1. **rope override**（§3.1 那份，7 键一个不能少）；
2. `--context-length 1048576`；
3. `SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN=1`

第 3 条的原因（易被误解为"只是放行开关"）：`get_context_length()`（`srt/utils/hf_transformers/common.py:662-679`）只读 **v4 风格的 `rope_scaling`**，本 checkpoint 是 v5 的 `rope_parameters`（且 `rope_scaling` 缺失）→ 推导长度恒为 `max_position_embeddings = 262144`。因此 `context_length=1048576 > derived` 会在 `ModelConfig._derive_context_length`（`srt/configs/model_config.py:1109-1140`）直接 `ValueError` 拒绝启动，除非设该 env。**该 env 只放行长度，不会把 native RoPE 变成 YaRN** —— 这正是研究文档 §3 那条"错误命题"的机制解释。

### 3.3 不要动 `max_position_embeddings`

`get_rope()` 的 yarn 分支用 `original_max_position_embeddings` 作为 rope 的 `max_position`，`YaRNScalingMRotaryEmbedding._compute_cos_sin_cache` 生成 `max_position × factor` 行（`srt/layers/rotary_embedding/mrope.py:500-510`）→ `262144 × 4 = 1048576`，**恰好覆盖 1M**（与上表 C 行的 cache 行数实测一致）。
既然覆盖已经足够，改 `max_position_embeddings` 只增加爆炸半径：一旦漏写 `original_max_position_embeddings`，它会被当成 original 用，做出 `1048576 × 4` 行的 cache 与错误的修正区间。

### 3.4 与 DFlash2 的隐藏耦合（改 override 前必须知道）

同一个 `json_model_override_args` 串**也会被喂给草稿模型的 config loader**：`srt/arg_groups/speculative_hook.py:355`（block_size 推断路径）与 `:855`（`trtllm_mha` backend 路径）。DFlash2 草稿的 `config.json` **没有 `text_config`**，于是 `config.py:335` 的 `setattr(config, "text_config", {...})` 会给草稿 config 造出一个 dict 型同名属性；下游存在 `getattr(draft_hf_config, "text_config", None) or draft_hf_config` 的写法（`speculative_hook.py:858`），拿到 dict 后 `getattr(dict, "num_hidden_layers", None) → None` → 可能静默改变**草稿层的 backend 选择**。

**实测确认（2026-10-19，CPU）**：`get_config(DFlash2-FP8, model_override_args=OV)` 把草稿的 `text_config` 从 `NoneType` 变成了 `dict` —— 污染是真的，不是推测。两处下游入口还都是**有条件的**：

- `speculative_hook.py:355` 只在 `speculative_num_draft_tokens is None` 时走 → 我们**显式给了** `--speculative-num-draft-tokens 8`，不进这条；
- `speculative_hook.py:848-858` 只在 `draft_backend == trtllm_mha` 时走 → 草稿 backend 不是它，不进这条。

另外 `model_config.py:1118-1134` 的长上下文 env 分支**只对 `is_draft_model=True`** 把 `hf_text_config.max_position_embeddings` 改成 `context_length`（目标模型保持 262144）—— 也就是说「抬 context」这件事对草稿是另一套语义，不能被"target 正常"掩盖。

今天不触发，因为：① 我们显式给了 `--speculative-num-draft-tokens 8`（跳过 `:355` 那条 block-size 推断）；② 草稿 backend 不是 `trtllm_mha`（跳过 `:855`）。但这是**硬性要求**：改 override 后必须复验草稿层的 backend / block_size 选择，且**不要**去掉显式的 `num_draft_tokens`。门 0 的 `draft_config` 判据就是这条的回归网（`override` 存在时污染 → WARN；且未显式给 `num_draft_tokens` → FAIL）。

### 3.5 落地形态（已实现）

- **路径 A 落地为「生产链路的同级兄弟」**，而不是「另一个端口上的 eval profile」：
  - profile / 目录 `sglang-coder390-1m-prod`、systemd 单元 `sglang-coder390-1m`、CLI 包装 `sglang_coder390_1m`；
  - **端口仍是 9070 且带 `guard_port9070`**。这不是偷懒，是**safe-by-construction**：守卫使得「生产在跑时本链路根本起不来」→ 生产永远不会被静默 offload；换链路是一次**显式开关**（先停生产、再起 1M），不是两个 27B 实例共存。
  - 否掉了「9071/9072 共存」：9071 是 eval profile 在占，且**非 9070 端口没有互斥守卫** → 第二个 27B 实例会把在服役的那个 OOM 掉。9071 与 9070 共卡，本来也不是硬件隔离。
  - `ci_status: disabled`（带注释）：本链路启动需要先 offload 生产，绝不许任何 CI 档位自动选中它；`disabled` 语义 = 显式选中即 exit 2。
- **不碰 `model-deploy/config.yaml`**（已知在漂移的第二事实源）。
- **一个 YAML 键渲染到两处**：`sglang.allow_longer_context: true` → `start.sh` 里 `export SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN=1` **和** `service.j2` 的 systemd `Environment=`。只在一处写，避免"命令行有、systemd 没有"这类半生效。
- **YaRN 的落地方式 = 影子模型目录**（`sglang.shadow_model_dir`），不是命令行 override：
  - `scripts/make_longctx_config.py` 从**检查点原生 config.json** 派生完整 config，只把
    `text_config.rope_parameters` 的 `rope_type/factor/original_max_position_embeddings` 改成 YaRN，
    其余键（含 `max_position_embeddings`）逐字节保留；
  - 影子目录里 `config.json` 是真文件，其余条目 symlink 回检查点；`--model-path` 指影子目录；
  - `start.sh` **每次启动都重算**（幂等），因此不存在"影子 config 悄悄过期"；
  - 草稿模型走它自己的 `draft_model_path`，**完全不受 target 配置影响**（§3.4 的污染问题从
    "依赖显式参数规避"变成"结构上不存在"）。
  - 为什么不用 `--decrypted-config-file`：它最终落到 transformers 的 `_get_config_dict`，只有
    `pretrained_model_name_or_path` **本身是文件**时才直接用；给它一个绝对路径会被 `cached_file()`
    当相对文件名解析，**静默回落到原生 config.json**（实测：`rope_type` 仍是 `default`）。
    往检查点目录里写文件又不该做（冻结产物）。
- **e2e 工具链同步扩展**：`e2e-test.py` 新增 `DeployConfig.env`（配置 → 进程环境）；
  `e2e-test-config.j2` 的 `model_path` 指向影子目录，`e2e-test.sh.j2` 在拉起被测进程前先跑生成器。
  原因：e2e runner **自己拉起服务**，既没有 `start.sh` 的生成步骤，也读不到 systemd 的 `Environment=`。
- 与生产 profile 的差异**只有 1M 相关位**：`context_length`、`shadow_model_dir`、`kv_cache_dtype`、
  `mem_fraction_static`、`mamba_full_memory_ratio`（§4）—— 干净的 A/B 单变量。
- **生成器改动已落地并使全局门禁保持绿**：`generate-artifacts.py --check` exits 0，且对**其它所有 profile 零漂移**（模板改动向后兼容）。

### 3.7 2026-10-20 首次真机启动：浅 setattr 把 `text_config` 整体替换，启动即崩

这是本文档最重要的实测结论 —— 它证明 §3.1 那套「把 7 个 key 写全」的思路**从根上不成立**。

**症状**（`logs/sglang-coder390-1m/serve.log`，16:41:51 起，7 秒后退出）：

```
Warning: User-specified context_length (1048576) is greater than the derived (262144).
Scheduler hit an exception: Traceback (most recent call last):
  ...
  File ".../model_executor/model_runner_components/spec_aux_hidden_state.py", line 140, in _resolve_dflash_aux_hidden_state
    draft_model_config = ModelConfig.from_server_args(...)
  File ".../configs/model_config.py", line 497, in __init__
    self.hf_text_config = get_hf_text_config(self.hf_config)
  File ".../utils/hf_transformers/common.py", line 554, in get_hf_text_config
    _converted = PretrainedConfig(**_sub)
  File ".../transformers/modeling_rope_utils.py", line 882, in _validate_yarn_rope_parameters
    implicit_factor = self.max_position_embeddings / original_max_position_embeddings
AttributeError: 'PreTrainedConfig' object has no attribute 'max_position_embeddings'
```

**根因链**（每一环都实测过，不是推理）：

1. `ModelConfig.from_server_args` 对**任何**模型都用同一个 `cfg.json_model_override_args`
   （`configs/model_config.py:802`）——草稿模型也不例外；
2. `PretrainedConfig.update()` 是**浅 setattr**（`configuration_utils.py:697-706`），
   所以 `{"text_config": {...}}` 把 `text_config` **整体替换**。实测：原生 **34 键 → 1 键**；
3. 草稿 config 本来**没有** `text_config`，被塞进一个只含 `rope_parameters` 的 dict；
4. `get_hf_text_config()`（`common.py:546-556`）看到 dict 就 `PretrainedConfig(**_sub)` 化；
5. transformers 的 yarn 校验要读 `max_position_embeddings` —— 那个临时对象上没有 → `AttributeError`。

**为什么门 0 当时没拦住**：它只复算了 rope 参数（class/base/cache），没有断言
「生效 config 的 `text_config` 键集合与原生一致」。rope 参数是对的，结构已经塌了 ——
这是判据设计上的漏洞，不是疏忽。**教训：配置类门禁必须同时验值与容器。**

**修法**（§3.5 的影子目录）+ 门 0 新增四条判据：

| 新判据 | 拦的是什么 |
|---|---|
| `mechanism` | 又回去用 `--json-model-override-args`；或抬了 `context_length` 却没有影子目录 |
| `text_config_intact` | 生效 `text_config` 键数 < 原生（浅替换事故的直接指纹） |
| `text_config_resolvable` | `get_hf_text_config()` 抛异常（与引擎同一调用），并把异常文本记进报告 |
| `shadow_config_current` | 影子 `config.json` 与「从检查点现算」的结果不一致（手改 / 检查点漂移） |

关键实现细节：`get_hf_text_config()` 抛异常时**不能**让整轮 probe 变成 REFUSED（那是"没测到"），
必须当成一条 FAIL 事实抓下来 —— 否则崩溃会被"没测到"掩盖。

### 3.6 链路身份消歧（同模型同端口）—— 原文没有的新失败类

「同级兄弟」这个设计带来一个**新的失败类**，与 RoPE 无关，但爆炸半径更大：两条链路的 cmdline **用同一个模型目录、同一个端口 9070**，只在**可调值**上不同（`--mem-fraction-static` / `--context-length` / `--mamba-full-memory-ratio`）。于是 `pgrep_pattern` 极容易写成「看着很像，实际同时命中别人」。

**实测踩到（2026-10-19，对着正在跑的生产 pid 9125）**：

| 拟用 pattern | 命中生产？ | 判定 |
|---|---|---|
| `sglang serve --model-path <path> --host 0.0.0.0 --port 9070 --tp-size 1 ` | **命中（1 条）** | ✗ 生产此刻跑的是 **262144** 那条，却被这条命中 |
| `sglang serve.*--context-length 1048576` | 不命中（0） | 唯一但**不与引擎前缀连续** → 短 → 在「最长胜」里输给兄弟 |
| `--kv-cache-dtype`（想用它做判别子） | **命中** | ✗ **子串陷阱**：生产的 cmdline 里有 `--speculative-draft-kv-cache-dtype` |

**为什么不是显示问题**（两层后果，都不是"名字丑"）：

1. `deploylib.models.detect_cli_name`（**watchdog 用**，`scripts/watchdog.sh:126-152`）靠它记「最后健康模型」（last-healthy-wins）。pattern 误命中生产 → 当前模型被记成 `sglang_coder390_1m` → **真出故障时 watchdog「恢复」的是 1M，也就是把生产换掉**。仓库里上一次同类事故就是把 Coder390 记成了 `vllm_fp8`。
2. 同一个 pattern 会流进**生成物**的 `force_kill_pattern` / `stop_force_kill_pattern`（e2e teardown 当 `pkill` 用）→ 误命中 = **e2e 收尾拆掉生产实例**。

**修法**：判别子必须是**只有本链路才有的结构特征**，而不是可调值。

**2026-10-20 第二次修正**：原判别子 `--json-model-override-args` 随该机制一起废弃（§3.7）。
现行判别子是**影子模型目录**：

```
pgrep_pattern: "sglang serve --model-path <chain>/model-1m --host 0.0.0.0 --port 9070 "
```

它满足全部约束：只有做了上下文扩展的链路才会有影子目录；与生产 `--model-path` 前缀不同，
两者**互斥**（不再是"谁更长"的问题）；且与任何调参无关（fraction / context / mamba 都不会碰它）。
包装脚本的 `MODEL_PATH_PGREP`（`/sglang-coder390-1m-prod/model-1m`）与 YAML 用同一个锚点。

**回归网**：`tests/test_chain_identity.py` —— 从**生成物本身**（每条链路 `start.sh` 的 serve 段，含 shell 变量展开）复算出真实 cmdline，然后断言：

- 每条链路 `detect_cli_name` 认得出**自己**；
- 兄弟 pattern **互斥**（各自只命中自己）—— 取代了原来的"长度比较"，
  因为路径前缀让它们分叉，长度不再是安全属性；
- 1M 的 pattern 锚定影子目录，且**不命中**生产兄弟的 cmdline（本次事故的直接钉死）；
- 生成物里的 e2e kill pattern 也**不命中**生产兄弟；
- 废弃机制不许回来：YAML 里没有 `json_model_override_args`，生成的 `start.sh` 里
  没有 `--json-model-override-args`（注释除外），且 `--model-path` 确实指向 `$SERVE_MODEL_PATH`。

> 为什么用生成物而不是 YAML 复述：模板一改、命令行顺序一变，测试跟着变，不会悄悄失真。

---

## 4. 容量与共卡约束

| 项 | 量级 | 说明 |
|---|---|---|
| 权重 | ~22.8 GB | W4A4-W8A8（MLP NVFP4 g16 + 注意力 FP8） |
| DFlash2 草稿 | ~2.4 GB + fp8 草稿 KV | 已生效，非新增 |
| **KV 的几何** | **64 KiB/token（bf16）· 32 KiB/token（fp8）** | 16 个 full-attn 层 × 4 KV heads × head_dim 256 × 2（K,V）× 2/1 字节 = 65536 / 32768 B |
| **full-attention KV @1M（FP8）** | **32 GiB / 单序列** | 1,048,576 × 32 KiB |
| full-attention KV @1M（BF16） | **64 GiB** | 明确不可行 → **FP8 KV 是本方案前置条件**，同时它也是质量变量（必须进验收） |
| GDN/Mamba state pool | 由 `mamba_full_memory_ratio` 与投机草稿数**联合求解**，与 KV 池是两笔独立预算 | `srt/mem_cache/kv_cache_configurator.py:2511-2540`：`(K+1)*per_req + (K/ratio+1)*D*per_req = mamba_budget` |
| prefill workspace / 激活 / allocator | 未计 | 与 `chunked_prefill_size: 2048` 及 graph 捕获量相关 |

### 4.1 用**现役实例的实测数字**当锚（不是拍 fraction）

原文只有几何估算，这一节换成实证：现役生产（0.75 / bf16 KV）启动日志给出

```
max_total_num_tokens = 416,459
```

于是：

1. **KV 池容量反推** = `416,459 × 64 KiB ≈ 25.4 GiB`；
2. **同一个池换 fp8 KV** → token 数恰好翻倍 = `832,918`（每 token 字节数减半，与 GiB 换算无关，这个关系更稳）；
3. `832,918 < 1,048,576` → **差 20.6%**；要把 1,048,576 装进去，池子至少要长到 `1,048,576 × 32 KiB = 32 GiB`，即比现役多约 **+6.6 GiB**。

### 4.2 落到 profile 的旋钮 —— 实测校准（2026-10-20，三次启动）

**外推只是起点，真值只能来自本实例自己的启动日志。** 实测记录（每次只改一个/一组旋钮，
每次都重算影子 config，`context_len=1048576` 恒定）：

| # | `mem_fraction_static` | `mamba_full_memory_ratio` | `max_total_num_tokens` | 距 1,048,576 |
|---|---|---|---|---|
| 1 | 0.86 | 0.60 | **963,180** | −8.2% |
| 2 | 0.86 | 0.45 | **991,816** | −5.4% |
| 3 | 0.88 | 0.45 | **1,035,320** | −1.3% |

两条被实测否掉的直觉：

1. **mamba 份额不是主旋钮**：0.60→0.45 只多拿到 **+28,636 token（+0.87 GiB）**。
   `mamba_full_memory_ratio` 分管的那块池子比"KV 份额 = 1/(1+ratio)"的估算小得多 ——
   按 1/(1+ratio) 外推本来该多 ~2.6 GiB，实际只有 1/3。
2. **真正的大头是 static 总预算**：`+0.02 fraction ≈ +1.96 GiB ≈ +64K token`，
   与"KV 池 = token × 32 KiB"的几何关系一致。所以主旋钮是 `mem_fraction_static`。

**为什么不把 mamba 份额继续往下压**：它在 0.45 时已只剩 3 个状态槽（8×0.45），
而收益只有 0.87 GiB；1M 单序列的并发必然是 1，但把槽位压到 2 以下会让
"2×256K"这类后续实验直接不可做，性价比不对。

**为什么不直接把 fraction 顶到 0.90**：0.86 时启动日志报 `available_gpu_mem=11.48 GB`，
那是留给激活 / allocator / decode graph 的余量。0.90 会把它压到 ~7.5 GB，
而 1M prefill 的激活峰值是不可压缩的（`chunked_prefill_size=2048` 只压分块，
不压单块峰值）。0.88 是"够用 + 留 ~9.5 GB"的折中。

**接受的判据（AC）**：启动日志 `max_total_num_tokens ≥ 1,048,576`。包装脚本把它**打印**出来并做 ✓/✗ 对照，但**不据此判成败** —— 容量够不够是验收会的判决（`docs/coder390-long-context-acceptance-2026-10-15.md`），不是 exit code。**不接受"配置里写了 fraction"当容量证明**；上面两个值都是待日志复核的估计，不够就继续调，不靠 BF16 硬凑。

**共卡纪律**：9071 与 9070 共处同一张卡，**同端口不等于硬件隔离**。因此：
- 1M 容量测试要么在确认过的维护窗口做，要么明确宣告"这不是生产级速度数字"（验收文档 §6.1）；
- 并发从 **1** 起步，先证明单条 1M 可驻留并正常结束，再评估 2×256K / 2×512K。

---

## 5. 验证：六道门

| 门 | 判据（摘要） | 工具 / 命令 | 需要 GPU？ | 失败处理 |
|---|---|---|---|---|
| **0 配置正确性** | ①原始 config 哈希未变 ②7 键齐全且 `rope_type=yarn` ③实际选中 `YaRNScalingMRotaryEmbedding`、base=1e7、cache≥1048576 ④**负测试**：只抬 context 不设 YaRN 必须被拒 | **已实现**：`python3 scripts/rope_config_gate.py --profile sglang-coder390-1m-prod`（详见 §5.0） | ❌ **零 GPU，秒级** | 立即停：任一键丢失、仍是 native RoPE、或无法证实 rotary 类型 → 不进入任何长 prompt 测试 |
| **0b 链路身份** | 同模型同端口的两条链路之间：`detect_cli_name` 认得出自己、外来 pattern 抢不走、e2e kill pattern 不误伤兄弟 | **已实现**：`tests/test_chain_identity.py`（§3.6） | ❌ 零 GPU | 立即停：watchdog 会记错模型、e2e 收尾会拆错实例 |
| **1 契约/边界** | `prompt+max_completion` 略低 / 恰好 1048576 / 超过；超过必须明确 4xx，**不得后台截断后报成功** | `/v1/messages/count_tokens`（真实 token 对账）+ `/tokenize` + `/v1/models` 的 `max_model_len` 断言 | 部分（服务在跑即可） | 边界语义不符 = 阻断 1M，先修接口契约 |
| **2 检索质量** | 5 点单针 50/50；多针 20/20 且零 decoy 混淆；长文综合/长代码各 ≥20 组盲评；关键证据 **>262K** 的部分必须覆盖；与 200K 控制组差距 ≤5pp | 新 fixture（真 tokenizer 计数 + 冻结 SHA256）+ 现有 needle 判分；**不得改** `tests/fixtures/bench/ctx170k.txt` | ✅ | 任一可重现的后段漏检 → 检索门不过 |
| **3 性能** | **per-request 与 aggregate 两个口径必须同时给**（ADR-0003）；跨配置只比 `ITL p50`；DFlash 计数差分非 0 才算投机生效 | probe / `perfcheck` 骨架；外推参考：ITL ~58 ms/chunk、~40–70 tok/s、冷 prefill ~150s | ✅ | 出不了数记 FAIL/超时，不删 timeout 凑 PASS |
| **4 链路 E2E** | 9070 直连 + 15721 `/v1/messages` + `/v1/chat/completions` 三条路径，以及**真 agent 会话跑一次远距检索** | `proxy-switch/tests/test_streaming_sse.py`、`e2e_streaming`、手工 agent 会话 | ✅ | 任一路径 404/截断 → 视为不过 |
| **5 客户端就位** | 五家客户端的窗口阈值与输出预算同时更新，且 codex 的 1048576 被纠正；更新后**不发 400** | §6 清单逐条核 + 一次真实长会话 | ✅ | 客户端未就位 → 1M 等于没开（零收益） |

### 5.0 门 0 已实现：`scripts/rope_config_gate.py`

设计上分两层，**纯逻辑层不依赖 torch/sglang**（这样它能进云 CI，而不是只在有 GPU 的机器上跑）：

- `audit(facts)` / `expected_rope_params()` / `check_*` —— 纯函数，可离线喂合成事实；
- `probe(model_path, override, context_length, draft_path)` —— 懒加载 sglang，按引擎真实调用链复算上述事实。

判据（9 条）：`config_identity`（config.json sha256）、`override_completeness`（原生 5 个语义键全保留）、`scaling_params`（factor/original_max/`rope_theta`，以及**没动** `max_position_embeddings`）、`rope_dispatch`（实际类名，退化成 1-D 即 FAIL）、`rope_base`、`cos_sin_cache`（行数 ≥ context_length）、`negative_test`（只抬 context 必被 ValueError 拒）、`positive_test`（override+env ⇒ `context_len` = 目标）、`draft_config`（§3.4 的污染观测）。

退出码：**0 = PASS / 1 = FAIL / 3 = REFUSED**。「不适用」（如生产 profile 本就没扩上下文）记为 **WARN，不影响退出码**；「试了但测不到」记为 **NORUN → 3**（与仓库既有纪律一致：没数据不许判过）。失败会给出具体键名与修复提示。

命令：

```bash
python3 scripts/rope_config_gate.py --profile sglang-coder390-1m-prod   # 复算 profile 的 override
python3 scripts/rope_config_gate.py --model-path <ckpt> --factor 4.0 --print-override  # 反向生成 7 键
python3 scripts/rope_config_gate.py --model-path <ckpt> --override-json '<串>'          # 手喂坏配置
```

实测（2026-10-19，CPU）：

| 输入 | 结果 |
|---|---|
| `--profile sglang-coder390-1m-prod`（影子机制） | **exit 0**，**13 条全 PASS**（含 `text_config_intact` 54/54 键、`text_config_resolvable`、`shadow_config_current`） |
| `--profile sglang-coder390-mixed-prod`（未扩上下文） | **exit 0**（负/正测试记 WARN「不适用」，不是 FAIL） |
| 手喂 **朴素 3 键** override | **exit 1**，4 条 FAIL 精确指出 mrope 丢失 + `rope_theta` 1e7→1e4 回落 |
| **浅替换 override**（`{"text_config": {...}}`） | **exit 1**：`mechanism` + `text_config_intact` 双 FAIL —— 这就是 2026-10-20 崩溃的那份配置 |

**顺带发现（写进判据，避免假红）**：本机 transformers 5.12.1 会把 `rope_type` **镜像**进一个 legacy `type` 键（原生 `rope_parameters` 里两者并存），因此门在比较时**容忍 `type`/`rope_type` 同时变化** —— 否则一个正确的 7 键 override 会被误判成「改了原生值」。

**接线**：
- `sglang_coder390_1m start` 的 **pre-flight 第 2 步** 就跑门 0（零 GPU、只读），且**排在端口检查之前**。顺序是有意的：若排在端口检查之后，它只会在生产**已经被停掉**之后才跑 —— 恰好在该发挥作用的时候没用。可现在它能在操作者动生产之前先否决。
- 独立 dry-run 入口（不启动任何东西）：`sglang_coder390_1m check-config`。逃生开关 `SKIP_ROPE_GATE=1`。
- 云 CI（`.github/workflows/ci.yml`）：`py_compile`（门 + 生成器）+ `pytest tests/test_rope_config_gate.py`（69 例：逐条反向用例 + 用生成器复算 profile）+ `pytest tests/test_chain_identity.py`（38 例）+ `pytest tests/test_longctx_config.py`（26 例：生成器的键保留/拒绝/幂等/影子目录）。云 runner 没有模型权重也能拦「少写一个 key」和「浅替换把结构抹掉」这两类。

### 5.1 两条必须提前认定的纪律冲突

1. **180s 硬门 vs 1M 冷 prefill**：项目硬门是「单请求 180 s 无首数据 = 硬失败」（`scripts/perfcheck/suite.py:51`），而 1M 冷 prefill 外推 ~150 s —— 余量极薄。处理方式已由验收文档 §6.4 定死：**把冷 1M 单列 cell、如实记 FAIL/超时，不得删 timeout 或伪造 PASS**。
2. **REFUSED 不得变基线**：环境脏（外来 compute app / 活跃 swap / 可用内存 <2 GiB）时整格 REFUSED（ADR-0002），且 REFUSED 的记录不得提升为基线，`--force` 也不行（ADR-0004）。1M 的高显存占用会让"环境干净"更难满足，测试窗口规划时就要考虑。

---

## 6. 工具缺口与客户端就位清单

### 6.1 工具缺口（按依赖顺序）

| 缺口 | 位置 | 影响 | 状态 |
|---|---|---|---|
| `perfcheck` 的 `PROFILES` 无 coder390 条目 | `scripts/perfcheck/suite.py:40-48` | suite 无法编排 coder390 的 1M cell；先加 profile | 未做（需 GPU 阶段） |
| fixture 只有 `ctx170k` 单值 | `scripts/perfcheck/fixtures.py:36-37` | 需新增 >262K 与 1M fixture（冻结 + 真 tokenizer；工具链可用：SGLang `/tokenize` 实测 200） | 未做 |
| `prompt_for_ctx` 硬编码模块级 `PORT=9070` | `scripts/perfcheck/suite.py:47-48,120,175` | 在 9071 上验证会**静默量到错引擎**（对应 backlog C5）——做隔离验证前必须先修 | 未做 |
| 记录体系 | `reports/bench/runs.jsonl`（只追加）+ `baselines/<name>.json` | 每档一个不可变带指纹 run record | 已有，随验收使用 |
| 冷/热口径 | 现有 fixture 前缀包含关系会产生隐含 prefix cache 命中（perf report §7 注：200K TTFT 低于 128K 即因此） | 1M 的冷/热必须显式标注，否则 TTFT 不可跨配置比 | 未做 |
| ~~CPU 配置正确性探针~~ | ~~无~~ | 静默错 RoPE 的拦网 | **已补**：`scripts/rope_config_gate.py`（§5.0） |
| ~~链路身份不变式测试~~ | ~~无~~ | 同模型同端口的 pattern 互相污染 | **已补**：`tests/test_chain_identity.py`（§3.6） |

### 6.2 客户端就位清单（**必须最后一步**）

| 客户端 | 现值 | 改什么 | 备注 |
|---|---|---|---|
| grok (`qwen-local`) | `context_window=200000`、`max_completion_tokens=32768` | 两值同时抬；保留 ≥29K 余量吸收工具结果洪峰 | `~/.grok/config.toml:32-33` |
| opencode | `context: 200000` | 同上 | `~/.config/opencode/opencode.json:14` |
| jcode | `context_window=200000`、compaction 阈值 200000 | 同上；注意它**直连 9070**，不经 proxy | `~/.jcode/config.toml:109,122,135` |
| OpenClaw | 6 处 `contextWindow:200000` | 全量替换，防止漂移 | `~/.openclaw/openclaw.json:22,38,54,70,86,102` |
| codex | `model_context_window = 1048576` | **纠正**为与新窗口一致的显式值；它也**直连 9070** | `~/.codex/config.toml:4` |

> 这条清单的含义：**"开 1M" 不是一次引擎开关，而是一次全链路协同发布**。任何一家漏改，要么零收益，要么立刻 400。

---

## 7. 推进顺序与决策门

```
门 0 / 0b  CPU 配置正确性 + 链路身份（**已实现，可立即跑，零 GPU 风险**）
        └─ 过 → 加 perfcheck profile + 修 PORT 硬编码 + 冻结新 fixture
             └─ 隔离 profile 起服务（维护窗口；9070 互斥，先显式停生产）→ 真实 RoPE introspection + KV/state pool 日志证据
                  └─ 阶梯：300K → 512K(factor2) → 768K(factor3) → 1M(factor4)，每档并发=1
                       └─ 门 1–4 全过 → 才谈生产 9070 的规范化变更（需单独审批）
                            └─ 生产切换 + proxy 复验 → 门 5 客户端阈值（最后）
```

**Go（可考虑提生产）**：门 0 全过；1M 的实际 tokenizer 边界、prefill 与输出正确；长位置检索达标且综合任务无关键错误；3 次冷请求都在硬门内完成；无 OOM/hang/服务错误；FP8 KV 的真实 pool/并发余量有日志证据；所用配置修复可复现可审查。

**No-go（任一条即停）**：RoPE 配置不能证明生效、后段 needle 可重现失败、严重准确性退化、需要 BF16 才装得下、冷首数据超 180 s、完整请求超总硬超时、服务不稳定、DFlash 路径异常或内存计量不可信。
**回退目标**：现行 262K profile/config；不删 overlay 与结果记录，不影响源 checkpoint。

---

## 8. 风险登记

| # | 风险 | 触发条件 | 缓解 |
|---|---|---|---|
| R1 | **静默错误 RoPE**（最高风险） | 只改 yarn 三键 → 1-D RoPE + base 1e4；或漏 `rope_theta` → base 1e4 | **已实现**门 0（`scripts/rope_config_gate.py`）：断言实际类名 + base + cache 行数 + 负/正测试；启动前 pre-flight。现行机制下由生成器从原生参数**照抄**非 YaRN 键，人不必手写 |
| R2 | 草稿层 backend 被 target 配置污染 | 去掉显式 `num_draft_tokens`，或草稿 backend 变为 `trtllm_mha` | **结构上已消除**（影子目录下草稿走自己的 `--model-path`，不共享 target config）；门 0 的 `draft_config` 判据保留为回归网 |
| R3 | `SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN` 被误当成"开 YaRN" | 只抬 context 不设 rope override | 门 0 的负测试：只有 env 时判失败 |
| R4 | 显存/状态池实际装不下 | 照抄 0.75 fraction，或忽略 GDN state 池 | §4.2 三次实测算出主旋钮是 `mem_fraction_static`（mamba 份额只值 0.87 GiB）；AC = `max_total_num_tokens ≥ 1,048,576`；装不下即 No-go，不降到 BF16 硬凑 |
| R5 | 在共卡/有外来负载时出性能数字 | 9071 与生产并行、机上有别的进程 | ADR-0002 环境门；脏即 REFUSED，数字不采信 |
| R6 | 客户端与引擎窗口不一致造成 400 风暴 | 客户端先于引擎改 | §2 顺序铁律 + §6.2 清单 |
| R7 | 180s 硬门与 1M 冷 prefill 冲突被当成"失败"误记 | 未单列冷 1M cell | §5.1；如实记 FAIL/超时 |
| R8 | **链路身份互相污染**（同模型同端口） | pattern 由「共享前缀 + 可调值」构成，或用了子串陷阱（`--kv-cache-dtype`） | §3.6：判别子用**影子模型目录**（2026-10-20 起，原 `--json-model-override-args` 随机制废弃）；`tests/test_chain_identity.py` 硬断言兄弟 pattern **互斥** |
| R9 | 新链路被 CI/自动化自动选中而 offload 生产 | profile 未标 `disabled` | `ci_status: disabled` + 9070 端口互斥守卫（起不来，而不是抢端口） |
| **R10** | **影子 config 与检查点漂移**（检查点被重新下载/量化后键集合变了，影子仍用旧 dict） | 手工改过 `model-1m/config.json`，或检查点被替换 | `start.sh` 每次启动都重算（幂等，不缓存）；门 0 `shadow_config_current` 逐字节比对；生成器对 `text_config` 缺键/缺 rope 键直接 REFUSED |
| **R11** | **浅 setattr 类配置错误再次静默发生**（本次真机事故） | 有人觉得"override 更方便"又改回去，或引入了新的 nested-dict 覆盖路径 | 门 0 `mechanism` + `text_config_intact` + `text_config_resolvable` 三判据；`tests/test_longctx_config.py` 断言键保留；`--json-model-override-args` 在 YAML/生成物里被判红 |
| **R12** | KV 池差一点点却被当成"1M 可用" | 只看 `max_model_len=1048576`（那是配置值，不是容量） | 包装脚本把 `max_total_num_tokens` 打出来并显式判 ✗；AC 以启动日志为准（实测 963,180 → 991,816 → 校准中） |

---

## 9. 本次会话对磁盘的改动

### 9.1 新增（新链路 + 门）

| 路径 | 内容 |
|---|---|
| `model-deploy/models/sglang-coder390-1m-prod.yaml` | **新链路的事实源**：`shadow_model_dir`（§3.5/§3.7）、`context_length: 1048576`、`allow_longer_context`、`kv_cache_dtype: fp8_e4m3`、0.88/0.45（§4.2 实测校准）、`pgrep_pattern`（§3.6）、`ci_status: disabled`、fail_safe 恢复目标 = `sglang-coder390-mixed` |
| `sglang-coder390-1m-prod/sglang_coder390_1m` | CLI 包装（`start/stop/status/restart` + `check-config` dry-run）：**门 0 先行**（第 2 步，排在端口检查之前）、9070 预检（当场拒绝并报出持有者，而不是干等 600s）、身份消歧的 pgrep、启动后打印 KV 容量对照 |
| `scripts/make_longctx_config.py` | **长上下文 config 生成器**（纯标准库）：从检查点原生 config 派生完整 config（只改 3 个 rope 键），并建影子目录（config 真文件 + 其余 symlink）；`--check` 逐字节比对；结构不满足前提一律 REFUSED(3) |
| `scripts/rope_config_gate.py` | 门 0（§5.0，13 条判据） |
| `tests/test_rope_config_gate.py` | 门 0 的离线回归网（69 例） |
| `tests/test_chain_identity.py` | 链路身份不变式（38 例，§3.6） |
| `tests/test_longctx_config.py` | 生成器回归网（26 例：键保留 / 三类 REFUSED / 幂等 / 影子目录安全） |

### 9.2 修改（生成器 + e2e 工具链 + CI）

| 路径 | 内容 |
|---|---|
| `model-deploy/templates/start.sh.j2` | **影子目录生成 + `SERVE_MODEL_PATH`**（`--model-path "$SERVE_MODEL_PATH"`；override 渲染块已删）+ `allow_longer_context` → `export SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN=1` |
| `model-deploy/templates/service.j2` | 同一开关渲染进 systemd `Environment=`（避免"命令行有、systemd 没有"的半生效） |
| `model-deploy/templates/e2e-test-config.j2` | sglang `env:` 块；`model_path` → 影子目录（`sglang is defined and sglang.shadow_model_dir`，对非 sglang profile 无影响） |
| `model-deploy/templates/e2e-test.sh.j2` | 拉起被测进程**之前**先跑生成器（e2e runner 不走 `start.sh`，否则会用原生 config 起） |
| `model-deploy/e2e-test.py` | `DeployConfig.env` + loader + `start_model` 里的 `env.update(config.env)` |
| `.github/workflows/ci.yml` | `py_compile`（门 + 生成器）+ 三个测试文件的 pytest 步骤 |

### 9.3 生成物（由 `generate-artifacts.py` 产出，非手写）

`sglang-coder390-1m-prod/{start.sh, services/sglang-coder390-1m.service, e2e-test.sh}`、`model-deploy/e2e-test-config/sglang-coder390-1m-prod.yaml`、`proxy-switch/profiles/sglang-coder390-1m-prod.json`。

全局 `python3 model-deploy/generate-artifacts.py --check` → **exit 0**（对其它所有 profile 零漂移）。生成时使用 `--no-restart`，未触碰 15721 上的代理。

### 9.4 未做 / 未碰

- **没有启停任何模型、没有 offload 现役 coder390**、没有改生产 profile、没有改 agent compact 阈值、没有做 GPU 长上下文测试。
- 只读地确认了 9070/9125 与 15721 的数据面，并跑了一次 `sglang_coder390_1m start` 的**预检**；实测（2026-10-19 15:56，生产正在跑）：
  - `[1/7] Not already running ✓`（1M-only 的 pgrep 不命中生产）
  - `[2/7] 门 0 RoPE 配置 ✓`（零 GPU）
  - `[3/7] REFUSED: port 9070 is occupied ✗`，并把**持有者 cmdline** 打出来（= 生产），exit 1
  - 全程没有 `systemctl` 调用、没有写 desired-state、**生产进程 9125 未受影响**
  - `sglang_coder390_1m status` 如实显示「本链路未运行」，**拒绝**把 9070 上生产实时指标当成本链路的数字
  - `sglang_coder390_1m check-config` → 独立 dry-run，exit 0（9 条判据）
- `/tmp/opencode/yarn_probe.py`、`/tmp/opencode/rope_dispatch.py`（§3.1 实测表的原型脚本，未进仓库）→ 其逻辑已固化进 `scripts/rope_config_gate.py` 与 `tests/test_rope_config_gate.py`。
- `~/.local/bin/sglang_coder390_1m` 符号链接**故意未建**（留给操作者的显式一步）。
- 未做（需 GPU 阶段）：`perfcheck` 的 coder390 profile、`PORT` 硬编码修复、>262K/1M fixture、门 1–5。
- **故意没加**的生成器检查：`generate-artifacts.py` 的 `--check` 在云 runner 上也跑（那里没有模型权重）。若把「`allow_longer_context` ⇒ override 必须完整」做成生成器门，就得读 `config.json`（原生 max/rope_theta），会让 `--check` 变成机器相关。因此架构上做了切分：**生成器管结构，门 0 管语义** —— 语义判据全部落在 `scripts/rope_config_gate.py` + 那两个离线测试里。

---

## 10. 参考

### 项目一手证据

- `HANDOFF-9070-longcontext-tps-2026-10-13.md` —— 旧 vLLM 链路的 CPU 悬崖（本文明确划清适用范围）
- `docs/coder390-perf-report-2026-10-14.md` §7 —— 2K→200K 上下文-速度曲线、1M 外推、prefix cache 对 TTFT 的干扰
- `docs/coder390-mixed-nvfp4-deployment-research-2026-10-14.md` —— 架构指纹、DFlash2 参数、`--kv-cache-dtype` 语义
- `docs/adr/0002`–`0005` —— REFUSE-TO-MEASURE / 双口径 / 不可变指纹记录 / 社区尺子为主标尺
- `AGENTS.md`「标准测试档位（V0）」「Test Lifecycle」「当前服役模型与上下文纪律」
- 本次新增（本文的实现）：`model-deploy/models/sglang-coder390-1m-prod.yaml`、`scripts/rope_config_gate.py`、`tests/test_rope_config_gate.py`、`tests/test_chain_identity.py`、`sglang-coder390-1m-prod/sglang_coder390_1m`
- 身份判据的消费者（§3.6）：`deploy-lib/deploylib/models.py:66-92`（`detect_cli_name`，最长 pattern 胜）、`scripts/watchdog.sh:126-152`（last-healthy-wins）、`model-deploy/generate-artifacts.py:128-165`（pattern 碰撞门 + kill pattern 渲染）
- 源码（只读，本机 SGLang `0.0.0.dev100+gace731417` / commit `e00930c54`）：`srt/utils/hf_transformers/config.py:324-336`、`srt/utils/hf_transformers/common.py:486-499,662-679`、`srt/configs/model_config.py:1109-1140`（含 1118-1134 的 `is_draft_model` 分支）、`srt/layers/rotary_embedding/factory.py:311-360`、`srt/layers/rotary_embedding/mrope.py:429-510`、`srt/arg_groups/speculative_hook.py:355,848-858`、`srt/mem_cache/kv_cache_configurator.py:2511-2540`
- 生成物链：`model-deploy/models/sglang-coder390-mixed-prod.yaml`、`model-deploy/templates/start.sh.j2`、`model-deploy/generate-artifacts.py`
- checkpoint 身份钉定：`config.json` sha256 `d1cc2af6971ae0bb…`（门 0 的 `config_identity` 判据用它）

### 上游

- [sglang PR #27983](https://github.com/sgl-project/sglang/pull/27983)（partial RoPE 合并，本机未含）、[#27974](https://github.com/sgl-project/sglang/issues/27974)、[#33505](https://github.com/sgl-project/sglang/issues/33505)、[#41227](https://github.com/sgl-project/sglang/issues/41227)
- [SGLang Qwen3.8-27B cookbook](https://lmsysorg.mintlify.app/cookbook/autoregressive/Qwen/Qwen3.8-27B)、[SGLang server arguments](https://docs.sglang.ai/advanced_features/server_arguments.html)
