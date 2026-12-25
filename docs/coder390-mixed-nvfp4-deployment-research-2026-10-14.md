# 调研报告：Qwen3.8-27B-Coder390（NVFP4 W4A4-W8A8 档）在本机与本项目的部署路径

> 日期: 2026-10-14 · 模型: `Merkyor/Qwen3.8-27B-Coder390-EfficientThink-Opus5.5-GPT6Astra-Grok4.7-DSV4Pro-K3-SFT-RLOO-MTP-DFlash2`（ModelScope，apache-2.0）
> 本地路径: `/home/xuefeiz2/models/Qwen3.8-27B-Coder390-EfficientThink-Opus5.5-GPT6Astra-Grok4.7-DSV4Pro-K3-SFT-RLOO-MTP-DFlash2/NVFP4/W4A4-W8A8/`
> 状态: **调研完成，未做任何部署动作**；9070 生产模型（`vllm-qwen38-fp8`）原样运行中

---

## 1. 结论先行

| 问题 | 结论 |
|---|---|
| 这是什么模型 | 官方 Qwen3.8-27B 的社区后训练版（SFT+SimPO→多轮 SFT/RLOO），专治「已有答案却停不下来、写满 94K 不出最终答案」；架构与生产现役 `Qwen3.8-27B-FP8` **完全相同**（`Qwen3_5ForConditionalGeneration`，64 层混合线性/全注意力） |
| 我们下载的是哪一档 | `NVFP4/W4A4-W8A8/`：MLP 走 NVFP4 W4A4（192 个目标）、注意力与线性注意力投影走 FP8 W8A8（208 个目标），ModelOpt MIXED_PRECISION；**完整多模态 + 内置 BF16 MTP 头 + 独立 DFlash2-FP8 草稿件** |
| 完整性 | ✅ 主包 18/18 + 草稿包 3/3 SHA256 全部 OK（2026-10-14 实跑） |
| 首选引擎 | **SGLang**（发布方唯一验证路径，「免补丁」；DFlash2 投机实测数据全部产自 SGLang；本机 SGLang 源码确认支持 DFLASH + mamba verify 路径） |
| vLLM 可行性 | 架构/量化格式/投机方法在 vLLM 0.21.0 的注册表里都在（`Qwen3_5ForConditionalGeneration` + `ModelOptMixedPrecisionConfig` + `dflash`），但**低于发布方要求的 vLLM ≥0.28（MTP）**，NVFP4 档发布方未在 vLLM 验证过 → 只适合作为对照实验，不作首选 |
| llama.cpp 可行性 | **不能直接加载**本包（safetensors NVFP4 混合精度）；需另下 GGUF 档（Q2/Q3/Q4/Q6_K/Q8_0 + mmproj，12.6–27 GiB，内置 MTP） |
| 预期收益（同款 GPU 参照） | 单卡 RTX PRO 6000 上与现役生产大致同族；DFlash2 C1 单请求 216.8 tok/s、C8 总吞吐 627.9；分数 172/442/88（GPQA/MMLU/LCB）vs 静态 FP8 档 178/450/90 → **质量略低于 FP8 档，速度路径已验证** |
| 落地本项目的工作量 | 新增 1 个 profile YAML + **模板扩展**（`start.sh.j2` 的 sglang 段当前没有 `--speculative-*` 透传）+ 生成物再生成 + 三阶段生命周期部署验证。约 1–2 小时改动，占 9070 约 10–20 分钟 |

---

## 2. 模型身份与来历（ModelScope README 事实）

- **谱系**：官方 Qwen3.8-27B（FP8，177/444/83）→ 社区 EfficientThink SFT+SimPO（171/442/89）→ K3 续训 SFT → week2 SFT → 第一轮 RLOO（182 组）→ merge SFT → 第二轮 RLOO（172 组）→ **Coder390**（178/445/90，动态 FP8 口径）。
- **解决的具体问题**：原版模型在局部已有答案后用 Wait/Actually 反复重推同一推导，写满 94K 上下文、最终答案为空。同口径下 GPQA 的 94K 截断从 4 降到 1，LCB 从 13 降到 3。
- **命名片段含义**（README 原表）：Coder=代码强化；390=三项均到 90；Opus5.5/GPT6Astra=出题金标与教师模型；Grok4.7=训练主持人；DSV4Pro/K3=教师轨迹；MTP/DFlash2=内置 BF16 MTP 头 / 配套 DFlash2 草稿。
- **本仓档位**（README 量化档表）：BF16、静态 FP8 Block128、NVFP4 W4A16、NVFP4 W4A4、**NVFP4 W4A4-W8A8（我们下的这档）**、NInfer 两档、INT8 W8A8、INT4 W4A16、GGUF 多档（`GGUF/`、`GGUF-NInfer/`）。
- **许可**：apache-2.0。

---

## 3. 磁盘事实（本机实测）

| 项 | 值 |
|---|---|
| 主包体积 | text-01..06 ≈ 21.98 GB + vision-bf16 0.92 GB + mtp-bf16 0.85 GB ≈ **22.75 GB**（README 记 22.1 GiB 不含草稿） |
| DFlash2 草稿 | `DFlash2-FP8/model.safetensors` **2.41 GB**（FP8 E4M3，128×128 block scale，q/k/v/fc/选择器/卷积/norm 保留 BF16；5 层 101 张量；manifest 载明 dequant 相对误差 0.0265，`engine_retest: pending`） |
| 合计占用 | 25 GB；磁盘剩余 199 GB ✅ |
| 完整性 | `sha256sum -c`：主包 18 文件全 OK；草稿包 3 文件全 OK |
| 下载方式 | ModelScope CLI（`.msc`/`.msdl_origin`/`.mv`），revision master，10-13 23:24 → 10-14 04:09 |

**架构指纹**（与生产 `Qwen3.8-27B-FP8` 逐项一致）：`Qwen3_5ForConditionalGeneration` / `qwen3_5`；64 层（3×linear_attention + 1×full_attention 循环）；hidden 5120、inter 17408、24Q/4KV、head_dim 256；GDN 线性注意力（16 K头×128、48 V头×128、conv 4）；partial_rotary 0.25；mrope interleaved（section [11,11,10]，theta 10M）；**max_position_embeddings = 262144（原生 256K，非 1M）**；MTP 1 层无专用 embedding；**mamba_ssm_dtype = float32**（注意：README 的启动命令用 `--mamba-ssm-dtype bfloat16`，与本模型 config.json 不一致——按本项目「以 config.json 为准」的惯例应取 float32）；多模态 `qwen3_5_vision`（depth 27、hidden 1152，333 个视觉张量全量在索引内）。

---

## 4. 引擎适配矩阵

### 4.1 SGLang（首选，发布方验证路径）

**本机 SGLang 状态**：editable 安装 main 源码（`/home/xuefeiz2/3rd/llm_inference/sglang`，commit `ace731417`，v0.5.9 之后，2026-08-16）。README 要求「官方 SGLang ≥ 0.5.19」——版本号无法直接比对 dev 构建，但**功能面已在源码确认**：

- `SpeculativeAlgorithm` builtins 含 **DFLASH**（`server_args.py:2055`）；
- `--speculative-dflash-block-size`（DFLASH 专用，= num-draft-tokens 的别名，`server_args.py:2094`）；
- `--speculative-draft-kv-cache-dtype {auto,fp8_e5m2,fp8_e4m3,bf16}`——**fp8_e4m3 可将草稿 KV 池减半**（5 层 DFLASH 草稿 bf16 下 10240 字节/token，`server_args.py:2166`）；
- DFlash 的 verify 走 `prepare_mamba_track_for_verify`（`server_args.py:5775`）——混合 SSM 架构 + 投机解码的路径存在；
- DFlash 负载自动启用 prefill 准入批量（`server_args.py:3351`）。

**发布方启动命令（本档原样可用，32K 上下文）**：

```bash
python -m sglang.launch_server \
  --model-path ./NVFP4/W4A4-W8A8 \
  --context-length 32768 \
  --max-running-requests 16 \
  --mamba-ssm-dtype bfloat16 \
  --speculative-algorithm DFLASH \
  --speculative-draft-model-path ./NVFP4/W4A4-W8A8/DFlash2-FP8 \
  --speculative-draft-model-quantization fp8 \
  --speculative-num-draft-tokens 8
```

MTP 备选（同档，把 `--model-path` 换成本档即可）：`--speculative-algorithm EAGLE --speculative-num-steps 3 --speculative-eagle-topk 1 --speculative-num-draft-tokens 4`（不传草稿路径）。**MTP 与 DFlash2 互斥**。

README 明示的边界：
- NVFP4 三档量化格式 **SGLang 自动识别，不加 `--quantization`**；
- 「NVFP4 只在 SGLang 上测过；vLLM 只在 FP8 包上验证过（不开 MTP）」；
- vLLM ≥ 0.28 才有 MTP；NVFP4+vLLM+MTP+TP≥2 有已知问题（vllm#52480，本机 TP=1 不适用）。

**本项目集成注意**（对着 `models/sglang-qwen38-nvfp4-prod.yaml` 的既有 profile）：
- 可直接复用的既有决策：`attention_backend: flashinfer`（SM120 验证）、`tool_call_parser: qwen3_coder`、`reasoning_parser: qwen3`、32GB RAM 编译内存三件套（`MAX_JOBS=1`、禁 prefill/decode CUDA graph、禁 flashinfer autotune）、`watchdog_timeout: 900`；
- `mamba_ssm_dtype` 取 config.json 的 **float32**（与 README 的 bfloat16 并列记录为待 A/B 项）；
- 模板缺口：`model-deploy/templates/start.sh.j2` 的 sglang 段**没有任何 `--speculative-*` 透传**——这是落地的唯一硬阻塞，需要按 SoT 纪律扩模板（见 §6）。

### 4.2 vLLM（对照实验路径，非首选）

本机 vLLM 0.21.0 的源码事实：
- 模型注册表有 `Qwen3_5ForConditionalGeneration → qwen3_5`（`registry.py:550`）✅
- 量化表有 `modelopt_mixed`，且 `ModelOptMixedPrecisionConfig` 的 docstring 就是「不同层不同算法（如 dense 层 FP8 + MoE 专家 NVFP4）」；本模型 `config.json` 的 `quantization_config` **自带 `quantized_layers`**（`quant_algo: MIXED_PRECISION`，`quant_method: modelopt`），正是它 preferred 的读取路径 ✅
- 投机侧 `DFlashModelTypes` 存在（`config/speculative.py:55`），且 draft 路径含 "dflash" 字样时有自动识别逻辑（`:657`）✅；但同文件 `:113` 注明 DFlash 需要非因果后端（如 FLASH_ATTN），而本项目 SM120 的 vLLM 侧结论是 `TRITON_ATTN`（见 AGENTS.md 约束 4）→ **vLLM+DFlash 在本机大概率不可行**。
- MTP 需要 vLLM ≥ 0.28（README），本机 0.21 ❌

**结论**：vLLM 可以试「无投机 + NVFP4 mixed 加载」（量化格式和架构都认，值得一次冒烟），但**速度承诺（DFlash2/MTP）在 vLLM 上拿不到**；不要用 vLLM 给这个模型定性能结论。

### 4.3 llama.cpp（需补下载 GGUF 档）

- 本包（NVFP4 safetensors）**llama.cpp 无法加载**；
- 路线：下载 `GGUF/` 档（Q2 LynnStyle 12.6 GiB / Q3 16.3 / Q4 18.5 / Q6_K 21.6 / Q8_0 27.1 GiB，均内置 MTP 头，llama.cpp 走 `--spec-type draft-mtp --spec-draft-n-max 4`，看图加 `GGUF/mmproj-*.gguf` 走 `--mmproj`）；
- 发布方参考：单卡 llama.cpp C4 MTP 190.8 tok/s（Q8_0 档）、C4 无投机 ~46（GGUF Q3 档）。

---

## 5. 官方参考性能（同款 GPU：单张 RTX PRO 6000 Blackwell 96GB，SGLang，32K 上下文，4K 生成上限，开思考）

**本档（W4A4-W8A8）完整实测表**（README §最佳 TPS，数据文件 `evaluation/BENCH_NVFP4_MIXED.json`，我们未下载该文件）：

| 投机 | 并发 | 总吞吐 tok/s | 单请求 tok/s(中位) | TTFT s(中位) | 接受长度 | 接受率 | 相对不开投机 |
|---|---|---:|---:|---:|---:|---:|---:|
| MTP | C1 | 99.9 | 116.3 | 0.17 | 2.865 | 0.621 | 1.61× |
| MTP | C8 | 417.2 | 83.2 | 0.18 | 2.647 | 0.549 | 1.33× |
| MTP | C16 | 580.2 | 69.4 | 0.19 | 2.772 | 0.591 | 1.24× |
| **DFlash2** | **C1** | **175.1** | **216.8** | 0.16 | 4.201 | 0.458 | 2.82× |
| DFlash2 | C4 | 395.0 | 152.4 | 0.19 | 3.995 | 0.427 | 2.02× |
| DFlash2 | **C8** | **627.9** | **132.4** | 0.19 | 3.828 | 0.404 | 2.00× |
| DFlash2 | C16 | 1,146.4 | 105.5 | 0.30 | 4.364 | 0.479 | 2.44× |
| 无投机 | C1 | 62.2 | 63.0 | 0.15 | — | — | 1.00× |
| 无投机 | C8 | 314.0 | 53.4 | 0.16 | — | — | 1.00× |
| 无投机 | C16 | 469.4 | 47.7 | 0.16 | — | — | 1.00× |

**发布方结论**：每一档并发 DFlash2 都优于 MTP；日常均衡 DFlash2·C8（总 627.9 / 单请求 132.4）；单请求最快 DFlash2·C1（216.8）；总吞吐最高 DFlash2·C16（1146.4）。

**本档分数**（单卡，SGLang，DFlash2）：GPQA **172**/198、MMLU **442**/500、LCB **88**/100。同族参照：W4A16 170/439/91、W4A4 167/440/92、静态 FP8 178/450/90、BF16 178/446/90、原版 Qwen3.8-27B FP8 177/444/83。

**⚠️ 口径对接（重要）**：GLOSSARY 里「α<0.5 基本白干、α>0.8 明确正收益」是 **MTP 口径**（接受长度=1+α）。DFlash2 的接受率只有 0.40–0.48，但接受长度 3.8–4.4、净收益 2.0–2.8×——**拿 MTP 阈值判 DFlash 会全盘误杀**。perfcheck 若要给这个模型当尺子，需要一条 DFlash 判据（接受长度 ≥3.5 视为健康，或直接用「相对不开投机的总吞吐比」）。

---

## 6. 本项目落地路径（提议，未执行）

### 6.1 唯一硬阻塞：模板透传

`model-deploy/templates/start.sh.j2` sglang 段（约 125–152 行）逐项渲染 `sglang.*` 键，但没有 spec 段。需要新增（示意）：

```jinja
{% if sglang.speculative %}  --speculative-algorithm {{ sglang.speculative.algorithm }} \
{% if sglang.speculative.draft_model_path %}  --speculative-draft-model-path {{ sglang.speculative.draft_model_path }} \
{% endif %}{% if sglang.speculative.draft_model_quantization %}  --speculative-draft-model-quantization {{ sglang.speculative.draft_model_quantization }} \
{% endif %}{% if sglang.speculative.num_draft_tokens %}  --speculative-num-draft-tokens {{ sglang.speculative.num_draft_tokens }} \
{% endif %}{% if sglang.speculative.num_steps %}  --speculative-num-steps {{ sglang.speculative.num_steps }} \
{% endif %}{% if sglang.speculative.eagle_topk %}  --speculative-eagle-topk {{ sglang.speculative.eagle_topk }} \
{% endif %}{% if sglang.speculative.draft_kv_cache_dtype %}  --speculative-draft-kv-cache-dtype {{ sglang.speculative.draft_kv_cache_dtype }} \
{% endif %}{% endif %}
```

改完必须 `python3 model-deploy/generate-artifacts.py --check` 退出 0（CI 漂移门禁）。

### 6.2 新 profile 草稿（`models/sglang-coder390-mixed-prod.yaml`，示意）

```yaml
id: sglang-coder390-mixed-prod
model:
  display_name: Qwen3.8-27B-Coder390-NVFP4-W4A4-W8A8
  path: /home/xuefeiz2/models/Qwen3.8-27B-Coder390-EfficientThink-Opus5.5-GPT6Astra-Grok4.7-DSV4Pro-K3-SFT-RLOO-MTP-DFlash2/NVFP4/W4A4-W8A8
  served_name: Qwen3.6-27B-FP8        # 固定 alias，所有 agent 只认这个名字
service:
  name: sglang-coder390-mixed
  cli_name: sglang_coder390_mixed
engine:
  type: sglang
  venv: ~/.venv
  # env：沿用 nvfp4 profile 的 32GB 编译内存三件套（MAX_JOBS=1 等）
sglang:
  tp_size: 1
  mem_fraction_static: 0.80           # 权重 ~22.8GB + 草稿 2.4GB，95.6GB 卡上余量充足
  context_length: 262144              # 原生 256K；1M 需 YaRN 扩展，未验证前不动
  attention_backend: flashinfer
  tool_call_parser: qwen3_coder
  reasoning_parser: qwen3
  mamba_ssm_dtype: float32            # 来自 config.json（README 命令为 bfloat16，留作 A/B）
  max_running_requests: 8             # 生产默认交互场景；发布方推荐 C1–C8
  chunked_prefill_size: 2048
  disable_prefill_cuda_graph: true    # 32GB RAM 编译内存纪律（沿用）
  disable_decode_cuda_graph: true
  disable_flashinfer_autotune: true
  watchdog_timeout: 900
  default_chat_template_kwargs: '{"enable_thinking": false}'   # 初始保守，见 §7 风险 1
  speculative:
    algorithm: DFLASH
    draft_model_path: <上述 path>/DFlash2-FP8
    draft_model_quantization: fp8
    num_draft_tokens: 8
    draft_kv_cache_dtype: fp8_e4m3    # 草稿 KV 池减半（server_args 明示）
```

`fail_safe.restore_service` 指向 `vllm-qwen38-fp8`；proxy/litellm 注册走既有 `deploy-lib/litellm-register.sh`（alias 不变，Agent 无感切换）。

### 6.3 验证计划（部署后）

1. **环境门**：`perfcheck env` exit 3 就停（生产+训练同卡是常态）；
2. **加载验证**：启动日志 spec decode 初始化行 + `curl /v1/models` + 路由验证（15721 真实请求）；
3. **正确性**：profile E2E（basic-chat / streaming）+ **长生成思考行为专项**（本模型的卖点：给定一道难题，看是否正常收敛而不是写满 94K）+ tool-call e2e（投机解码改输出节奏，Issue #11 历史回归风险）+ SSE 流式回归（`proxy-switch/tests/test_streaming_sse.py` 必跑）；
4. **性能**：`perfcheck probe/segments/alpha` + 今夜 sub-agent 交付的 `bench_serve`（random + prefix_repetition 数据集，community 口径）——**两套口径对照发布方同卡数据**（C1/C8 两档即可）；
5. **DFlash 指标**：SGLang `:metrics` 的 spec 计数器算接受长度/率；按 §5 的 DFlash 判据，不用 MTP 阈值；
6. **恢复**：三阶段生命周期 Phase 3 恢复 `vllm-qwen38-fp8` + 端口/路由验证。

---

## 7. 风险清单（按严重度）

1. **NVFP4 长生成退化（本机有前科）**：`sglang-qwen38-nvfp4-prod`（Unsloth Dynamic V3 导出，不同来源）实测「思考模式下长生成崩成重复循环、content 永空」，根因判定为 NVFP4 W4A4 量化损伤、部署层无法修复，最终该 profile 只允许短回复。本模型同为 NVFP4（MLP W4A4），虽发布方在同卡跑过全量三联（截断/空答很少）且分数正常，**长生成 + tool-call 场景必须专项验证**再决定能否进生产 alias。缓解：初始 `enable_thinking: false`，或直接上 W4A16 档（多 ~2GB，分数更高：170/439/91，无 W4A4 的激活量化）。
2. **SGLang dev 构建年龄**：本机 checkout 2026-08-16（v0.5.9 之后），README 要求 ≥0.5.19；功能面已确认覆盖，但 8→10 月间的修复不在——冒烟不过就地 checkout 新版再试。
3. **mamba_ssm_dtype 分歧**：config 说 float32，README 命令用 bfloat16（发布方 96GB 卡的选择）。float32 更稳（本项目惯例），显存差 ~2–4GB，可后补 A/B。
4. **上下文 256K ≠ 现役 1M**：现役生产走 YaRN 到 1M；本模型原生 262144。opencode 长 session（~150K）不受影响，但「1M 上下文」能力会丢——是否值得为它扩 YaRN 单独评估。
5. **多模态走代理链路**：视觉塔全套在包里，SGLang/vLLM 原样支持；但 LiteLLM 的 anthropic/ messages 路径传图未验证（Claude Code 场景用不到，仅作能力验收）。
6. **质量略低于 FP8 档**：172/442/88 vs 178/450/90。若目标是「比现役生产更强」，本档不是；若目标是「治长思考不停」，它正是药方——**两者可能是同一个演进路线的两步**。

---

## 8. 历史崩溃经验（用户 2026-10-14 补充，本机 NVFP4 专项）

> 「以前在当前电脑上尝试部署 Qwen3.6 的 NVFP4 模型，遇到需要升级 vLLM 版本；升级之后，还是会造成 GPU crash → 系统不响应的问题。」——用户原话。这不是孤例，与本项目两处归档互相印证：

| 历史事件 | 归档位置 | 根因定性 |
|---|---|---|
| `nvfp4-prod` 冻结 | AGENTS.md「Frozen / Do Not Touch」 | NVFP4 部署「on hold」——本机最就是用血换来的结论 |
| `sglang-qwen38-nvfp4` 2026-08-27 系统挂死 | `models/sglang-qwen38-nvfp4-prod.yaml` 注释 | **32GB RAM 下 CUDA graph capture 阶段 Triton 编译 29 秒 +25.6GB 不可回收 → 内存+swap 打爆 → 系统挂死**；另记录 FP4 GEMM 内核首次编译 >5 分钟、watchdog 误杀 |
| vLLM 升级后仍 GPU crash | 用户口述（本文档收编） | 升级引擎解决不了 SM120 FP4 kernel 层面的问题 |

**本机 NVFP4 类部署的硬约束（任何新 NVFP4 profile 必须逐条满足）**：

1. **先看 RAM 再看显存**：30GB 内存的机器上，「爆内存→系统挂死」比「爆显存」更致命（显存 OOM 只杀进程， RAM 爆杀系统）。启动前 `free -g`，available <8GB 不要启动。
2. **编译内存三件套必开**：`MAX_JOBS=1`（禁 inductor 24 线程并发编译）+ `disable_prefill_cuda_graph` + `disable_decode_cuda_graph`。缺一项就是在复刻 2026-08-27。
3. **禁 flashinfer autotune**（运行时搜索编译大量 kernel，内存爆炸）。
4. **watchdog ≥900s**：FP4 内核首编 >5 分钟，默认 300s 会误判自杀。
5. **多模态避开 flashinfer FP4 路径**：Coder390 W4A4-W8A8 加载日志实测 `Multimodal attention backend not set. Use triton_attn` → 视觉塔自动走 triton_attn，这条恰好绕开 flashinfer 的 SM120 FP4 GEMM（flashinfer#4253 那头的问题面）。
6. **升级引擎不是解法**：vLLM 0.21→0.28 升级解决不了 SM120 FP4 kernel 崩溃（用户实测）。要绕，不要升。
7. **加载期监控信号**：`free -g` available 持续下降 + swap used 上升 = 2026-08-27 复刻中 → 立即 `systemctl --user stop <svc>` + `fuser -k 9070/tcp`。
8. **良性噪音不要误判**：本机 `journalctl -k` 里 `nv_drm_dumb_map_offset ... gem object` 错误是无头服务器显示映射的良性刷屏（2026-10-14 当天 13719 条，与 GPU 负载无关），**真正的崩溃前兆是 Xid / nvrm 错误，不是 drm**。排查时先比对时间戳基线再下结论。

---

## 8.1 升级评估（2026-10-14，DFlash2 阻塞的解法）

**问题**：本机 SGLang 是 editable 源码安装（`/home/xuefeiz2/3rd/llm_inference/sglang`，commit `ace731417`，2026-08-16，v0.5.9 之后），只有 v1 的 `DFlashDraftModel`；Coder390 包的草稿 config 声明 `architectures: ['DFlash2DraftModel']`（发布方 2026-10-08 后的新格式，128×128 分块 scale），本机构建不认 → 草稿加载抛 `ValueError: Cannot find model module. 'DFlash2DraftModel' is not a registered model`（干净失败，非 GPU crash）。

**上游事实（已 fetch 验证）**：
- 上游 tag 到 **v0.5.21**；v0.5.21 的 `EntryClass` 含 `DFlash2DraftModel`（`DFlashDraftModel` 子类，补新草稿 config 注册）——正是发布方 README 实测版本（SGLang 0.5.21）。
- 依赖差距（`git show v0.5.21:python/pyproject.toml` vs 本机已装）：`sglang-kernel` 0.4.6.post1→**0.4.7**、`flashinfer-python` 0.6.17→**0.6.18**、`torch` 两边都 **2.13.0（不用动）**。
- 本机 pip 走清华源（`~/.config/pip/pip.conf`），不依赖 WARP；git 直连 github 正常。
- 本地 checkout **干净无本地补丁**（`git status` 空）→ 切换安全，回滚 = 一个 `git checkout`。

**结论**：
| 引擎 | 是否需要升级 | 理由 |
|---|---|---|
| **SGLang** | **需要**（目标 v0.5.21） | DFlash2 草稿格式是 2026-10 的产物，本机 8 月构建缺 `DFlash2DraftModel` 注册；README 要求 ≥0.5.19、实测 0.5.21 |
| **vLLM** | **不升** | ① 发布方给本模型的引擎就是 SGLang，vLLM 只验证过 FP8 包（不开 MTP）；② vLLM 的 DFlash 要 FLASH_ATTN 非因果后端，与 SM120 的 TRITON_ATTN 结论冲突；③ 生产 vLLM（vllm-prod/.venv）是 Claude Code 自己的后端，升级它是本机最高风险操作，且用户历史已验证「升 vLLM 不解决 NVFP4 问题」 |

**升级方案（2026-10-14 已执行）**：
```bash
cd /home/xuefeiz2/3rd/llm_inference/sglang
git tag pre-dflash2-20261014 ace731417          # 回滚锚点（已建）
git fetch origin tag v0.5.21 --depth=1          # 已完成
git checkout v0.5.21                            # → commit e00930c54，import 冒烟 OK
~/.venv/bin/python -m pip install sglang-kernel==0.4.7 flashinfer-python==0.6.18
```
执行结果：`DFlash2DraftModel` import OK；pip dry-run 证只装这两个包（torch 2.13.0 不动）；`pip check` 的两类告警均已甄别为噪音——① `sglang ... requires 0.6.17/0.4.6.post1` 是 editable 旧 dist-info 的陈旧元数据（源已切 v0.5.21，其 pyproject 要的正是 0.6.18+0.4.7）；② vllm/agent-search 的不匹配是先前存在（dry-run 证明非本次引入）。生产 vLLM 在 vllm-prod/.venv（独立），不受影响；`~/.venv` 内在跑服务为 litellm（不用 kernel/flashinfer）。

**影响面**：`~/.venv` 与该源码目录被 4 个 profile 共享（sglang-qwen38-fp8-prod / sglang-qwen38-prod / sglang-qwen38-nvfp4-prod / 新 coder390），升级后它们下次启动都跑 v0.5.21——需要在 coder390 复测后补一个既有 profile 冒烟隔离回归。**回滚**：`git checkout pre-dflash2-20261014` + `pip install sglang-kernel==0.4.6.post1 flashinfer-python==0.6.17`。

### 8.2 部署尝试记录（A/B 现场日志）

| # | 时间 | 配置 | 结果 |
|---|---|---|---|
| 1 | 10:12–10:19 | SGLang @ ace731417 + DFlash2 | **失败**：权重加载正常（265.9s，21.84GB，剩 71.55GB 显存，`quant=modelopt_mixed` 正确识别，多模态自动选 triton_attn）→ 草稿加载抛 `ValueError: 'DFlash2DraftModel' is not a registered model`（架构名不认）。无 GPU crash、无 Xid、无 OOM、系统全程响应——编译三件套把内存峰值压在 9.8G。**结论：流程/显存/编译纪律全部验证通过，只差引擎版本。** |
| 2 | 10:52–11:05 | SGLang @ v0.5.21 + DFlash2 | **失败（卡死，非崩溃）**：升级立即生效——`DFlash2DraftModel` 草稿加载成功（2.38GB, `quant=fp8, fmt=e4m3`）、`DFLASH draft runner ready`、block_size=8、fused KV materialization n_layers=5。**但所有生成请求在进入调度器之前挂死**：`num_running_reqs=0`/`num_queue_reqs=0`/GPU 0%，`/v1/chat/completions` 与 `/v1/completions` 双路径同样；engine 本身是通的（`DFLASH sampling pre-warm bs=8` 走通，warmup  bypass tokenizer）；主线程 ep_poll + 一堆 futex 等待（无忙等、无 D 状态）；重启无效（140s 就绪后再次挂死）。生产下线 20 分钟后按纪律恢复。 |
| 3 | 11:26– | SGLang @ v0.5.21 + DFlash2 + log-requests | **虚惊——测试方法错误，不是引擎缺陷**：见 §8.3 |

**两次窗口间的铁律已执行**：Phase 1 记录（vllm-qwen38-fp8, pid 每次不同）→ Phase 2 停/起 → Phase 4 恢复 + 后端直连 + 代理双路径真实推理验证。9070 空窗 ~10 分钟内完成，未超时。

---

## 8.3 虚惊一场：「首请求卡死」是测试方法错误（2026-10-14 三次窗口的最终结论）

**症状回顾**：三轮窗口都观察到「请求发出后 60–120s 无响应、`num_running_reqs=0`、GPU 0%」，一度判定为调度器前挂死、引擎 bug、重启无效。

**真相**：
1. **本模型开箱 `enable_thinking=true`（xhigh reasoning）**。非 stream 的 `/v1/chat/completions` 必须**在服务端把整段思考生成完**才返回 HTTP body；我的测试用 `max_tokens: 16`（思考都装不完），于是 curl「看起来」永久挂起。
2. **决定性证据**（第三轮 `--log-requests` 抓到）：日志里同期有 OpenClaw 代理的真实流量 `POST /v1/messages → 200 OK`、`Prefill batch #new-seq: 1 #new-token: 122`——**引擎一直在正常服务别人**；`num_running_reqs=0` 是指标采样时机 + 该请求早已完成 decode 的综合假象。
3. **项目里早有这条铁律而我违反了**：`scripts/perfcheck/suite.py:46-50` 的 `CORRECTNESS_MAX_TOKENS = 64` 注释原文——「开 thinking 的 reasoning 模型会用满 32 token 的配额只输出思考，一个字答案也不给——这正是 HANDOFF §9 记录过的 verify_routing 假警报的同一个坑」。同一个坑连踩三次，每次都靠新仪器才排除，**根因是没先读自己项目的 GLOSSARY/suite 注释**。

**修好后的实测（同一服务，11:37 起）**：
| 指标 | 实测 | 发布方（同卡 W4A4-W8A8） | 现役生产 (vLLM+MTP) |
|---|---:|---:|---:|
| spec_accept_length | **3.60**（流量混杂窗口） | 3.83–4.36 | — |
| spec_accept_rate | 0.37（混杂）/ 0.23（纯 decode） | 0.40–0.48 | — |
| solo decode（热态） | **88.1 tok/s**（TTFT 0.21s） | 216.8（32K×4K 工况） | ~73.6 |
| /v1/messages、stream、非stream 三路 | 全部正常出字 | — | — |

**判读**：88.1 vs 216.8 是**工况不可比**（2K×120 token vs 32K×4K token；DFlash2 的 8-draft 摊薄在长生成才吃得满），不是性能不达标。**机制确认正常工作**：接受长度 3.6 意味着每步产出 3.6 token。

**正确测试纪律（已固化进 GLOSSARY 的做法，任何 reasoning 模型都适用）**：
1. 测 decode 一律 `chat_template_kwargs: {"enable_thinking": false}` 或 `reasoning_parser` 分流后只量 content；
2. 非 stream 请求的 `max_tokens` 必须远大于思考预算，否则等的是思考不是卡死；
3. 判定「卡死」前先看**别人的流量是否在出字**（access log 的 200 OK）——单请求无响应 + 他人正常 = 我的请求形态问题，不是引擎问题。

**顺带发现（待修，未动手）**：`env_gate.py` 的 `gpu_compute_apps` 白名单只认 vLLM 进程模式，会把 **SGLang 被测服务自己**（`~/.venv/bin/python` + `sglang::scheduler` 子进程，占 74.8GB）误判为「外来 compute app」→ 对任何 sglang profile 恒 exit 3。这是 T0–T6 覆盖缺口（只测了 vllm engine 的指纹），修的方案是把 `engine_identity()` 已识别的 pid 集合从外来进程里排除。

## 8.4 性能基线与 A/B 阶梯（2026-10-14 实测，进行中）

**本机实测基线（SGLang v0.5.21 + DFlash2 + 全 CUDA graph 禁用 + ssm float32）**：

| 工况 | 内部尺子（probe，轻客户端） | 社区尺子（vllm bench serve，重客户端） | 发布方同卡参照 |
|---|---:|---:|---:|
| solo 2K ctx | **88.1 tok/s** | c1 被门禁换拒（swap 噪音 0.008–0.01 MiB/s） | 216.8（32K×4K） |
| solo 16.5K ctx | 47.8 tok/s | — | — |
| 并发 4 | **aggregate 224.6**（单流 63） | **91.4**（ITL p50 69.8ms，per_req 25.9） | 395.0 / 152.4 |
| 167K 长上下文（jcode 工况） | 纯 decode ~36–39 tok/s（jcode 自身日志 decode_throughput 39.3） | — | 未测该档 |
| spec 接受长度 | 3.40（短）/ 4.65（长 ctx 后） | 3.43（c1 期）/ 2.62（c4 期） | 3.83–4.36 |

**步耗时拆解**：我方 solo 88 tok/s ÷ 接受长度 3.4 ≈ **38.6ms/步**；发布方 216.8 ÷ 4.2 ≈ **19.4ms/步**——每步慢 2 倍，这是全部差距的来源。两个已确认的可疑项：① CUDA graph 全程禁用（`cuda graph: False`，发布方开着）；② mamba_ssm_dtype=float32（发布方用 bf16）。

**A/B 阶梯（按「发布方证据 × 风险」排序）**：
1. ~~`mamba_ssm_dtype: bfloat16`~~ **已测，负优化，回退**（见下）
2. `--kv-cache-dtype fp8`（待）——长上下文容量翻倍（对标旧 vLLM 生产的 fp8 KV）
3. decode CUDA graph（`--cuda-graph-max-bs-decode 8`，最后做）——唯一可能逼近发布方步耗的一步，但 Triton 编译吃内存，**必须带 RAM 看门狗**（2026-08-27 系统挂死就是它；available <3GiB 立即杀）

### A/B#1 结论：`mamba_ssm_dtype` bfloat16 = 负优化（已回退 float32）

| 指标 | float32 基线 | bfloat16 热测（同参数） | 判定 |
|---|---:|---:|---|
| solo warm | 88.1 tok/s | 68.7 tok/s | **-22%** ❌ |
| c4 aggregate | 224.6 | 187.1 | **-17%** ❌ |
| 每步耗时 | 38.6ms | 60ms | 恶化 55% |
| 接受长度 | 3.40 | 4.14 | +22%（唯一收益） |
| SSM 中间态缓存 | 10.12GB | 5.06GB | 确实减半 |

**机制解释**：省带宽的预期落空——SSM 中间态虽减半，但每步反而更慢，bf16 的 GDN kernel 疑似走带类型转换的慢路径。config.json 本就取 float32，回退是对的。**教训**：发布方命令里的 flag 不一定适配本机（它是 96GB 大卡环境）；「减半显存 → 更快」的直觉在 kernel 路径未验证前不成立。

**A/B 方法论备注（本次踩坑）**：bf16 首测 solo 51.4/c4 145.9 是**冷启动污染**（重启后 TTFT 5.8s 含 JIT 编译）——所有 A/B 必须在引擎热身后用**与基线完全相同的参数**测（solo n=120 / c4 batch=4 n=120），否则数字不可比。

**纪律备注**：本轮 bench 测量用了显式策略覆盖（外来进程阈值 256→1024MiB + pmon 证据 `sm=-`），覆盖与证据写进 cell 记录（`env_override` 字段），不假装干净。

**门禁灵敏度问题（待修，未动手）**：`max_swap_io_mib_s` 阈值贴近噪音——0.008–0.01 MiB/s（8–10KB/s 页面回写）即触发 CONTAMINATED，而同样的窗口 c4 能过 c1 被拒。修法：把 swap I/O 判据改成「持续 N 秒超过阈值」或抬高到 ≥0.05 MiB/s，改阈值要一并改单测与 ADR-0002。

---

## 9. 引用

- ModelScope 模型卡（README 原文已存档于本机，含全部启动命令与实测表）：`Merkyor/Qwen3.8-27B-Coder390-...-MTP-DFlash2`
- 本机源码：`~/.venv` sglang editable → `/home/xuefeiz2/3rd/llm_inference/sglang`（server_args.py:2055/2094/2166/3351/5775）；`vllm-prod/.venv` vLLM 0.21.0（registry.py:550、quantization/modelopt.py:2196、config/speculative.py:55/113）
- 本项目：`model-deploy/models/sglang-qwen38-nvfp4-prod.yaml`（模板与既有决策）、`model-deploy/templates/start.sh.j2`、`GLOSSARY.md`、`docs/perfcheck-verification-framework.md`
- 校验记录：主包 `sha256sum -c SHA256SUMS` 18/18 OK；草稿包 3/3 OK（2026-10-14）
