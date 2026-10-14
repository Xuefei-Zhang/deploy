# 学术基准评估链（lm-eval）—— 配置与使用手册

> 2026-10-14 建成并冒烟通过（gsm8k ×3 = 66.7%）。
> 目的：给 Coder390（及任何后续模型）提供与**发布方同口径**的学术基准能力（GPQA/MMLU/LCB/SWE-bench 类），作为质量对比的第三层证据。
> 设计原则：**独立后端、不抢生产 API、零主观判分**。

---

## 1. 这套东西是什么（给未来的自己）

lm-eval（EleutherAI lm-evaluation-harness，`lm_eval 0.4.13`）是学术界事实标准：
**每个任务 = 一份数据集（考卷）+ 出题模板 + 判分函数**，本机已注册 **14,683** 个任务
（mmlu 按学科拆 2259 个、gpqa 16 个、gsm8k 11 个、hellaswag 32 个…）。

两种判分机制（理解 harness 的关键）：
| 机制 | 用于 | 做法 |
|---|---|---|
| **loglikelihood** | 选择题（mmlu/gpqa/hellaswag） | 每题把「题目+选项X」各发一次请求（只要续写对数概率），概率最高者当选——**不依赖模型肯不肯输出字母** |
| **generate** | 生成题（gsm8k/livecodebench） | 让模型写，规则抽答案（gsm8k 抽 `#### 42`） |

## 2. 环境（全部就绪）

| 项 | 值 |
|---|---|
| venv | `/home/xuefeiz2/eval-harness/.venv`（独立，不污染任何现有环境） |
| 包 | lm-eval 0.4.13 **+ `lm-eval[api]`**（tenacity/aiohttp）+ transformers（tokenizer；无需 torch，PyTorch 未装也能跑 API 模式） |
| **数据集源** | `export HF_ENDPOINT=https://hf-mirror.com`（**必须**——huggingface.co 直连超时，镜像 0.6s 通；镜像全量同步 HF，属国内标准做法） |
| pip 源 | 清华源（`~/.config/pip/pip.conf` 已配） |

## 3. 跑法（两条命令的事）

**冒烟/生成题（gsm8k）**：
```bash
export HF_ENDPOINT=https://hf-mirror.com
cd /home/xuefeiz2/eval-harness
./.venv/bin/lm-eval run --model local-completions \
  --model_args base_url=http://127.0.0.1:9070/v1/completions,\
model=Qwen3.6-27B-FP8,\
tokenizer=/home/xuefeiz2/models/Qwen3.8-27B-Coder390-EfficientThink-Opus5.5-GPT6Astra-Grok4.7-DSV4Pro-K3-SFT-RLOO-MTP-DFlash2/NVFP4/W4A4-W8A8,\
num_concurrent=4 \
  --tasks gsm8k --limit 20 --log_samples --output_path results/<名字>
```

**⚠️ 三个本机特有坑（都踩过了）**：
1. **base_url 必须是完整端点 URL**（`.../v1/completions`）——lm-eval `requests.post(self.base_url)` 直接 POST，传 `.../v1` 会 404（首跑即踩）。
2. **`tokenizer=` 必须指向本地 checkpoint 目录**——`Qwen3.6-27B-FP8` 是 alias 不是 HF id，不传会去 HF 查找然后 OSError。
3. **`--output_path` 必填**（用了 `--log_samples` 的话），否则启动即 ValueError。
4. lm-eval 0.4.13 的 `--tasks list` 不是列任务（会被当任务名）；列任务用 python `TaskManager().all_tasks`。

**选择题（mmlu/gpqa/hellaswag）尚未验证**：需要服务端 `logprobs` 支持（SGLang 的 completions logprobs 行为待测）。首跑建议 `--limit 5` 小样本验判分链，再放全量。

## 4. 与发布方数字同口径的任务清单（建议集）

| 任务 | 题量 | 发布方（W4A4-W8A8 档） | 说明 |
|---|---:|---:|---|
| gpqa_diamond | 198 | 172 | 研究生级理化生，硬推理 |
| mmlu（57 科合并） | ~14,042 | 442/500 | 知识广度；可拆科跑 |
| livecodebench / lcb | 100 | 88 | 编程；需跑测试用例 |
| gsm8k | 1,319 | —（补测） | 数学生成，本次已跑通链路 |

**注意**：发布方三项均为「单卡、SGLang、DFlash2、100K 上下文」口径；本机跑时保持 `num_concurrent` 一致（他们用 C8，我们测 C1/C4 两档）。

## 5. 独立后端（9071 评估实例）

profile 已生成：`model-deploy/models/sglang-coder390-eval.yaml`（端口 **9071**、`mem_fraction_static: 0.38`、**禁全部 CUDA graph**——双实例同时编译 Triton 会爆 30GB RAM，正是 2026-08-27 系统挂死的雷区、**不过代理**）。lm-eval 直连 9071，agent 路径（9070/15721）完全不受影响。

**启用前提（GPU 算账）**：生产 9070 当前 `mem_fraction 0.75`（73.4GB）+ 评估 0.38（36.4GB）= 109.8GB > 95.7GB，**塞不下**。双实例共存需先把生产降到 **0.55**（52.7GB）：
```
生产 .55 + 评估 .38 + sinsoft .017 = 0.947 ≤ 1.0 ✓
```
生产降到 .55 仍余 30GB KV（200K 会话单请求仅需 ~0.8GB，无损）。**代价：一次生产重启窗口（~3 分钟）+ 双实例 host RAM 压力（30GB 机器、已 9GB swap），需 RAM 看门狗陪跑。**

## 6. 冒烟已知问题（评估设计输入）

**思考模型的原始完成行为不适配通用考卷格式**：gsm8k 第三题输出带 `Assistant:` 前缀且未用 `#### N` 收尾 → flexible-extract 判错（题其实会做）。这类“格式罚分”会系统性低估模型。候选解法（正式跑之前要定）：
- gsm8k 类生成题：在 prompt 尾部加格式指令（`End with '#### <answer>'.`），两模型同规则，公平且可复现；
- 选择题走 loglikelihood（若 SGLang logprobs 可用）则天然免疫格式问题——**优先用选择题家族（mmlu/gpqa/hellaswag）做跨模型对比**。
