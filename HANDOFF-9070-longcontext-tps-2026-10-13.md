# HANDOFF — 9070 长上下文 TPS 悬崖调查

> 日期：2026-10-13 · 机器：xuefeiz2-server · 服务：`vllm-qwen38-fp8`（端口 9070）+ `cc-switch-proxy`（15721）
> 状态：**主问题已结案并已恢复现场；一个子问题（26ms/步的 CPU 热点）未解，卡在权限上**

---

## 1. 一句话结论

用户看到"只有 16 tps"，而同一个 agent 之前测出 70+ tps —— **两个数字都是真的，同一个进程，差别只在上下文长度**。MTP（投机解码）工作完全正常，它不是原因：

- 短上下文（~2K）：solo **77.2 tok/s**（`warm_tok_s`）
- 长上下文（~156K，opencode 那种长 session）：**15 tok/s**

瓶颈是 **vLLM engine 主线程的单核 CPU 开销**（每步约 26ms，且随上下文以约 **0.6ms / 1K tokens** 线性增长），而 GPU 全程只用到约 **14% 显存带宽**。吞吐满足：

```
tok/s = (1 + α) / 每步CPU秒数          α = MTP 验收率（实测 0.74–0.97）
```

代入验证：短上下文 `1.97 tok/步 ÷ (1/77.2) = 77.2` → 每步约 25.5ms；长上下文 `1.82 ÷ 0.1192s = 15.3 tok/s` ✓（正是线上看到的 15.6）。
即：**同一套公式，两个上下文长度，两个数字。**

---

## 2. 现场事实（复现起点）

```bash
ss -tlnp | grep 9070            # vllm, pid 1213707（本次调查结束时）
systemctl --user is-active vllm-qwen38-fp8 cc-switch-proxy   # active / active
```

| 项 | 值 | 来源 |
|---|---|---|
| 模型 | `Qwen3.8-27B-FP8`，served alias `Qwen3.6-27B-FP8` | `/v1/models` |
| 关键参数 | `max-model-len 1048576`、`kv-cache-dtype fp8`、`quantization fp8`、`max-num-seqs 8`、`max-num-batched-tokens 16384`、`--async-scheduling` | `/proc/<pid>/cmdline` |
| 投机解码 | `{"method":"mtp","num_speculative_tokens":1}` | 同上 |
| KV cache 容量 | 1,465,818 tokens；单请求 1,048,576 时最大并发 **1.40x** | journal `kv_cache_utils.py:1710` |
| 权重 | 单步读约 27.5 GiB + KV（32 KB/token × ctx） | `perfcheck theory` |

配置的单一事实源是 [`model-deploy/models/qwen38-fp8-prod.yaml`](model-deploy/models/qwen38-fp8-prod.yaml)（已含第 6 节负结果的注释），生成物是 [`qwen38-fp8-prod/start.sh`](qwen38-fp8-prod/start.sh)，漂移门禁 `model-deploy/generate-artifacts.py --check`。

---

## 3. 怎么理解这些数字

**核心心智模型：这里的吞吐是被"步数 × 每步开销"锁死的，不是被显卡锁死的。**

1. **每步 = 一次全模型前向**（读 27.5 GiB 权重）。MTP 让每步多产出 `1+α ≈ 1.8` 个 token —— 所以 MTP 是"摊薄固定开销"的手段，不是提高显卡利用率的手段。
2. **每步开销里，显卡只占一小部分。** 实测（长上下文现场）：
   - `utilization.memory = 19%`（注意这是**占空比**口径，不等于带宽占用率）。按每步实际搬运 ~33 GiB（权重 27.5 + KV ~5.6）÷ ~130ms 推算，有效带宽约 **253 GB/s ≈ 理论 1792 GB/s 的 14%**
   - 功耗 200W / 450W；SM 2790/3090 MHz；显存 13365/14001 MHz；无降频；ECC off
   - 141 个线程里 **只有主线程 `VLLM::EngineCore` 吃满 100% 一个核**（其余 140 个 ≤0.1%）
   - 同一时刻我在 vLLM 服务期间跑 GEMM 拿到 **218 TFLOPS bf16**（比 10-12 存档的 160 还高）→ 显卡健康
3. **上下文越长，每步越贵的部分在 CPU 侧**，实测曲线（同一进程、同一 MTP 配置、batch=1）：

   | prompt tokens | ITL p50 | 等效 tok/s | engine CPU |
   |---|---|---|---|
   | 19,628 | 36.6 ms | 38.7 | 98% |
   | 39,178 | 48.5 ms | 20.8 | 101% |
   | 78,280 | 72.1 ms | 8.9 | 100% |
   | 156,484 | 119.2 ms | 5.3 | 100.5% |

4. **注意 ITL ≠ e2e 速率。** 我最初用 `tok/s = completion_tokens / 整段墙钟` 得到过一版 5.3 tok/s 的假数据，因为整段墙钟里含冷 prefill（copies=8 冷前缀时 TTFT 可达 200s）。**比跨配置只能用 ITL（纯 decode），不能用 e2e。** 这一点在 `.scratch/longctx-probe.py` 里已经区分开了。

---

## 4. 复现标尺（下次继续请直接用这个）

`.scratch/longctx-probe.py` —— 同一份真实长文本构造指定 token 数的 prompt，流式生成，同时记录 ITL、server 计数器步速、engine 线程 CPU。

```bash
cd /home/xuefeiz2/deploy
python3 .scratch/longctx-probe.py --copies 1     # ~19.6K ctx
python3 .scratch/longctx-probe.py --copies 8     # ~156K ctx
```

- `--copies` 是可靠旋钮（`--tokens` 的字符估算偏 9 倍，别信）。
- 结果追加写入 `.scratch/longctx-probe.json`。
- **判据只用 `itl_p50_ms`**；`tok_s_true` 会被 prefill 污染，不可跨配置比。
- 注意：冷启动后头一两次请求会掺入 kernel autotune，必须**热态**复测才可比（我踩过这个坑，B 组第一次量到 13.5 tok/s 的假恶化）。

辅助命令（只读安全，不需要停模型）：

```bash
perfcheck ab-baseline      # 空闲窗口微基准存基线
perfcheck alpha --window 60 # 实测验收率 α（投机解码唯一硬指标）
perfcheck theory           # roofline 上界（自动读 reports/perfcheck/gemm-calib.json）
```

---

## 5. 证据链（按发现顺序）

| # | 发现 | 证据位置 |
|---|---|---|
| 1 | opencode 的会话本身约 150K 上下文；线上 15.6 tok/s、113ms/step、α=0.74 | `/metrics` 窗口差分 |
| 2 | **70+ tps 真的存在**：14:19–14:21 有 65–75，16:12–16:13 有 68–78 | `journalctl --user -u vllm-qwen38-fp8 --since 14:11` |
| 3 | 空闲窗口复现 MTP 收益：solo `warm_tok_s` **77.2** / 并发 4 聚合 **281.8**；冷 prefill 38,048 tok/s | `reports/perfcheck/ab-baseline.json`（`probes[0]/[3]/[2]`） |
| 4 | 对照文档里那次 MTP A/B：OFF 50.8 → ON 73.6（+45%），α=0.874 | `docs/perfcheck-verification-framework.md` §4.2 |
| 5 | GPU 健康、非瓶颈；瓶颈是主线程单核 100% | 见第 3 节 |
| 6 | `--attention-backend TRITON_ATTN` **不作用于草稿层**，草稿层自动挑了 FLASHINFER | journal `cuda.py:372` "Using FLASHINFER attention backend out of potential backends" |
| 7 | 由此 vLLM 把 `cudagraph_mode` 从 `FULL_AND_PIECEWISE` 降为 `PIECEWISE` | journal `compilation.py:1390`；`Profiling CUDA graph memory: PIECEWISE=7`（无 FULL） |
| 8 | 但**修它反而更慢** → 假设被推翻（见第 6 节） | `.scratch/longctx-probe.json` |

---

## 6. 做过并已回滚的 A/B（重要，别重走）

**假设**：草稿层走 FlashInfer → CUDA graph 降级 PIECEWISE → 每步 attention 走 eager → 26ms/步。
**做法**：给 `--speculative-config` 加 `"attention_backend":"TRITON_ATTN"`（源码依据：`vllm/config/speculative.py:110` 该字段文档就是"draft model 的 attention backend"；`TritonAttentionBackend._cudagraph_support = ALWAYS`）。

**结果：负收益，已回滚。**

| 配置 | 19.6K ctx ITL | 156K ctx ITL |
|---|---|---|
| 基线（草稿 FLASHINFER + PIECEWISE） | **36.6 ms** | 119.2 ms |
| 草稿 TRITON_ATTN（FULL graph 恢复） | **114.2 ms**（3.1× 恶化） | 138.4 ms |

FULL graph 确实回来了（`PIECEWISE=6, FULL=4`；自动选择日志 0 次、降级警告 0 次），但更慢。**结论：那 26ms/步不是 eager kernel launch 开销，这条路是死的。** 该负结果已写入 `model-deploy/models/qwen38-fp8-prod.yaml` 的注释，防止后人重复。

回滚验证：`git status qwen38-fp8-prod/` 为空（start.sh 与 HEAD 逐字节一致）、`generate-artifacts.py --check` exit 0、运行中进程的 cmdline 回到 `{"method":"mtp","num_speculative_tokens":1}`、标尺复测 ITL **36.6ms = 基线**。

---

## 7. 未解项：那 26ms/步花在哪

**卡点：py-spy 需要 `CAP_SYS_PTRACE`（`/proc/sys/kernel/yama/ptrace_scope = 1`），而本会话的执行环境不把 stdin 交给 `sudo`**（`printf | sudo -S` 和 here-string 都报 `no password was provided`；**从未真正校验过密码，无锁号风险**）。用户提供的 sudo 密码**未写入本文档**，建议轮换。

在你自己有 tty 的终端里跑（一边用 opencode 制造长上下文）：

```bash
ENGINE=$(nvidia-smi --query-compute-apps=pid --format=csv,noheader | head -1)
sudo py-spy record -p $ENGINE -d 20 -f raw -o /tmp/vllm.raw
# 聚合叶函数
sed 's/ [0-9]*$//' /tmp/vllm.raw | awk -F';' '{print $NF}' | sort | uniq -c | sort -rn | head -20
```

已知线索（供对照）：
- 热点在 **engine 主线程**，随上下文 ~0.6ms/1K tokens ≈ 10µs / 16-token block。这个量级像 Python 层 per-block 的簿记（block table / prefix-cache hash 之类），但**没有直接证据，不要当成结论**。注意 A/B 已排除 kernel launch。
- `--async-scheduling` 是另一个未验证变量（当时按用户的 A/B 计划本来要测，后来被更强的线索取代了）。
- `--max-model-len 1048576` 是第三个未验证变量（AGENTS.md 记录的 canonical 是 200K via YaRN）。注意：**ITL 随 ctx 增长而不是随 max_model_len 恒定，所以纯粹的 O(max_len) 解释不成立**，但如果要测，这是单变量、yaml 驱动的干净改动。

### 7.x 与 §7.1「长跑进程 α 崩塌」的区别（别混淆，是两件事）

`docs/perfcheck-verification-framework.md` §7.1 记录了另一个故障模式，而且**是我量过的同一个进程**（pid 743484，14:11 启动）：长跑后 α 崩到 0.0002、decode 10–14 steps/s、重启即痊愈。两者签名不同：

| | §7.1 α 崩塌 | 本文的悬崖 |
|---|---|---|
| α（验收率） | 0.0002（崩） | 0.74–0.97（正常） |
| 触发变量 | 进程运行时长 | 上下文长度 |
| 重启 | 痊愈 | 不适用 |
| 度量 | α / 聚合吞吐 | 每步耗时 ITL |

**证据强度必须分开说，这是本调查唯一没闭合的洞：**

- **19.6K 那个点（36.6ms）在老化进程与回滚重启后的新进程上量到同一个值** → 它不是老化产物，可以采信。
- **156K 那个点（119.2ms）只在老化进程上量过。** B 组新进程的 156K 是 TRITON 草稿配置（138.4ms），**原配置下新进程的 156K 没测过**。
- 跨点可比较的依据：同一进程同一时刻的单调曲线（ctx 是唯一变量，老化是常量），以及同一老化进程在 16:41 用 4 条短上下文请求跑出 26.5ms/步（若老化是主因，它也该慢）。
- 注：§7.1 的 Test B「长上下文无罪」针对的是 **α**，不是每步耗时 —— 两者不矛盾。

补这个洞只需要一条命令（同进程内只变 ctx）：

```bash
cd /home/xuefeiz2/deploy
python3 .scratch/longctx-probe.py --copies 1 && python3 .scratch/longctx-probe.py --copies 8
```

---

## 8. 要速度的话，怎么做

按性价比排序（都有实测支撑）：

1. **压短 agent 的上下文（第一优先，零成本，线性收益）**
   每步开销 ≈ 26ms + 0.6ms/1K ctx。把 session 从 150K 压到 30K，每步从 ~115ms 掉到 ~44ms，吞吐约 **2.6×**。对 opencode / Claude Code 这类长 session，**定期 compact 是收益最大的一招**，比调任何 vLLM 参数都直接。

2. **用并发换吞吐，而不是用长上下文（第二优先）**
   实测（短上下文）：单请求 73.4 tok/s，**4 并发聚合 281.8 tok/s** —— 权重读取被摊薄，聚合几乎线性。而一个 150K 的长会话只有 15 tok/s。**拆成多个短会话并行，比一个长会话快接近一个数量级。** 上限受 `--max-num-seqs 8` 与 KV 容量约束（见第 2 节）。
   （注意 AGENTS.md §3.1 有"agent 并发 ≤2"的历史建议，那是**非 MTP 时代**的记录，与本次 MTP 下的实测不一致，值得复核后再采用。）

3. **MTP 保持开启，别关**：短上下文 +45%（50.8 → 73.6，文档 §4.2；本次独立复现 77.2，同口径 `warm_tok_s`）。只在"全部流量都是 150K 长会话"的极端假设下才需要重测，目前**没有** MTP 在长上下文下有害的证据（长上下文两种情况都被同一个 CPU 瓶颈支配）。

4. **不要动 attention backend**：第 6 节已证伪。

5. **换引擎是待验证选项**：本机已有 SGLang + flashinfer 的 Qwen3.8-27B(-FP8) profile（`sglang-qwen38-prod/`、`sglang-qwen38-fp8-prod/`），但**长上下文没有基线**。如果 py-spy 证实瓶颈在 vLLM 的 Python 侧，SGLang 是合理的对照 —— 但那是要占端口 9070 的完整切换，按 AGENTS.md 测试生命周期走。

6. **别做的**：改 `--max-model-len` / 关 `--async-scheduling` 前先想清楚它们能否影响"随 ctx 线性增长"的那一项；否则只是又一次"FULL graph 回来了但更慢"。

---

## 9. 顺带发现（未修，需决策）

**`verify_routing` 假警报**：`deploy-lib/litellm-register.sh` 的路由验证用 `"hi"` + **`max_tokens: 4`**，且只检查 `choices[0].message.content` 是否非空。本模型是 reasoning 模型，4 个 token 全被 thinking 吃掉 → `content` 恒为空 → 每次部署都报 `Routing test failed — NO_CONTENT`，然后"Routing broken, forcing restart"重启一次 proxy。

- **实测三条真实路径全部正常**：9070 直连 ✓ / 15721 `/v1/messages`（Agent 实际走的 Anthropic 路径）✓ / 15721 `/v1/chat/completions` ✓，均返回 `PONG` 且 `finish_reason=stop`。
- 危害是"狼来了"：这类恒假警报会训练运维忽略它，而 AGENTS.md 记载的 dd8738c 那次事故正是"全绿但路由坏"。修法很小（接受 `reasoning_content`，或把 `max_tokens` 提到能出 content 的量级）。

---

## 10. 本次会话对磁盘的改动

| 路径 | 改动 | 是否保留 |
|---|---|---|
| `model-deploy/models/qwen38-fp8-prod.yaml` | +13 行注释（记录第 6 节的负结果与草稿层 backend 事实） | 保留 |
| `qwen38-fp8-prod/start.sh` | 被重新生成两次，**最终与 HEAD 逐字节一致** | 无残留 |
| `reports/perfcheck/gemm-calib.json` | 标定 160 → **218 TFLOPS bf16** | 保留（更可信，`perfcheck theory` 会用它） |
| `.scratch/longctx-probe.py` `/.json` | 新增，第 4 节的复现标尺 | 保留 |
| `reports/perfcheck/ab-baseline.json` | 被 `ab-baseline` 覆写为本次状态 | 保留 |

CI 必需测试已跑：`cd proxy-switch && python3 -m pytest tests/test_streaming_sse.py -v` → **9 passed, 真实退出码 0**（覆盖 Anthropic/OpenAI 双路流式、tool_use、system 提取、多轮 tool_result）。

---

## 11. Suggested skills

下一个 agent 建议按需调用：

- **`diagnosing-bugs`** —— 继续第 7 节的根因追捕（性能回归诊断循环），首选。
- **`hunt`** —— 若要按"排查/不工作/回归"的流程重走一遍瓶颈定位。
- **`deploy-model`** —— 任何涉及端口 9070 的改动（切模型 / 换 SGLang 对照 / 单变量重启），它会遵守独占与回滚纪律。
- **`check`** —— 提交或推送前的 diff 审查（本次改动含生成物，适合走它的安全门禁）。
- **`write`** —— 若要把第 5/6 节的结论整理进 `docs/perfcheck-verification-framework.md`。

---

## 12. 安全提示

用户在对话中**明文提供了 sudo 密码**（值不在此文档中）。该密码未成功用于任何提权操作，且已留在对话记录里 —— **建议轮换**。本机 `sslVerify=false` 与 WARP 代理相关配置见 AGENTS.md，勿因本次调查改动。
