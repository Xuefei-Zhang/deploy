# 开机验收报告 · 开机于 2026-12-25 09:45:52

> 自动生成（scripts/boot-verify.sh，生成于 2026-12-25 09:48:06）。
> 固定路径 `latest.md`，同一个 URL 每次开机都会更新：
> http://100.64.62.82:8528/view/deploy-reports-boot-verify-latest

## 结论：**PASS**

| 验收项 | 实测 | 期望 | 判定 |
|---|---|---|---|
| 开机 → 引擎可用（fired up） | 48.0 s | ≤720 s | PASS |
| &nbsp;&nbsp;端口开 → 真正可用 | 44 s | ≤60 s | PASS |
| &nbsp;&nbsp;权重读取 | 38.0 s | ≤240 s | PASS |
| &nbsp;&nbsp;KV 池分配 | — s | ≤120 s | NO-DATA |
| 开机后 ctx_sync 有日志 | 是（改了 0 条，越界 0 条） | 有 | PASS |
| 开机后 desired-state | running | running | PASS |
| 代理配置本次开机重新生成 | 是 | 是 | PASS |
| agent e2e 全量 | all_pass（本次开机产生） | all_pass | PASS |
| 就绪前被 watchdog 回收过 | 0 次 | 0 次 | PASS |
| swap 换入峰值 (si, 3 s 采样) | 2428 页/s | <200 | WARN |

## 证据

### timeline

```
### systemd 单元启动时刻
Fri 2026-12-25 09:46:00 CST | a2a-claude.service
Fri 2026-12-25 09:46:00 CST | a2a-grok.service
Fri 2026-12-25 09:46:00 CST | actions-runner-deploy.service
Fri 2026-12-25 09:46:00 CST | basalt-qwen4-nvfp4.service
Fri 2026-12-25 09:46:00 CST | ccxray.service
Fri 2026-12-25 09:46:00 CST | chezmoi-guard.service
Fri 2026-12-25 09:46:00 CST | dbus.service
Fri 2026-12-25 09:46:00 CST | deploy-watchdog.service
Fri 2026-12-25 09:46:00 CST | dsh-web.service
Fri 2026-12-25 09:46:00 CST | excalidraw-server.service
Fri 2026-12-25 09:46:00 CST | filter-chain.service
Fri 2026-12-25 09:46:00 CST | gpgpu-lab-game.service
Fri 2026-12-25 09:46:00 CST | guardian.service
Fri 2026-12-25 09:46:00 CST | headroom-proxy.service
Fri 2026-12-25 09:46:00 CST | jcode-serve.service
Fri 2026-12-25 09:46:00 CST | jev-shadow.service
Fri 2026-12-25 09:46:00 CST | magpie-gateway.service
Fri 2026-12-25 09:46:00 CST | md-bridge.service
Fri 2026-12-25 09:46:00 CST | ollama.service
Fri 2026-12-25 09:46:00 CST | openclaw-gateway.service

### 模型 unit 的 journal
2026-12-25T09:46:00+08:00 xuefeiz2-server systemd[2486]: Started basalt-qwen4-nvfp4.service - basalt Qwen4-35B-A3B-NVFP4.

### post-start-link 的日志（开机后置链）
[2026-12-25 09:46:01] profile=basalt-qwen4-nvfp4-prod port=9070 serve_log=/home/xuefeiz2/deploy/logs/basalt-qwen4-nvfp4/serve.log
[2026-12-25 09:46:49] 数据路径就绪（第 2 次探测）
[2026-12-25 09:46:51] 代理已重新注册并通过路由校验（第 1 次）

### watchdog 的异常事件
2026-12-25T09:46:01+08:00 xuefeiz2-server bash[2616]: [2026-12-25T01:46:01Z] Service degradation detected — backend=false, proxy=false, model=basalt_qwen4_nvfp4
2026-12-25T09:46:01+08:00 xuefeiz2-server bash[2616]: [2026-12-25T01:46:01Z] Model unit still loading — waiting instead of restart (basalt-qwen4-nvfp4 0s (budget 1800s))
2026-12-25T09:46:01+08:00 xuefeiz2-server bash[2616]: [2026-12-25T01:46:01Z] Attempting LiteLLM proxy restart...
2026-12-25T09:46:01+08:00 xuefeiz2-server bash[3217]: [generate] ERROR: no backend detected on port 9070
(watchdog 记录了 4 条降级/回收相关事件 —— 加载期它在等，不是故障)

### e2e sweep 日志
[09:46:00] === agent e2e sweep start (stamp 20261225-094600) ===
[09:46:00] Waiting for backend :9070 + proxy :15721 (up to 900s)...
[09:46:51] Stack ready after 5s.
[09:46:52] Serving model root: basalt
[09:47:51] PASS  claude (59s)
[09:47:51] PASS  omp (22s)
[09:47:51] PASS  opencode (13s)
[09:47:51] PASS  grok (33s)
[09:47:51] PASS  jcode (1s)
[09:47:51] PASS  dsh (22s)
[09:47:51] Summary written to /home/xuefeiz2/deploy/logs/agent-e2e/latest.json (overall=all_pass)
[09:47:51] === agent e2e sweep done (overall=all_pass) ===
```

### markers

```
### 本次开机的加载阶段（来自 reports/boot-load 的结构化记录）
start       = 2026-12-25 09:46:00
app_up      = 2026-12-25 09:46:04      (端口开)
ready       = 2026-12-25 09:46:48      (引擎真能干活)
end_to_end  = 48.0 s
app_up→ready= 44.0 s
  phase main_weight     elapsed=38.0  t=2026-12-25 09:46:48
  phase mem_pool        elapsed=None  t=2026-12-25 09:46:48
  phase app_up          elapsed=None  t=2026-12-25 09:46:04

### post-start-link 的日志（开机后置链）
[2026-12-25 09:46:01] profile=basalt-qwen4-nvfp4-prod port=9070 serve_log=/home/xuefeiz2/deploy/logs/basalt-qwen4-nvfp4/serve.log
[2026-12-25 09:46:49] 数据路径就绪（第 2 次探测）
[2026-12-25 09:46:51] 代理已重新注册并通过路由校验（第 1 次）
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
{
  "start": "2026-12-25 09:46:00",
  "aborted": false,
  "phases": {
    "main_weight": {
      "elapsed": 38.0,
      "t": "2026-12-25 09:46:48"
    },
    "mem_pool": {
      "t": "2026-12-25 09:46:48"
    },
    "app_up": {
      "t": "2026-12-25 09:46:04"
    }
  },
  "gaps": {
    "start_to_app_up": 4.0,
    "app_up_to_main_weight": 44.0,
    "main_weight_to_mem_pool": 0.0,
    "mem_pool_to_ready": 0.0
  },
  "engine": "basalt",
  "end_to_end_s": 48.0,
  "ready": "2026-12-25 09:46:48",
  "app_up": "2026-12-25 09:46:04",
  "app_up_to_ready_s": 44.0,
  "training_contended": false,
  "profile": "basalt-qwen4-nvfp4-prod"
}
```

### system

```
### 内存
               total        used        free      shared  buff/cache   available
Mem:           30948       27985        1010        2150        4557        2962
Swap:          16383        4067       12316

### vmstat（si/so 是 swap 换入换出，wa 是 iowait）
 3  0 4165312 887432 140092 4561268  132    0 60804 34500 16898 26230  4  1 93  2  0  0
 1  1 4164636 865420 153712 4577680 2520    0 58900  6912 27138 33801  7  3 89  2  0  0

### 磁盘
/dev/nvme0n1p4  1.4T  1.2T   79G  94% /

### 代理配置
-rw-rw-r-- 1 xuefeiz2 xuefeiz2 3911 2026-12-25 09:46:50.744572856 +0800 /home/xuefeiz2/deploy/proxy-switch/litellm-proxy-config.yaml

### desired-state
running
```

### e2e 结果

```json
{
  "timestamp": "2026-12-25T01:47:51Z",
  "model": "Qwen3.6-27B-FP8 (root: basalt)",
  "overall": "all_pass",
  "all_pass": true,
  "results": {
    "claude": {"status": "PASS", "duration_s": 59},
    "omp": {"status": "PASS", "duration_s": 22},
    "opencode": {"status": "PASS", "duration_s": 13},
    "grok": {"status": "PASS", "duration_s": 33},
    "jcode": {"status": "PASS", "duration_s": 1},
    "dsh": {"status": "PASS", "duration_s": 22}
  },
  "log": "/home/xuefeiz2/deploy/logs/agent-e2e/boot-20261225-094600.log"
}
```

---

复现：`python3 /home/xuefeiz2/deploy/scripts/boot-load-profile.py --all`

## AI 分析（opencode 无头跑的那一遍）

du 结果出来了，磁盘这块可以直接给结论：

**磁盘大户排名（1.2T 已用中的主要构成）**

| 目录 | 大小 | 判断 |
|---|---|---|
| `~/models/` | 524G | 最大头。仅 Top15 就 ~436G |
| `~/3rd/` | 247G | 200+ 个 clone 仓库 |
| `~/data/` | 70G | 训练数据 |
| `~/deploy/` | 29G | 偏大，含日志 364M + 各 venv/权重副本 |
| `~/Videos/` 19G、`~/self/` 18G、`~/projects/` 11G | 次要 |

**models/ 里的具体处置建议**（按"最可能可删"排序）：

1. **候选归档/删除（合计可回收 ~130G+）**：
   - `Qwen-Image/` **54G** — 单目录最大，若近期不做图像生成，这是第一刀；
   - `Qwen2.5-14B-Instruct-1M/` 28G、`Qwen3.6-27B-NVFP4/` 21G、`Qwen3.8-27B-NVFP4/` 22G — NVFP4/旧模型属于冻结或备用链路，权重可从 HF 镜像重新拉，本地留副本意义不大；
   - 名字重叠的疑似变体：`MiniMax-H3/` 31G vs `Minimax-h3_Singularity/` 20G、`Muse-Glimmer-1.5-30B-NVFP4/` 17G — 值得逐个确认是否还在用。
2. **别动的**：`Qwen4-35B-A3B-NVFP4/`（44G）和 `jesdga-...-Basalt/`（33G）——当前 9070 服役链路就是 basalt/这两个相关，保留。
3. `~/3rd/` 247G：可以跑一轮"超过 6 个月未访问的仓库归档"筛选，但优先级低于 models/。

**内存/swift 侧的 du 佐证**：`deploy/logs` 只有 364M、codex sessions 304M、basalt cache 3.3M——都清理不了多少。swap 压力的根因确认是**运行态内存欠配**（20+ 常驻单元），不是哪个目录堆积，所以之前建议的 swappiness 调低 + 开机错峰仍然成立。

以上均为只读核查，未动任何文件。要不要我把"可删候选清单"整理成一份带大小的核对表（写入 deploy/reports 之外的新文件），供你逐个确认后再删？

