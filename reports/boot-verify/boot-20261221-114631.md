# 开机验收报告 · 开机于 2026-12-21 11:46:16

> 自动生成（scripts/boot-verify.sh，生成于 2026-12-21 11:48:29）。
> 固定路径 `latest.md`，同一个 URL 每次开机都会更新：
> http://100.64.62.82:8528/view/deploy-reports-boot-verify-latest

## 结论：**FAIL**

| 验收项 | 实测 | 期望 | 判定 |
|---|---|---|---|
| 开机 → 引擎可用（fired up） | 508.0 s | ≤720 s | PASS |
| &nbsp;&nbsp;端口开 → 真正可用 | 11 s | ≤60 s | PASS |
| &nbsp;&nbsp;权重读取 | 440.25 s | ≤240 s | FAIL |
| &nbsp;&nbsp;KV 池分配 | 9.76 s | ≤120 s | PASS |
| 开机后 ctx_sync 有日志 | 是（改了 0
0 条，越界 0
0 条） | 有 | PASS |
| 开机后 desired-state | running | running | PASS |
| 代理配置本次开机重新生成 | 是 | 是 | PASS |
| agent e2e 全量 | all_pass（本次开机产生） | all_pass | PASS |
| 就绪前被 watchdog 回收过 | 0 次 | 0 次 | PASS |
| swap 换入峰值 (si, 3 s 采样) | 38756 页/s | <200 | WARN |

## 证据

### timeline

```
### systemd 单元启动时刻
Mon 2026-12-21 11:46:31 CST | a2a-claude.service
Mon 2026-12-21 11:46:31 CST | a2a-grok.service
Mon 2026-12-21 11:46:31 CST | actions-runner-deploy.service
Mon 2026-12-21 11:46:31 CST | basalt-qwen4-nvfp4.service
Mon 2026-12-21 11:46:31 CST | ccxray.service
Mon 2026-12-21 11:46:31 CST | chezmoi-guard.service
Mon 2026-12-21 11:46:31 CST | deploy-watchdog.service
Mon 2026-12-21 11:46:31 CST | dsh-web.service
Mon 2026-12-21 11:46:31 CST | excalidraw-server.service
Mon 2026-12-21 11:46:31 CST | filter-chain.service
Mon 2026-12-21 11:46:31 CST | gpgpu-lab-game.service
Mon 2026-12-21 11:46:31 CST | guardian.service
Mon 2026-12-21 11:46:31 CST | headroom-proxy.service
Mon 2026-12-21 11:46:31 CST | jcode-serve.service
Mon 2026-12-21 11:46:31 CST | jev-shadow.service
Mon 2026-12-21 11:46:31 CST | magpie-gateway.service
Mon 2026-12-21 11:46:31 CST | md-bridge.service
Mon 2026-12-21 11:46:31 CST | ocr-viewer.service
Mon 2026-12-21 11:46:31 CST | ollama.service
Mon 2026-12-21 11:46:31 CST | openclaw-gateway.service

### 模型 unit 的 journal
2026-12-21T11:46:31+08:00 xuefeiz2-server systemd[2491]: Started basalt-qwen4-nvfp4.service - basalt Qwen4-35B-A3B-NVFP4.

### post-start-link 的日志（开机后置链）
[2026-12-21 11:46:32] profile=basalt-qwen4-nvfp4-prod port=9070 serve_log=/home/xuefeiz2/deploy/logs/basalt-qwen4-nvfp4/serve.log
[2026-12-21 11:47:15] 数据路径就绪（第 2 次探测）
[2026-12-21 11:47:17] 代理已重新注册并通过路由校验（第 1 次）

### watchdog 的异常事件
2026-12-21T11:46:32+08:00 xuefeiz2-server bash[2668]: [2026-12-21T03:46:32Z] Service degradation detected — backend=false, proxy=false, model=basalt_qwen4_nvfp4
2026-12-21T11:46:32+08:00 xuefeiz2-server bash[2668]: [2026-12-21T03:46:32Z] Model unit still loading — waiting instead of restart (basalt-qwen4-nvfp4 0s (budget 1800s))
2026-12-21T11:46:32+08:00 xuefeiz2-server bash[2668]: [2026-12-21T03:46:32Z] Attempting LiteLLM proxy restart...
2026-12-21T11:46:32+08:00 xuefeiz2-server bash[3406]: [generate] ERROR: no backend detected on port 9070
/home/xuefeiz2/deploy/scripts/boot-verify.sh: line 143: local: can only be used in a function
(watchdog 记录了 4 条降级/回收相关事件 —— 加载期它在等，不是故障)

### e2e sweep 日志
[11:46:31] === agent e2e sweep start (stamp 20261221-114631) ===
[11:46:31] Waiting for backend :9070 + proxy :15721 (up to 900s)...
[11:47:16] Stack ready after 5s.
[11:47:16] Serving model root: ?
[11:48:14] PASS  claude (58s)
[11:48:14] PASS  omp (17s)
[11:48:14] PASS  opencode (17s)
[11:48:14] PASS  grok (40s)
[11:48:14] PASS  jcode (2s)
[11:48:14] PASS  dsh (23s)
[11:48:14] Summary written to /home/xuefeiz2/deploy/logs/agent-e2e/latest.json (overall=all_pass)
[11:48:14] === agent e2e sweep done (overall=all_pass) ===
```

### markers

```
### 本次开机的加载阶段（来自 reports/boot-load 的结构化记录）

### post-start-link 的日志（开机后置链）
[2026-12-21 11:46:32] profile=basalt-qwen4-nvfp4-prod port=9070 serve_log=/home/xuefeiz2/deploy/logs/basalt-qwen4-nvfp4/serve.log
[2026-12-21 11:47:15] 数据路径就绪（第 2 次探测）
[2026-12-21 11:47:17] 代理已重新注册并通过路由校验（第 1 次）
```

### ctx-sync

```
== ctx sync 计划 ==
  策略: target = min(262,144, ctx − 输出 − 32,768)，向下对齐 8K
  服务端: 262,144   （来源: 实测 http://127.0.0.1:9070）

    opencode     现在    196,608  目标    196,608  OK       KEEP
    grok         现在    196,608  目标    196,608  OK       KEEP
    jcode        现在    221,184  目标    221,184  OK       KEEP
    openclaw     现在    221,184  目标    221,184  OK       KEEP
    codex        现在          —  目标    196,608  MISSING  SKIP
    claude-code  现在    196,608  目标    196,608  OK       KEEP

  0 条待改。 全部合规 ✓
  （--exact：合规但偏小的窗口也会被抬到策略值）
```

### boot-load

```
(本次开机还没有记录 —— boot-load-profile.py 没跑到？)
```

### system

```
### 内存
               total        used        free      shared  buff/cache   available
Mem:           30948       28136         300        2214        5181        2812
Swap:          16383        4056       12327

### vmstat（si/so 是 swap 换入换出，wa 是 iowait）
 3  6 4134600 440224 189152 5128260 79356    0 366384  3668 100910 307376  4  2 72 21  0  0
 1  0 4000556 425324 192868 5129208 42456    0 222328  3644 79474 147368  4  2 87  7  0  0

### 磁盘
/dev/nvme0n1p4  1.4T  1.3T   65G  96% /

### 代理配置
-rw-rw-r-- 1 xuefeiz2 xuefeiz2 3911 2026-12-21 11:47:16.136510407 +0800 /home/xuefeiz2/deploy/proxy-switch/litellm-proxy-config.yaml

### desired-state
running
```

### e2e 结果

```json
{
  "timestamp": "2026-12-21T03:48:14Z",
  "model": "Qwen3.6-27B-FP8 (root: ?)",
  "overall": "all_pass",
  "all_pass": true,
  "results": {
    "claude": {"status": "PASS", "duration_s": 58},
    "omp": {"status": "PASS", "duration_s": 17},
    "opencode": {"status": "PASS", "duration_s": 17},
    "grok": {"status": "PASS", "duration_s": 40},
    "jcode": {"status": "PASS", "duration_s": 2},
    "dsh": {"status": "PASS", "duration_s": 23}
  },
  "log": "/home/xuefeiz2/deploy/logs/agent-e2e/boot-20261221-114631.log"
}
```

---

复现：`python3 /home/xuefeiz2/deploy/scripts/boot-load-profile.py --all`

## AI 分析（opencode 无头跑的那一遍）

# 结论

这份报告的 FAIL 和它列出的各项数字，先说一个核心事实：**这次开机根本没有产生任何加载测量数据**。报告里的性能数字全部来自 5 天前的一次启动，不是本次的。

## 真问题（按严重度排）

**1. 报告数据是陈的，但没标注** — 验收表里「权重读取 440s」「KV 池 9.76s」「fired up 508s」全部来自 `load-profile.jsonl` 最后一条（2026-12-16 16:20 启动 sglang-qwen4-nvfp4）。本次开机（basalt-qwen4-nvfp4）的记录根本没写进去。boot-verify 取数逻辑是「取 jsonl 里最后一条未 abort 记录」，不做日期过滤，所以陈旧数据被当成本次结果展示。这是最该修的：报告看起来是本次验收，实际是上周的体检。

**2. 加载测量链路对 basalt 整个断了** — 三个独立断点：
- `boot-load-profile.py` 的解析器只认 SGLang 的日志格式（`server_args=`、`Load weight end.`、`fired up and ready to roll`），basalt 引擎的日志格式完全不同（`[server] loading model weights ...`、`[server] weights loaded`），零匹配。我用 `--no-save` 验证过：直接 ValueError 崩掉，连 "no load window found" 都走不到。
- watchdog 的 `record_boot_profile` 每 30s 调它一次，但 `|| true` 把崩溃静默吞掉，`/tmp/deploy-boot-profile.log` 本次开机一个字都没有。watchdog 日志里连一条 profiler 相关记录都没有，说明要么没触发要么崩了没人知道。
- 没有兜底：测量断了，boot-verify 照样出表，只是数字是旧的。

**3. 磁盘 96%（剩 65G）且报告没把它列为验收项** — 这比 swap 严重得多，但表格里根本没有这一项。如果继续涨，模型加载、日志、e2e 都会出问题。建议至少做成 WARN 阈值（比如 >90%）。

**4. 内存长期高压** — used 27.9G/30.9G，available 只剩 ~3G，swap 用 3.8G。这不是本次开机的瞬时噪声（我刚查过，现在还是这个状态），是持续状态。后果：任何新加载（尤其 basalt 35B 要 34G）都会撞内存，进而拖慢权重读取。

## 噪声（不用管）

- **swap 换入峰值 38756 页/s (WARN)** — 这是开机后 ~2 分钟的瞬时值：20+ 个用户服务同时起、模型加载、内存压力叠加导致的正常换页。之后回落，现在系统稳定。作为「开机后瞬时」指标没问题，但如果想有意义，应该看持续均值而不是峰值。
- **watchdog 4 条降级事件** — 加载期 backend 未就绪时的正常等待 + 代理重启，报告自己也解释了，不是故障。
- **`local: can only be used in a function`** — boot-verify.sh 第 143 行在函数外用了 `local`（`log()` 在 106 行就结束了）。纯脚本 bug，不影响判定结果，但应该顺手修，否则那段 watchdog 事件统计的固定文案逻辑永远走不到。
- **ctx_sync 0 条待改 / e2e all_pass / 代理配置已重新生成 / desired-state running** — 都是真的 PASS，没问题。

## 下一步建议

1. **先修测量链路，再谈性能结论**：给 `boot-load-profile.py` 加 basalt 日志格式的解析（或者让 basalt 引擎输出兼容格式），修掉那个 ValueError，把 watchdog 的 `|| true` 改成至少记录一条失败日志。
2. **给 boot-verify 加数据新鲜度门**：取 jsonl 记录时按本次开机时间过滤，没有本次记录就标 NO-DATA，而不是默默用旧数据。否则每次验收都在骗人。
3. **查磁盘**：96% 需要定位大头（`du` 一下 home 和 logs），该清就清，至少留出模型加载的余量。
4. **查内存去向**：30G 内存用掉 28G，看看是哪些服务（basalt 35B 本身就吃很多），考虑是否有可以停的常驻服务。
5. 顺手修 boot-verify.sh 第 143 行的 `local`。

要不要我先从哪一项开始？比如先定位磁盘大头，或者先修 boot-load-profile.py 对 basalt 的兼容。

