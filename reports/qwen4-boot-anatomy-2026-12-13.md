# 开机 → 模型可用：本次重启全流程解剖与优化空间

**样本**：2026-12-13 09:07:02 内核启动 → 09:19:41 首个成功请求
**链路**：`sglang-qwen4-nvfp4`（Qwen4-35B-A3B-NVFP4, 43.7 GiB）→ :9070 → LiteLLM :15721
**机器**：Arrow Lake Ultra 9 285K（8 CPU 配额）/ 30 GiB RAM / 16 GiB swap / RTX PRO 6000 97 GiB
**证据源**：`journalctl --user -b`、`logs/sglang-qwen4-nvfp4/serve.log`、`vmstat`、
`reports/boot-load/load-profile.jsonl`

> 本文在 2026-12-13 晚间做过一轮**修正**（§12 列出）：初稿说「160 秒完全无响应」，
> 精确到日志级别之后，准确的说法是「105 秒的服务端停顿」—— 端口开着的头 20 秒
> 其实是可以服务的。修正后的结论更精确，也更有用。

---

## 0. 一句话结论

**开机到可用花了 12 分 32 秒（752 s）。其中真正的故障窗口是 105 秒**——
`Application startup complete` 之后引擎卡在 `freeze_gc` 上，detokenizer 被换出盘上，
心跳超时。而 **4 个 agent 全部在这个窗口里测试失败，没有任何一层报出「服务是坏的」**。

| 口径 | 时刻 | 累计 |
|---|---|---|
| 内核启动 | 09:07:02 | — |
| user unit 全部 active（无序，同一秒） | 09:07:09 | 7 s |
| SGLang 首条日志（start.sh 自身耗时 18 s） | 09:07:25 | 23 s |
| `Load weight begin` | 09:07:35 | 33 s |
| `Load weight end` **346.81 s** | 09:13:22 | 380 s |
| 草稿模型 DFlash2 加载完（9.96 s） | 09:13:48 | 406 s |
| KV cache 分配（108.49 s）+ cuda graph（24.4 s） | 09:13:49 → 09:16:33 | |
| `Engine startup timings` | 09:16:33 | 511 s |
| Uvicorn running | 09:16:39 | 517 s |
| **`Application startup complete`（端口 9070 打开）** | **09:17:01** | **599 s** |
| e2e 判定 "Stack ready after 595s" | 09:17:06 | 604 s |
| **← 105 s 引擎端停顿 →** | 09:17:23 → 09:19:08 | |
| **`The server is fired up and ready to roll!`（真正可用）** | **09:19:08** | **719 s** |
| 首个 agent 请求 `POST /v1/messages` 200 | 09:19:41 | **752 s** |

SGLang 自报：`load_weight=356.77, kv_cache_allocation=108.49, scheduler_e2e=539.36,
cuda_graph={target_verify=18.58, draft_decode=5.85}`

---

## 1. 105 秒的停顿：卡在 `freeze_gc`，detokenizer 被换出

### 逐行时间线（`logs/sglang-qwen4-nvfp4/serve.log`）
```
09:17:01  Application startup complete              ← 端口开了
09:17:04  GET /model_info 200                       ← watchdog 探针
09:17:05  GET /v1/models 200                        ← watchdog
09:17:05  Receive OpenAI: {messages:[... image_url base64 ...]}   ← SGLang 自己的多模态预热请求
09:17:13  Qwen4VLProcessor() was called with `text`  ← 预热请求在重排 token
09:17:21  Prefill batch, #new-token: 92
09:17:23  POST /v1/chat/completions 200 OK          ← 预热请求完成
          ┌──────────── 105 秒，一行日志都没有 ────────────┐
09:19:08  post-warmup freeze_gc failed
09:19:08  The server is fired up and ready to roll!
09:19:39  Health check failed. Server couldn't get a response from detokenizer for last 20 seconds
```

### 物证
```
PID 8030  State: D (disk sleep)   VmRSS 985 MB   VmSwap 390 MB   ← sglang server
PID 14453 State: R (running)       VmRSS 3.2 GB   VmSwap 668 MB   ← sglang scheduler
PID 2628  State: Dsl  folio_wait_bit_commo  python3   (headroom-proxy)
PID 83125 State: Dl   folio_wait_bit_commo  opencode
PID 449   State: D                 jbd2/nvme0n1p4-8
PID 83027 State: Dsl               Xorg
```
`vmstat 1 15`：
```
 r  b   swpd   free   buff  cache   si     so    bi     wa  us sy id
 1  4 7301660 2175168 149040 23130052 2222  17512 164709  78% 18  2  2
 0 13 7301420 2142824 153340 23125972 3372      0   4604  18%  2  3 77
```
- `si`（换入）持续 **1.7k–27k 页/s ≈ 7–107 MB/s**，`so` 周期性尖峰
- `wa` 16–24%，`us+sy` 只有 1–7%，**CPU idle 66–88%** —— 磁盘排队，不是 CPU 不够
- `free` 仅 0.9–1.8 GB，`cache` 19–23 GB，**swap 已用 7.2 GiB**
- GPU `utilization.gpu = 0%`（在等主机侧数据）

### 根因
**30 GiB RAM < 43.7 GiB 模型。**

1. `weight_loader_disable_mmap: False` → safetensors 以 mmap 读入，文件页把页缓存灌满
2. 内存超卖 → 内核把其他进程的匿名内存换出（7 GiB swap out，摊在 30 来个进程身上）
3. `weight_loader_drop_cache_after_load: False` → 加载后页缓存不回收
4. 引擎的 `freeze_gc` + detokenizer worker 的页被换出 → 请求进来要先换回来 → D 态 → 客户端超时

**这是结构性的，不是偶发。** 软件侧只能压短窗口，根治要加内存（≥64 GiB）。

### 关键设计缺陷：就绪判据只测端口
e2e 的判据（`scripts/agent-e2e-worker.sh:67`）：
```bash
backend_ready() { curl -s -m 5 ".../v1/models" | grep -q '"id"'; }
```
**只测 200，不测数据路径。** 09:17:06 那次请求恰好在停顿间隙里 5 秒内返回了，
于是 e2e 判定 ready；之后每个 agent 的真实请求全部挂死：

```
[09:17:06] Stack ready after 595s.
[09:17:06] dsh: exit 127      ← 命令不存在，独立问题
[09:17:07] opencode: exit 1
[09:17:17] grok: exit 1
[09:19:07] jcode: exit 1
```
这正是 `AGENTS.md` 自己写的那条教训：
> *A health check that doesn't test the actual data path is not a health check.*

**更好的判据已经有了**：`The server is fired up and ready to roll!` 打在 `freeze_gc`
**之后**，也就是引擎真正可用的那一刻（09:19:08）。它比"端口开"晚 127 秒，
却比第一个 agent 请求早 33 秒。`docs/deploy-lifecycle.md` 的 K/L 行早就写了
这个改法，只是没落地。

---

## 2. 开机路径绕过了 CLI 后置链：ctx_sync 与代理重注册都没跑

| 项 | 实测 | 期望 |
|---|---|---|
| unit `ExecStartPost` | **不存在**（只有 `ExecStart=start.sh`） | 调 `set_desired_state running` + `register_litellm` |
| `start.sh` 全文 55 行 | 无 `set_desired_state` / 无 `register_litellm` | — |
| `/tmp/ctx-sync-last.log` | **文件不存在** | 有内容（6 个 agent 窗口被 sync） |
| `proxy-switch/litellm-proxy-config.yaml` mtime | **2026-12-12 08:42**（开机前一天） | 本次开机重新生成 |
| watchdog 09:07:09 日志 | `[generate] ERROR: no backend detected on port 9070` | 生成成功 |

Explorer 独立追踪确认：`set_desired_state` 只出现在 CLI wrapper / `deploylib/state.py` /
测试里，**start.sh 和 unit 里都没有**；`ctx_sync` 只有两个入口
（`common/desired-state.sh:27`、`model-deploy/deploy:371`），`default.target` 一个都到不了。

后果：
1. **6 个 agent 的上下文窗口从未被 sync**
2. **代理用的是上一次的配置**。alias 恰好相同所以没炸，但配置里
   `qwen3-embedding-8b → 127.0.0.1:9075`，而 **9075 全程没启动** → 嵌入请求必失败
3. `docs/deploy-lifecycle.md:223` 已给出修法，但那是给 coder390 profile 写的；
   commit `8b58b97` 换开机默认到 qwen4 时没有迁移 → **在新链路上回归了**

---

## 3. 开机默认可观测性是断的（**已于 2026-12-13 修复**）

`boot-load-profile.py` 只在 watchdog 的 abort 分支被调用（`watchdog.sh:265`），
成功启动没有任何记录器 → `load-profile.jsonl` 最后一行停在 2026-12-09。

而且脚本本身有两个 bug：
- **`SERVE_LOG` 写死成 `logs/sglang-coder390-mixed/serve.log`** → 一直在profile 陈年日志
- **`TS_RE` 不认 ` PID12345` 前缀** → 所有带 PID 的行被跳过 → 6 个中间阶段全空
  （`start`/`ready` 来自 uvicorn，没有 PID，所以窗口照样认得出来 —— 更阴险）

修复见 §13。

---

## 4. 权重加载 346.81 s：并发没跑起来

### 磁盘实测（O_DIRECT，绕开页缓存）
| 并发流 | 吞吐 |
|---|---|
| 1 | **145 MB/s** |
| 4 | 228 MB/s |
| 8 | **323 MB/s** |
| **SGLang 实际**（43.7 GiB / 346.81 s） | **≈136 MB/s** |

实际有效吞吐**低于单流水平** → 加载器没把并发用起来。当前参数：
```
startup_weight_load_mode: 'serial'
weight_loader_prefetch_checkpoints: False     ← 下一个 shard 不预取
weight_loader_prefetch_num_threads: 4
```
且 `vmstat` 显示加载期间 **CPU idle 79–88%** → 纯 I/O bound，8 核全闲。

本次每个 shard 单调变慢，正是内存压力在积累的指纹：
```
1/11: 12.09 s/it → 2/11: 16.78 → 3/11: 20.12 → 4/11: 33.20
```
同一台机器历史开机（同一日志文件里）同一模型是 `11/11 [01:53]`、`[01:24]`、`[01:26]`
—— **正常 ~2 分钟，今天 5.5 分钟**。

## 5. KV cache 分配 108.49 s 是第二大块

`--mem-fraction-static 0.85` → KV 池 **1,141,184 token / 21.8 GB bf16**，
分配扫描正好就是 `kv_cache_allocation=108.49`。

## 6. 代理启动三连跳 + 配置生成散在三处

09:07:09 的 journal：
```
Starting cc-switch-proxy.service → Started → Stopping → Stopped → Starting → Started
```
同一秒 watchdog 也在重启它，且 `generate-litellm-config.py` 因后端未起而失败。
配置生成逻辑散在 **`deploy-lib/litellm-register.sh:135` / `scripts/watchdog.sh:304` /
`model-deploy/generate-artifacts.py:282`** 三处。

## 7. e2e 的 READY_TIMEOUT 没落地

`scripts/agent-e2e-worker.sh:34` 仍是 `READY_TIMEOUT="${READY_TIMEOUT:-600}"`，
而 `docs/deploy-lifecycle.md` 的 P0 第 3 条写的是「600 → 900」。

## 8. 日志与磁盘

轮转前：`logs/` 共 **1.8 GB**（coder390-mixed 1.2 G 退役残留 / qwen4 390 M / agent-e2e 166 M），
根分区 **92% 满**（剩 109 G）。`--log-requests-level 2` 会把**整个请求体**写进日志
（实测有一行塞了 57951 token 的完整 agent 会话）。

**已于 2026-12-13 加上用户级 logrotate**（见 §13）。

## 9. 页缓存的真实构成（更正一个误判）

初稿说「19.4 GB 页缓存被大文件占着」，核对 inode 后**这个判断是错的**：
`libtorch_cuda.so` / `libtriton.so` / `libtorch_cpu.so` 在多个 venv 之间是**硬链接**
（同一 inode，nlink=4），`libcublasLt.so` 是指向系统 CUDA 的**软链接**——**没有重复拷贝**。
扫描脚本对同一 inode 做了多次 mincore 才累加出 13.18 GiB，实际唯一只有 **~4.2 GiB**。
剩下 ~15 GB 是海量小文件的长尾（venv 里成百上千个小 .so/.py、node_modules、git objects），
**没有单一的大 hog 可以砍**。

模型文件此刻驻留 **1.44 GiB / 43.66 GiB（3%）** —— 内核已经把模型的页几乎全驱逐了。
所以 `weight_loader_drop_cache_after_load: True` 最多只能还 2 GB，不是初稿说的 20 GB。

## 10. 其他

| 项 | 证据 |
|---|---|
| `After=nvidia-driver.service` | 该 unit **不存在**（只有 `nvidia-persistenced.service`），空依赖 |
| 嵌入 sidecar 开机不启动 | `sglang-coder390-embed.service` 是 `linked` 但不在 `default.target.wants`；且指向**已退役**的 coder390 profile |
| `start.sh:10-11` 两次 python import | `import sglang` + `import torch`，纯 warn-only，占 start.sh 自身 18 s 的大头 |
| watchdog 每 30 s fork 24 个 `systemctl --user show` | 可批成 1 次 |
| **watchdog `MODEL_LOAD_BUDGET=1800`** | 从 unit `ActiveEnterTimestamp` 起算；启动一旦超 1800 s 会**回收一个正在正常加载的模型** → 无限重启循环 |

---

## 11. 建议（按顺序）

### P0 — 止血，不碰模型参数
1. unit 加 `ExecStartPost=` 调 `set_desired_state running` + `register_litellm`
   （`docs/deploy-lifecycle.md:223` 已有现成方案，只需迁到 qwen4 profile）
2. **就绪判据改成「数据路径」**：端口 200 **且** 首个 chat 返回「身份 + 出词」
   （按 `AGENTS.md` 的两层判据）；或直接读日志里的 `fired up` 标记
3. `agent-e2e-worker.sh` READY_TIMEOUT 600 → 900，与 CLI 对齐
4. 嵌入 sidecar：要么开机启（并把 unit 指到 qwen4 profile），要么文档化为「重启后需手动起」

### P1 — 提速，需 A/B
5. 权重并发：`weight_loader_prefetch_num_threads` 4→8~16、`prefetch_checkpoints: True`
6. `mem-fraction-static` / KV dtype A/B，砍 108 s 那一段
7. 磁盘 92% → <80%（删冻结区旧 venv 的构建缓存、退役 profile 的 683 MB 残留日志）
8. watchdog：24 次 `systemctl show` 批成 1 次、`CHECK_INTERVAL` 30→10、
   预算 1800→2400，并加「端口已开就不回收」保护

### P2 — 卫生
9. `After=nvidia-driver.service` → 改成真实存在的 unit 或删掉
10. 删掉 `start.sh:10-11` 的两次 import 自检
11. 页缓存预热（doc 的 P1-7）—— **与 P0-1 的内存问题直接冲突**，必须先解决内存

### 唯一能根治 P0-1 的办法
**把 RAM 从 30 GiB 加到 64 GiB。** 软件侧能把窗口从 105 s 压短，压不掉。

---

## 12. §0/§1 的修正记录（2026-12-13 晚）

初稿说「09:17:03–09:19:41 共 160 秒完全无响应」。逐行读日志后发现不准确：

- 09:17:04–09:17:23 服务**确实在正常应答**（watchdog 的探针、预热请求都拿到了 200）
- 真正的停顿是 **09:17:23 → 09:19:08 = 105 秒**，日志里在这一段**一行输出都没有**
- 停顿的机制在日志里写得很清楚：`post-warmup freeze_gc failed` +
  `Health check failed. Server couldn't get a response from detokenizer for last 20 seconds`

结论方向不变（服务在"就绪"后确实不可用、4 个 agent 全挂、无告警），
但**"完全无响应"过头了**——准确说法是"端口开着的头 20 秒能服务，
随后引擎端冻结 105 秒"。这个区别很重要：它把问题从"端口没开"挪到了
"引擎冻结"，修法也从"等更久"变成"读 `fired up` 标记 + 治内存"。

---

## 13. 2026-12-13 已落地的观测项（零风险、不停机）

### 13.1 `boot-load-profile.py` 修好 + 开机自动记录

| 改动 | 文件 | 说明 |
|---|---|---|
| `TS_RE` 容忍 ` PIDnnnnn` | `scripts/boot-load-profile.py` | 修「6 个中间阶段全空」 |
| `SERVE_LOG` 改成 profile 感知 | 同上 + `deploylib/models.py:serve_log_path()` | 单一事实源，不再写死 coder390 |
| 新增 `app_up` 阶段 | 同上 | 端口开 ≠ 可用，**app_up → ready = 127 s** |
| 新增 `engine_timings` 解析 | 同上 | SGLang 自报 `load_weight / kv_cache_allocation / scheduler_e2e / cuda_graph` |
| `--profile` / `--log` / `--quiet` | 同上 | quiet 走快速路径（tail 日志而非重扫 400 MB） |
| watchdog 每次巡检自动记录 | `scripts/watchdog.sh:record_boot_profile()` | 幂等：无新窗口就静默退出 |

效果（今天这次开机被补录进来）：
```
2026-12-13 09:07:27   701.0 s   -119.0 s    no  19.7 GB
```
其中 `app_up_to_ready_s = 127.0` —— 105 秒的引擎冻结从「只有日志里有」
变成了「历史表里有一列」。

### 13.2 `deploy status` 显示加载阶段

一次冷启动 10–12 分钟，原来这段时间**什么都看不到**。现在：

```bash
$ deploy status --profile sglang-qwen4-nvfp4-prod
  [+] sglang-qwen4-nvfp4-prod  running (PID 8030)  sglang  :9070  sd=active
     ⏳ 权重读取  已 13s  预计剩余 6m44s  （本轮已 13s）
```

`deploy status --watch` 每 5 秒刷新。ETA 用历史各段耗时的中位数
（`reports/boot-load/load-profile.jsonl`）推算。
新增模块 `deploylib/bootphase.py`，只读，不碰模型。

### 13.3 用户级 logrotate

`logrotate-deploy.conf` + `deploy-logrotate.timer`（每天 03:17，用户级，无需 root）。
`copytruncate` 语义对 `O_APPEND` 打开的 serve.log 是安全的，实测轮转后
backend 仍 1 ms 应答、proxy 13 ms。

**实测回收：logs/ 1.8 GB → 1.1 GB。**

### 13.4 测试

`tests/test_boot_load_profile.py`（19）+ `tests/test_boot_phase.py`（17），
全量 **585 passed / 1 skipped**，`generate-artifacts.py --check` 无漂移。

---

## 15. P0 修复已落地（2026-12-13 晚，待重启验证）

### 15.1 开机后置链（`scripts/post-start-link.sh` + `systemd/deploy-post-start.service`）

```
开机 → 模型加载 → 等引擎「真能干活」
     → set_desired_state running   → ctx_sync（6 个 agent 窗口对齐）
     → register_litellm            → 用当前后端重新生成代理配置 + 端到端验证路由
```

**刻意不用模型 unit 的 `ExecStartPost`**：`ExecStartPost` 要等 10–12 分钟，
unit 会一直停在 `activating (start-post)`，那个状态下
`ActiveEnterTimestampMonotonic` 还是 0 —— 而 watchdog 的 `model_unit_loading()`
恰好有一句 `[[ "$enter_us" -gt 0 ]] || continue`，于是它会跳过这个单元、
判定「没有模型在加载」→ **把正在正常加载的模型重启掉**。独立 unit 不碰模型
unit 的生命周期，零这种风险。

**就绪判据**用两层：`The server is fired up and ready to roll!`（引擎自己宣告，
打在 freeze_gc 之后）+ 真的发一个 chat 请求确认「出词」。
> 对**裸后端**来说身份层是空的 —— SGLang 会原样回显请求里的 model 名
> （请求 `No-Such-Model` 它就回 `No-Such-Model`）。身份层在**代理层**才有意义。

### 15.2 e2e 就绪判据改成数据路径

`scripts/agent-e2e-worker.sh` 的 `backend_ready` / `proxy_ready` 从
「curl /v1/models 看有没有 `"id"`」改成「真发一个 chat，按「身份 + 出词」判定」
（复用 `deploy-lib/verify_routing_check.py`）。`READY_TIMEOUT` 600 → **900**
（11-07 / 11-08 两次都在 600 s 处 abort 过）。

### 15.3 ctx_sync 一上来就抓到一个真实故障

手动跑一次后置链，`/tmp/ctx-sync-last.log` 立刻显示：

```
grok   现在 500,000 → 目标 196,608   OVER  CLAMP
```

**grok 的上下文窗口是 500,000，而服务端上限只有 262,144。**
发大请求必 400 —— 开机路径一直把这个漏着，因为开机从来不跑 ctx_sync。
已钳到 196,608（与另外 5 个 agent 一致）。

（另：`codex` 显示 MISSING/SKIP —— 没有找到它的配置文件。这是另一个洞，
不在本次范围内。）

### 15.4 磁盘

| 项 | 清理前 | 清理后 |
|---|---|---|
| 根分区剩余 | 110 G（92%） | **139 G（90%）** |
| `~/.cache/uv` | 35 G | 0 |
| `~/.cache/bazel` | 8.5 G | 0（部分 root 属主文件需 sudo） |
| `~/.npm` | 6.6 G | 0 |
| `~/.cache/pip` | 3.2 G | 16 M |
| `logs/` | 1.8 G | 354 M |

**保留**（当前链路的热缓存，直接决定开机速度）：
`~/.cache/sglang` 769 M、`~/.cache/flashinfer` 89 M、`~/.cache/torch`。
**未动**（仍是可用链路的编译缓存）：`~/.cache/vllm` 6.3 G（4 个月没用，切到
vllm profile 时会慢一次）。

---

## 16. 开机自动验收（`scripts/boot-verify.sh` + `systemd/deploy-boot-verify.service`）

### 16.1 它解决什么

重启之后"这次开机正不正常"以前只有两种查法，都不好：
- 人坐在机器前手动进 opencode 去翻 journal —— 要人在场，而且要人自己知道该翻哪些 unit
- 等 agent-e2e-worker 跑完只看一行 `all_pass` —— 过了不知道为什么这么快就过，挂了也不知道挂在哪

现在开机后自动产出一份**带判定的报告**，推到 md-bridge，固定 URL：

```
http://100.64.62.82:8528/view/deploy-reports-boot-verify-latest
```

（固定路径 = 固定 URL，可以直接收藏；每次开机覆盖更新，另存一份带时间戳的归档。）

### 16.2 它怎么"触发 opencode 去分析"

opencode 支持无头单次运行：`opencode run --format json --auto -m local/Qwen3.6-27B-FP8 "<prompt>"`

流程：
```
采集证据 → 判定 → 写报告 → 推 md-bridge
           ↓
     等 5 分钟（让刚启动完的内存压力回落 —— 这台机器只有 30 GiB RAM）
           ↓
     opencode 无头跑一遍读报告写分析 → 追加进报告 → 再推一次
```

延迟是刻意的：不等的话，opencode 会和刚起来的模型抢那点内存，
反而把"启动后最脆弱的那段时间"搞得更糟。

另外你也可以在**手机上**用 Telegram 指挥 opencode
（`opencode-telegram.service` 开机自启），不用人在机器前。

### 16.3 报告长什么样

```
## 结论：**FAIL**

| 验收项 | 实测 | 期望 | 判定 |
|---|---|---|---|
| 开机 → 引擎可用（fired up） | 701.0 s | ≤720 s | PASS |
| 端口开 → 真正可用 | 127 s | ≤60 s | FAIL |
| 权重读取 | 346.81 s | ≤240 s | FAIL |
| KV 池分配 | 108.49 s | ≤120 s | PASS |
| 开机后 ctx_sync 有日志 | 是（改了 1 条，越界 1 条） | 有 | PASS |
| 开机后 desired-state | running | running | PASS |
| 代理配置本次开机重新生成 | 是 | 是 | PASS |
| agent e2e 全量 | all_pass（本次开机产生） | all_pass | PASS |
| 就绪前被 watchdog 回收过 | 0 次 | 0 次 | PASS |
| swap 换入峰值 (si, 3 s 采样) | 0 页/s | <200 | PASS |
```

后面跟着完整证据：unit 启动时刻、post-start-link 日志、watchdog 事件、
e2e 原始结果、内存/磁盘状态。

---

## 17. e2e 脚手架本身是坏的（2026-12-13 修正）

**初稿说"4 个 agent 全部因为 freeze 窗口失败"是错的。** 逐个查日志后发现
四个失败有四个不同的原因，而且**只有一个**跟模型有关：

| agent | 初稿归因 | 真实原因 |
|---|---|---|
| claude | freeze 窗口 | ✅ 其实**通过了**（日志里有 E2E_OK） |
| omp | freeze 窗口 | ✅ 其实**通过了** |
| opencode | freeze 窗口 | ❌ `Unrecognized flag: --pure` —— 这个 opencode 版本没这个 flag，**秒退** |
| grok | freeze 窗口 | ❌ `Not signed in` —— 默认走 magpie 网关（:3425），那网关**没有开机服务** |
| dsh | freeze 窗口 | ❌ `timeout 180 DEEPSEEK_API_KEY=... cmd` —— `timeout` 把 `VAR=val` 当成了命令名 |
| jcode | freeze 窗口 | ✅ **只有这个是真失败**（provider-doctor 的 chat completion 超时） |

这正是 AGENTS.md 那条教训的翻版：**健康检查只看表面**。一个坏掉的测试脚手架
报出来的"失败"，和真的失败长得一模一样。

修复后实跑完整 sweep：**6/6 全 PASS**（含 jcode 的 12 项 checkpoint 全绿、
`Verdict: READY`），且 jcode 7 秒过 —— 证明它上次确实是被冻结窗口拖死的。

### 修复清单
| 位置 | 问题 | 修法 |
|---|---|---|
| `agent-e2e-worker.sh` | `opencode run --pure` | 去掉 `--pure`，加 `--auto`（无头没人点"允许"） |
| `agent-e2e-worker.sh` | grok 走已死的 magpie 网关 | 加 `~/.grok/config.toml` 的 `[model.local]` → LiteLLM 代理；e2e 用 `-m local` |
| `agent-e2e-worker.sh` | `timeout VAR=val cmd` | 改成 `timeout N env VAR=val cmd` |
| `agent-e2e-worker.sh` | 就绪只看端口 | 改成真发 chat 判「出词」（见 §15.2） |

> grok 的 magpie 网关（:3425）**在日常使用里也是坏的** —— 它没有开机服务，
> grok 开机后默认模型直接退回 xAI 登录。这不是 e2e 的问题，是那台机器自己的问题，
> 本次没动（magpie 是用户自己的工具，可能需要交互式登录）。

---

## 18. 验收脚本被它自己的 AI 抓出 5 个测量缺陷

第一版 boot-verify.sh 跑完后，我让它无头跑一遍做分析 —— **它抓出了我自己脚本的
5 个真缺陷**，最要命的一个是**假阳性**：

```
| agent e2e 全量 | all_pass | PASS |     ← 假阳性
```

它读的是 `logs/agent-e2e/latest.json` 里的 overall，**没校验新鲜度**。
而那个 all_pass 是上一轮（模型还热着、栈早就绪）跑出来的，日志里写着
`Stack ready after 0s`。**一次根本没经历冷启动的运行，会报出"开机 e2e 通过"。**

一个会误报绿的验收链路，比它漏掉的问题更危险。

| # | 缺陷 | 修法 |
|---|---|---|
| 1 | **e2e 结论不校验新鲜度 → 假阳性** | 结果文件的 mtime 必须 ≥ 开机时刻（`BOOT_EPOCH`），否则判 FAIL 并标注"陈旧" |
| 2 | markers 段 grep serve.log 正文 | serve.log 是滚动历史，里面混着 agent 工具调用引用的旧文本（实测会 grep 到几百 KB 前的 "fired up"）。改从 `load-profile.jsonl` 的结构化记录取 |
| 3 | watchdog 段固定文案误导 | 明明打印了十几条 degradation，后面还写"以上为空 = 没干预过" → 改成按实际条数说话 |
| 4 | 证据段混入历史记录 | `tail -3` 会把旧记录塞进证据段（判定却只取最后一条，证据与判定不一致）→ 只取本次开机的那条 |
| 5 | 报告标题用生成时刻 | 改成开机时刻（生成时刻比开机晚十几分钟，会让人误判） |

另外还修了 AI 分析本身的问题：默认输出格式带 ANSI 控制码和整个工具调用流水
（改用 `--format json` 只取最后一条 text 事件），以及**递归套娃**
（报告里含上一轮 AI 分析 → AI 读到自己的输出 → 1524 行套娃；
改成报告先写干净版、AI 读干净版、分析再事后追加）。

---

## 14. 现场判读（3 条命令）

```bash
# 后端是否真能服务（不是端口开，是有词）
curl -s --max-time 60 http://127.0.0.1:9070/v1/models | head -c 200

# 是否在 swap 抖动
vmstat 1 3 | awk 'NR>2 && $7>500 {print "SWAP THRASH si="$7" wa="$16}'

# 加载到哪一段了
deploy status --profile sglang-qwen4-nvfp4-prod

# 各段耗时史
python3 scripts/boot-load-profile.py --all
```
