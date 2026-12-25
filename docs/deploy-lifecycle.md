# Deploy 全生命周期：从开机到 Agent 可用

> 事实源：`model-deploy/models/sglang-coder390-mixed-prod.yaml` + 生成物 `sglang-coder390-mixed-prod/{start.sh,services/*.service}` + `scripts/watchdog.sh` + `deploy-lib/litellm-register.sh` + `common/desired-state.sh`。
> 实测样本：**2026-11-09 12:16:23 开机 → 12:27:18 `fired up`（655 s）**，交叉核对 11-06 / 11-07 / 11-08 四次开机。
> 本文所有秒数均来自 `logs/sglang-coder390-mixed/serve.log` 的时间戳，不是估算值；估算值单独标注「估」。

---

## 0. 三句话结论

1. **602 s 的加载里，236 s（39%）是权重落盘，173 s（29%）是"起来之后才真正可用"的尾巴**（HTTP 服务 95 s + 首请求 JIT/warmup 78 s），其中 ~120 s 是可以靠**内核缓存持久化**吃回来的。
2. **"20 分钟还在 27 GB"不是模型慢，是 watchdog 在 420 s 宽限期到点时把正在加载的模型 stop+start 了**——11-08 那次被砍 4 次，49 分 45 秒才就绪。11-09 这次侥幸没被砍，是因为 `desired-state` 卡在 `stopped`（一个**缺陷**救了另一个缺陷）。
3. **显存从 27 GB 跳到 ~74 GB 是唯一可靠的"进度条"**：那一刻 KV/Mamba 池刚分配完，距离可用还剩 4–5 分钟。

---

## 1. 总框图

### 1.1 控制面（谁拉起谁）

```mermaid
flowchart TD
    A["开机<br/>systemd --user default.target"] --> B1["sglang-coder390-mixed.service<br/>Type=simple / Restart=no"]
    A --> B2["cc-switch-proxy.service<br/>LiteLLM :15721"]
    A --> B3["deploy-watchdog.service<br/>Restart=always / 30s 轮询"]
    A --> B4["agent-e2e-boot.service<br/>oneshot → systemd-run scope"]
    A --> B5["r9-watch.service<br/>等空闲显存 → 跑训练"]
    A --> B6["guardian.service<br/>GPU/RAM 监护"]

    B1 --> C["sglang-coder390-mixed-prod/start.sh"]
    C --> C1["guard_port9070()<br/>9070 互斥门"]
    C1 --> D["sglang serve …<br/>(引擎进程)"]
    D --> E["/v1/models 200<br/>= 端口活了"]

    B3 --> W1["check_backend :9070"]
    B3 --> W2["check_proxy :15721"]
    W1 --> W3{"desired-state?"}
    W3 -->|stopped/offloaded| W4["跳过恢复（只写日志）"]
    W3 -->|running| W5{"uptime < BOOT_GRACE(420s)<br/>且模型单元 active?"}
    W5 -->|是| W6["只等，不动手"]
    W5 -->|否| W7["CLI stop → CLI start<br/>再等 84×5=420s"]

    B4 --> F["agent-e2e-worker.sh<br/>等 9070+15721 ≤600s"]
    F --> G["6 个 agent 并行 180s"]
    G --> H["logs/agent-e2e/latest.json"]

    B5 --> I["占用 3.79 GiB VRAM + CPU/IO<br/>（与权重加载竞争）"]
```

### 1.2 数据面（一次请求怎么走）

```
Agent (claude/opencode/grok/jcode/openclaw/codex)
   │  model = "Qwen3.6-27B-FP8"（固定别名，所有 profile 共用）
   ▼
LiteLLM :15721   ── anthropic/ 前缀直连，不做 OpenAI↔Anthropic 转换
   │  api_base = http://localhost:9070（无 /v1 后缀）
   ▼
SGLang :9070     ── served-model-name 也是 Qwen3.6-27B-FP8
   │  DFlash2 草稿 (8 tokens) + target verify
   ▼
GPU (RTX PRO 6000, sm_120)
```

### 1.3 启动时间轴（11-09 实测，单位秒）

```
12:16:23  boot
   +9s    ├─ 12:16:32 全部 user unit 同时启动（39 个）
  +48s    ├─ 12:17:11 ✗ 被外部 stop（39 s，18.3 s CPU，22.7 MB peak）— 原因未归因
   +5s    ├─ 12:17:16 systemctl start（⚠ 绕过 CLI → 后续 3 个 CLI 步骤全部缺失）
  +54s    ├─ 12:18:10 server_args 解析完成
  +67s    ├─ 12:18:17 Init parallel begin → 0.82 s → 12:18:23
 +120s    ├─ 12:18:23 Load weight begin（avail 90.49 GB）
 +357s    ├─ 12:22:20 Load weight end  236.49 s / 21.84 GB  ← 最大单段
 +379s    ├─ 12:22:42 draft Load begin（22 s 空档：memory baseline / 量化扫描）
 +390s    ├─ 12:22:53 draft end 11.21 s / 2.38 GB
 +392s    ├─ 12:22:54 Mamba cache 16.23 GB
 +393s    ├─ 12:22:55 KV cache 23.38 GB（+draft fp8 3.66 GB）→ **显存 27→74 GB 跳变**
 +436s    ├─ 12:23:37 CUDA graph 捕获完（target 15.69 + draft 25.77）
 +441s    ├─ 12:23:42 max_total_num_tokens=383175, available_gpu_mem=21.22 GB
 +482s    ├─ 12:24:25 Engine startup timings（scheduler_e2e=366.03）
 +522s    ├─ 12:25:05 Uvicorn "Started server process"
 +577s    ├─ 12:26:00 Uvicorn running /v1/models 200  ← 端口可用
 +592s    ├─ 12:26:15 CLI 轮询命中 → 本应 set_desired_state running（这次没走）
 +655s    └─ 12:27:18 "The server is fired up and ready to roll!" ← 引擎自认暖机完成
```

---

## 2. 逐段拆解（谁做、判据、耗时、预算）

| # | 阶段 | 实现位置 | 完成判据 | 11-09 实测 | 现有预算 | 备注 |
|---|---|---|---|---|---|---|
| A | 开机派发 | `~/.config/systemd/user/*.service` | unit `Started` | 9 s | — | 39 个 unit 同秒起，CPU/IO 立刻打满 |
| B | 早停 + 重起 | 未知调用方 | `Stopped` → `Started` | 39 s + 5 s | — | **纯损耗**，11-06/11-07 同样出现 |
| C | 进程初始化 | `start.sh` + `sglang serve` | `server_args=` 行 | 54 s | — | torch/cupy/sglang import 占大头 |
| D | 并行初始化 | SGLang | `Init parallel ends` | 0.82 s | — | 不含多模态 16 线程池 |
| E | **权重加载** | SGLang loader | `Load weight end` | **236.49 s** | — | 21.84 GB ≈ 92 MB/s，磁盘/页缓存受限 |
| F | 加载后处理 | SGLang | `Memory baseline taken` | 22 s | — | 空白期，日志无输出 |
| G | 草稿模型 | DFlash2 loader | `Load weight end` | 11.21 s | — | 2.38 GB |
| H | 内存池 | SGLang | `Memory pool end` | 2 s | — | Mamba 16.23 + KV 23.38 + draft 3.66 |
| I | CUDA graph | SGLang capture | `Capture … end` | 41.46 s | — | bs=[1..8]；prefill graph 已禁 |
| J | Radix/调度器 | SGLang | `scheduler_e2e` | ~43 s | — | `tokenizer_e2e=372.71` |
| K | HTTP 服务起来 | Uvicorn | `/v1/models` 200 | 40 + 55 = 95 s | — | spawn + tokenizer worker |
| L | 首请求 JIT / warmup | SGLang | `fired up` | 78 s | — | FP4 GEMM 内核编译 |
| M | **CLI 就绪门** | `sglang_coder390_mixed::wait_for_ready` | `/v1/models` 200 | 539 s（从 12:17:16） | `READY_TIMEOUT=600` | 余量 61 s |
| N | desired-state 跳变 | `common/desired-state.sh` | 文件写 `running` | **未执行** | — | ⇒ `ctx_sync` 未跑，6 个 agent 窗口没对齐 |
| O | 代理注册 | `deploy-lib/litellm-register.sh` | `verify_routing` OK | **未执行** | 30 s health / 30 s chat | 用了 11-08 的旧配置，恰好别名相同 |
| P | watchdog 巡视 | `scripts/watchdog.sh` | 每 30 s | 持续 | `BOOT_GRACE=420` | 宽限 12:23:23 到期，比端口早 157 s |
| Q | 开机 e2e | `scripts/agent-e2e-worker.sh` | `latest.json` | `Stack ready after 575s` | `READY_TIMEOUT=600` | 余量 25 s；**11-07 / 11-08 两次都在 600 s 处 abort** |

### 2.1 预算 vs 实际的三个「擦边」

| 门 | 预算 | 实测 | 余量 | 后果 |
|---|---|---|---|---|
| CLI `READY_TIMEOUT` | 600 s | 539 s | +61 s | 再慢 61 s 就打印 `TIMEOUT` 并 exit 1，**而模型其实还在正常加载** |
| `BOOT_GRACE` | 420 s（按 uptime） | 端口 584 s 才起 | **−164 s** | 宽限期在加载完成前就结束 → 理论上必被 stop+start |
| `restart_vllm` 等待 | 84×5 = 420 s | 602 s | **−182 s** | 恢复路径必然先判「失败」再砍一次 |
| `agent-e2e READY_TIMEOUT` | 600 s | 575 s（历史 320→330→375→500→575 s） | +25 s | 11-07、11-08 两次**已经**在 600 s 处 abort |

> 三条门都比真实冷启短。它们不是「慢」的问题，是**门比被测量对象短**的问题。

### 2.2 为什么是 27 GB

```
21.84 GB  目标权重
+ 2.38 GB DFlash2 草稿
+ 0.75 GB CUDA graph
+ ~1.5 GB CUDA context / cuBLAS workspace
+ 3.79 GB r9 训练进程
≈ 28–29 GB  ← 用户看到的「27 GB」
```

KV/Mamba 池在 `12:22:54–55` 才分配（≈43 GB），所以：

| 你看到的 | 含义 | 距可用 |
|---|---|---|
| ~27 GB，且 5 分钟不动 | 权重已进卡，**池未分配**，还在 graph/调度器阶段 | 4–6 min |
| 突然跳到 **74–78 GB** | 池刚分配完，graph 捕获中 | 3–5 min |
| `curl :9070/v1/models` 200 | 端口活了 | 0（但首个请求仍可能要 1 min+） |

---

## 3. 病态路径（重点）

### 3.1 主病：宽限期按「开机时钟」算，不按「加载状态」算

`scripts/watchdog.sh::boot_grace_active()` 只看 `/proc/uptime < 420`。420 s 之后即使模型单元还活着、还在流权重，也进入 `restart_vllm`：

```
2026-11-08T18:32:04  boot（journalctl --list-boots 记录）
2026-11-08T18:39:02  Service degradation detected — backend=false, proxy=true, model=sglang_coder390_mixed
2026-11-08T18:39:02  Attempting vLLM restart (model=sglang_coder390_mixed)...
2026-11-08T18:39:03  Desired state set to: running
2026-11-08T18:39:03  Stopping Qwen3.8-27B-Coder390-W4A4-W8A8 (SGLang + DFlash2) ...
2026-11-08T18:39:03    Stopping SGLang (PID 13763) ...
2026-11-08T18:39:09  ... stopped
2026-11-08T18:39:14  Starting ... [2/5] systemd start ✓
```

**算术证明不是巧合**：`18:32:04 + 420 s = 18:39:04`，而 stop 指令落在 `18:39:03` —— 宽限期在**同一秒**到期，load 才走了 `420/602 ≈ 70%`（权重刚开始 Graph 前后）。

结果：11-08 开机共 **5 次 start / 4 次 stop**（18:39:03、18:49:55、19:00:52、19:16:33，间隔 ≈10.9 min = 420 s 等待 + 重启开销），首次 ready 拖到 19:21 之后（≈49 min）。同一个 early-stop 现象在 11-06 12:44:43、11-07 18:48:31、11-09 12:17:11 都出现过。

### 3.2 次病：`desired-state` 卡死 = watchdog 变哑巴

11-09 时间线：

```
12:17:11  外部 stop  ← 某 CLI/service 调了 stop，写入 desired-state=stopped
12:17:16  systemctl start（直接起 unit，**没有走 CLI**）
12:17:23  watchdog: "desired state is 'stopped' — skipping recovery"   ← 一直重复到 12:27
```

后果有三层：

1. **watchdog 整个开机期形同关闭**（本次正因为此没砍模型——纯属侥幸）。
2. **CLI 的三个后置步骤全丢**：`set_desired_state running` →（跳过 `ctx_sync`）、`register_litellm` →（跳过路由校验）。也就是 `docs/agent-context-windows.md` 承诺的「切链路自动对齐 6 个 agent 窗口」在开机路径上从来没生效过。
3. 开机后若真崩一次，watchdog 也**不会**救——直到有人手敲一次 `sglang_coder390_mixed start`。

### 3.3 加重因素

| 因素 | 证据 | 影响 |
|---|---|---|
| r9 训练与加载并发 | `r9-watch.service` 开机即起，占 3.79 GB VRAM + CPU | 权重加载 86 s ↔ 466 s，**5.4× 离散** |
| RAM 30 GiB + swap 已用 8.7 GiB | inductor 24 线程编译池（`MAX_JOBS=1` 管不到） | graph 捕获期易 OOM/换页 |
| 磁盘 96% 满（剩 64 G） | `serve.log` 8.58 GiB 无轮转，≈2 GiB/日 | 写日志与读权重抢同一块 NVMe |
| `log_requests_level: 2` | 单行最长 1.35 MB，p99 9.7 KB | 每请求写盘，放大 I/O 竞争 |
| `camera-panel` 每 5 s 重启 | journal 刷屏 | 噪音，掩盖真实信号 |

### 3.4 e2e 已经连续两天放弃（说明门不是「擦边」而是「已经破了」）

```
11-07 18:46:44  Waiting for backend :9070 + proxy :15721 (up to 600s)...
11-07 18:56:45  FATAL: stack not ready after 600s — aborting e2e sweep   ← 开机 10 min 仍不可用

11-08 18:32:08  Waiting ... (up to 600s)
11-08 18:42:09  FATAL: stack not ready after 600s — aborting e2e sweep   ← 同一时刻模型正被 stop/start

11-09 12:16:33  Waiting ... (up to 600s)
11-09 12:26:15  Stack ready after 575s.                                    ← 本次险过
11-09 12:29:16  FAIL claude (180s) / FAIL dsh (0s) / PASS omp·opencode·grok·jcode (68s)
```

最后一行是关键证据：**端口在 575 s 活了，但 claude 的首请求 180 s 内仍没跑完**（它带完整工具面，prompt 最大，正好撞上 warmup 尾巴）。所以「`/v1/models` 200 = ready」这个判据本身偏早——CLI 在 12:26:15 就报 ready，引擎到 12:27:18 才 `fired up`，差 63 s。

---

## 4. 每段的「解锁条件 → 优化动作 → 收益」

> 读法：**解锁**＝这段现在被什么卡住；解锁之后才有意义做后面的动作。收益按 11-09 实测基线算。

| 段 | 解锁条件 | 优化动作 | 预期收益 | 风险 |
|---|---|---|---|---|
| **B 早停 39 s** | 先找到调用方（需审计） | `SYSTEMD_LOG_LEVEL=debug` 跑一次开机；或给 unit 加 `ExecStopPost` 记录 `$SERVICE_RESULT`/调用 PID | −39 s，且消掉「刚起就被杀」这一类 | 无（只加日志） |
| **C 进程初始化 54 s** | 无需解锁 | 保持现状；若要压，`python -X importtime` 定位后再谈 | 0–20 s（估） | 动 venv 风险高，不建议先动 |
| **E 权重 236 s** | 只读权重盘 | ① 起模型前 `cat 权重/*.safetensors > /dev/null` 预热页缓存（可与 systemd 其它 unit 并行，但不能与加载并行）② 确认 `--model-loader` 走的是顺序读 ③ 长期：把 96% 满的盘腾出空间 | 20–40%（估，依赖页缓存命中） | 预热多占 ~22 GB 页缓存，RAM 30 GiB 时需评估 |
| **F 22 s 空档** | 需 py-spy 采样 | 采样 `Memory baseline taken` 前在干什么；若是量化扫描，尝试改成并行线程 | 0–15 s（估） | 未知代码路径，先测再动 |
| **I graph 41 s + L warmup 78 s** | **确认 Triton/inductor 缓存目录持久化** | 把 `TRITON_CACHE_DIR` / `TORCHINDUCTOR_CACHE_DIR` / `FLASHINFER` 缓存固定到 `~/.cache/**`（不要落在 `/tmp`，重启即清）；验证第二次开机这些段落是否显著缩短 | **最多 −120 s**（若现在每次重启都重编译） | 缓存目录权限/磁盘占用 |
| **J+K 调度器+服务 83 s** | 需 py-spy | 采样 `scheduler_e2e=366` 与 `Uvicorn` 之间；`--tokenizer-worker-num` 已=1，不宜再减 | 待测 | 改引擎参数需走 YAML + 重新生成 |
| **K/L 就绪门语义** | 选一个「权威就绪事件」 | 把 CLI `wait_for_ready` 判据从 `/v1/models 200` 改为「`/v1/models` 200 **且** 首个 chat 完成（或读到 `fired up`）」；同时把 `READY_TIMEOUT` 提到 900 | 消除「报 ready 但首个请求还在编译」的 63 s 认知错位 | 首请求会拉长 start 耗时，需要用户接受 |
| **M/N/O CLI 后置链** | 确保开机也走 CLI | 开机启动改由 `ExecStartPost` 调 `set_desired_state running` + `register_litellm`，或让 watchdog 在「unit active 且后端健康」时补写 state | 恢复 `ctx_sync`（6 个 agent 窗口）+ 路由校验 | 与 3.2 修复同源，一起做 |
| **P watchdog 判据** | — | ① `boot_grace` 改成「uptime < 1800 且任一模型单元 active 且后端未 ready → 只等」② `restart_vllm` 等待 84→180 次（420→900 s）③ `desired-state` 只作为「用户意图」参考：若 unit active/activating，**不**跳过恢复 | 消掉 20 分钟 / 49 分钟这一整类 | 恢复更慢（但正确） |
| **Q e2e 577 s** | 依赖 M 修复 | `READY_TIMEOUT` 600→900，与 CLI 对齐 | 不再 skip | 无 |
| **显存可观测性** | — | `deploy status` 增一列「阶段 + 已耗时 + 预计剩余」，从 serve.log 尾部识别最后一个标记；`--watch` 每 5 s 刷 | 27 GB 平台期有明确读数 | 只读日志，不改链路 |
| **日志治理** | — | `logrotate`（500 MB × 3）+ `log_requests_level: 2 → 1` | 2 GiB/日 → ~200 MB/日；磁盘 96% 缓压 | 排障时请求级日志变少（可临时改回） |
| **r9 训练竞争** | 训练是用户的活 | `r9-watch` 的等待条件从「空闲 VRAM」改为「9070 `/v1/models` 200 且连续 60 s 稳定」再开跑 | 权重加载离散 5.4× → <1.3× | 训练延后几分钟开始 |

---

## 5. 落地方案（按顺序，P0 先做）

### P0 — 止血：让「20 分钟不知道好没好」不再发生

1. **`scripts/watchdog.sh`** ✅ 已落地（2026-12-09）
   - 时间判据从「系统 `uptime < BOOT_GRACE`（旧 420 s 宽限）」改成「**该模型单元进 `active` 距今多久**」（`ActiveEnterTimestampMonotonic`）。开机多久与加载多久无关：§3.1 的 856 s 慢开机被旧宽限在 T+420 s 判死、T+479 s 强行 stop+start，白读 197 s 权重。
   - 新增 `model_unit_loading()`：遍历所有模型单元，取最年轻的一个，与 `MODEL_LOAD_BUDGET=1800` 比较。返回 `0`=还在加载且预算内（只等）/`1`=没有单元活着（该动手）/`2`=活着但超预算（按卡死回收）。`any_model_unit_running` 删除，等待循环 = `budget/5`。
   - `run_watchdog()`：`desired_state` 为 `stopped`/`offloaded` 时跳过恢复（第 411 行），避免用户主动停模型后 watchdog 又把它拉起来（§3.2 的哑巴态）。
   - 回收前 `boot-load-profile.py --record-abort` 把「还在加载但被判超预算」的窗口写成物证（`reports/boot-load/aborts.jsonl`），下次 `--all` 时一眼能区分「真卡死」和「看走眼」。
2. **`sglang-coder390-mixed-prod/sglang_coder390_mixed`**：`READY_TIMEOUT=600 → 900`。
3. **`scripts/agent-e2e-worker.sh`**：`READY_TIMEOUT` 600 → 900。
4. **`model-deploy/models/sglang-coder390-mixed-prod.yaml`**：`startup.timeout_seconds: 600 → 900`，然后 `python3 model-deploy/generate-artifacts.py --check`（必须无漂移；有漂移就先 `generate-artifacts.py` 再 `--check`）。
5. **审计 39 s 早停**：`systemctl --user edit sglang-coder390-mixed` 加
   `ExecStopPost=/bin/sh -c 'echo "stopped-by ppid=$PPID wchan=$(cat /proc/$PPID/comm 2>/dev/null)" >> /tmp/sglang-stop-audit.log'`，跑一轮开机后读该文件。

### P1 — 提速：602 s → 目标 ≤450 s

6. **内核缓存持久化**（最大单项）：确认 `~/.cache/torch`、`~/.cache/triton`、`~/.cache/flashinfer` 存在且被复用；若 `start.sh` 环境里没有任何 `CACHE_DIR`，显式写进 YAML 的 `engine.env`，重新生成。收益：graph 41 s + warmup 78 s 的一部分。
7. **权重预热**：新增开机 unit（`After=sglang-coder390-mixed.service` 之前，`Before=` 反而错）——正确做法是在 `start.sh` 里 `guard_port9070` 之后、`sglang serve` 之前，用 `vmtouch`/`cat` 预读权重目录。注意 RAM 30 GiB，只预读主权重（21.84 GB）即可，别把草稿也读进来。
8. **r9 训练串行化**：`training/src/r9_watch.sh` 的等待条件改成「后端 ready + 60 s 稳定」。

### P2 — 可观测与卫生

9. `deploy status` / `deploy status --watch`：阶段识别（`Load weight begin/end` → `Capture …` → `Uvicorn running` → `fired up`）+ 已耗时 + 预计剩余（基于 11-09 基线比例）。
10. `logrotate` for `logs/sglang-coder390-mixed/serve.log`（500 MB × 3，`copytruncate` 或 `postrotate` 里 `systemctl --user kill -s HUP`——SGLang 不支持 HUP，用 `copytruncate`）。
11. `log_requests_level: 2 → 1`（YAML 改，重新生成）。
12. `camera-panel.service` 刷屏隔离开（`RateLimitIntervalSec`），否则 journal 里真实信号被埋。

### 验收标准

| 指标 | 现状 | 目标 |
|---|---|---|
| 开机 → `/v1/models` 200 | 584 s（一次样本） | ≤450 s |
| 开机 → `fired up` | 655 s | ≤520 s |
| 就绪前被 stop | 4/4 次开机中出现 1 次以上 | **0** |
| 开机后 `desired-state` | `stopped`（错） | `running`，且 `ctx_sync` 有日志 |
| 权重加载离散 | 86 ↔ 466 s | <1.3× |
| `serve.log` 增长 | ~2 GiB/日 | ≤200 MB/日 |

---

## 6. 现场判读手册（3 条命令）

```bash
# 1) 现在到哪一步了（最后一个标记 + 距今多久）
grep -aE "Load weight (begin|end)|Capture .* begin|Uvicorn running|fired up" \
  ~/deploy/logs/sglang-coder390-mixed/serve.log | tail -3

# 2) 显存是「加载中」还是「池已分配」
nvidia-smi --query-gpu=memory.used --format=csv,noheader
#   ~27 GB  → 池未分配，还要 4–6 min
#   ~74 GB  → 池已分配，还要 3–5 min
#   ~78 GB  → 端口应该已经活了

# 3) 真活了没有（唯一硬判据）
curl -sf http://localhost:9070/v1/models | head -c 200 && echo OK
curl -sf -H "Authorization: Bearer sk-litellm-proxy" \
  http://localhost:15721/v1/models >/dev/null && echo PROXY_OK
```

> 不要用 `systemctl --user is-active sglang-coder390-mixed`：`Type=simple` 在 `start.sh` fork 的那一刻就报 `active`，那是「进程在」，不是「模型可用」。

---

## 7. 附录：本次数据来源

```bash
# 200 MB 尾部样本（流式按行过滤，避免整文件 grep 8.5 GiB）
tail -c 200000000 logs/sglang-coder390-mixed/serve.log \
  | grep -aE "Load weight|Capture|Uvicorn|fired up|max_total_num_tokens" > /tmp/serve-tail.log

# 一次开机的完整（去请求体）日志
grep -aE "^\[2026-11-09 12:(1[6-9]|2[0-9])" /tmp/serve-tail.log \
  | grep -avE "GenerateReqInput|sampling_params" > /tmp/boot-20261109.log

# 起停史
journalctl --user -u sglang-coder390-mixed --since "2026-11-06" --no-pager -o short-iso \
  | grep -E "Started|Stopping|Stopped"

# watchdog 决策链
grep -E "Boot grace|degradation|Attempting|skipping recovery" /tmp/deploy-watchdog.log

# e2e 就绪耗时
grep -h "Stack ready after" logs/agent-e2e/boot-*.log
```

**已知盲区**（本文未下结论的部分）：

- 39 s 早停的调用方：journal 里没有 CLI 回显，非 watchdog（watchdog 有日志），需 P0-5 的审计才能归因。
- `scheduler_e2e=366 s` 与 `Uvicorn` 之间的 40 s、`Application startup` 的 55 s：日志无细分标记，需 py-spy 采样。
- 权重加载 86 s（热缓存）vs 466 s（冷）：只有一次「热」样本，不足以量化预热收益，P1-7 落地后需 A/B 验证。
