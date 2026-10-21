# AGENTS.md — Deploy Project Instructions

> **Generated**: 2026-07-15
>
> This file is the single source of truth for how to work with the `deploy/` project. It covers project structure, development workflow, test lifecycle, and critical constraints.

---

## Project Overview

This is a **local LLM inference infrastructure** project on a single machine:

- **Machine**: Ubuntu 24.04 | Arrow Lake Ultra 9 285K | NVIDIA Blackwell RTX PRO 6000 (sm_120, CUDA 13.2)
- **Models**: Qwen3.6-27B-FP8 (vLLM), Qwopus3.6-27B-v2-FP8 (vLLM), Qwen3.8-27B / -FP8 (vLLM + SGLang), Qwen3.6-35B-A3B-GGUF (llama.cpp), Qwen3.6-27B-NVFP4 (vLLM)
- **All traffic on 127.0.0.1** — zero external network
  - _Exception (2026-09-22): loop shadow triage (`scripts/triage_judgments.py`) may call `api.typesafe.ai` — the loop's only external call. Key at `~/.config/deploy/typesafe.key` (600, never commit); no key = silent no-op._

### Claude Code → Model Path

```
Claude Code → cc-switch-proxy (15721) → vLLM (9070) → GPU
```

---

## Directory Structure

```
deploy/
├── model-deploy/            # Unified deployment CLI (start/stop/status/list) + TUI
│   ├── models/*.yaml       #   ← single source of truth for all deployment artifacts
│   ├── config.yaml          #   (TUI/deploy registry — hand-maintained, NOT generated;
│   │                        #    gated by tests/test_config_registry.py)
│   └── generate-artifacts.py  # YAML → start.sh/service/e2e/proxy profile
├── proxy-switch/            # Health check framework + LiteLLM proxy
├── vllm-prod/               # vLLM + Qwen3.6-27B-FP8 (primary Claude Code model)
├── qwopus-prod/             # vLLM + Qwopus3.6-27B-v2-FP8 (Opus-clone variant)
├── qwen38-prod/             # vLLM + Qwen3.8-27B (BF16, multimodal)
├── qwen38-fp8-prod/         # vLLM + Qwen3.8-27B-FP8 (multimodal)
├── sglang-qwen38-prod/      # SGLang + Qwen3.8-27B (hybrid GDN)
├── sglang-qwen38-fp8-prod/  # SGLang + Qwen3.8-27B-FP8 (hybrid GDN)
├── qwen35b-prod/            # llama.cpp + Qwen3.6-35B-A3B-GGUF
├── qwen35-9b-prod/          # llama.cpp + Qwen3.5-9B-GGUF
├── qwen25-14b-1m-prod/      # llama.cpp + Qwen2.5-14B-1M
├── nvfp4-prod/              # vLLM + Qwen3.6-27B-NVFP4 (FROZEN — see below)
├── vllm-next/               # Next-gen vLLM experiment (FROZEN)
├── vllm-nightly/            # VLLM nightly build testing (FROZEN)
├── vllm-grafana/            # Prometheus + Grafana monitoring
├── a2a/                   # A2A (agent-to-agent) workers: grok:41241, claude:41242 (systemd user services)
├── e2e_streaming/           # E2E streaming test package (python -m e2e_streaming)
├── scripts/                 # Loop harness, watchdog, test-model, agent e2e
├── common/                  # Shared utilities (port9070-guard.sh, desired-state.sh)
├── deploy-lib/              # litellm-register.sh (shared by all model CLIs)
├── llmorchestration/        # LLM orchestration tools
└── docs/                    # Project documentation (+ docs/archive/)
```

> 模型参数（vllm/sglang/llama args、端口、systemd 单元名、CLI 名）的单一事实源是
> `model-deploy/models/*.yaml`。所有生成物（start.sh、service、e2e 配置、proxy profile、
> config.yaml）由 `generate-artifacts.py` 产出；`generate-artifacts.py --check` 是 CI 漂移门禁。

---

## CLI Commands (Symlinked in ~/.local/bin/)

| Command | Model | Engine | Port |
|---------|-------|--------|------|
| `vllm_fp8` | Qwen3.6-27B-FP8 | vLLM 0.21.0 | 9070 |
| `qwopus` | Qwopus3.6-27B-v2-FP8 | vLLM 0.21.0 | 9070 |
| `qwen38` | Qwen3.8-27B (BF16) | vLLM 0.21.0 | 9070 |
| `qwen38_fp8` | Qwen3.8-27B-FP8 | vLLM 0.21.0 | 9070 |
| `sglang_qwen38` | Qwen3.8-27B | SGLang | 9070 |
| `sglang_qwen38_fp8` | Qwen3.8-27B-FP8 | SGLang | 9070 |
| `qwen35b` | Qwen3.6-35B-A3B-GGUF | llama.cpp | 9070 |
| `qwen35-9b` | Qwen3.5-9B-GGUF | llama.cpp | 9070 |
| `qwen25-14b-1m` | Qwen2.5-14B-1M | llama.cpp | 9070 |
| `nvfp4` | Qwen3.6-27B-NVFP4 | vLLM (frozen) | 9070 |
| `qwen3_embed` | Qwen3-Embedding-8B（RAG sidecar） | SGLang | **9075** |
| `deploy` | 任意 profile | 统一 CLI (start/stop/status/list) | — |
| `deploy-tui` | 任意 profile | curses TUI | — |

所有模型 CLI 均支持 `start | stop | status | restart`（`report` / `full-report` / `cleanup` 仅 vllm 系有）。

### Core Operations

```bash
# Start/stop/status
vllm_fp8 start          # Start vLLM + proxy + watchdog + metrics scraper
vllm_fp8 status         # Process, GPU stats, KV cache, proxy health
vllm_fp8 stop           # Stop all components

# Switching models (port 9070 is exclusive)
vllm_fp8 stop && qwopus start   # Switch to Qwopus
qwopus stop && vllm_fp8 start   # Switch back

# Metrics & reporting
vllm_fp8 report         # Today's token/cost/throughput summary
vllm_fp8 full-report    # 7-day HTML report
vllm_fp8 cleanup        # Delete old logs (>30d) and traces (>90d)

# Performance verification (perfcheck, read-only; docs/perfcheck-verification-framework.md)
perfcheck segments      # 断点分段: queue/prefill/decode 逐段速度+效率 (+--via-proxy/--sweep/--csv)
perfcheck spec          # 投机解码经济学: 净收益=f(验收率α, 草稿步δ, N) + 谁需下载模型
perfcheck methods       # 加速手段目录: 零下载(mtp/ngram_gpu/suffix) vs 需下载(dflash/eagle3)
perfcheck alpha --window 60  # 实测验收率 α（投机解码唯一硬指标；Δdraft=0 即未开启）
perfcheck report        # 全层报告 → reports/perfcheck/<ts>.md
perfcheck ab-baseline / ab-compare   # A/B 基线与裁决（改动前后各跑一次）

# 标准测试档位（V0；`deploy test` 是它的简单入口，见下方说明）
perfcheck env           # 环境指纹 + REFUSE-TO-MEASURE 门（exit 3 = 环境脏，拒绝出数）
perfcheck suite quick   # quick 档：2K solo/4并发 + 170K 长上下文 + 正确性（~10 min）
perfcheck suite full    # full 档：全矩阵 + 并发扫描 + 过 15721 的 agent 路径（1-2 h）
perfcheck suite sweep   # sweep 档：换配置扫描（默认只出计划；--yes 才重启 9070）
perfcheck baseline --promote v0   # 把最近一次运行提升为不可变基线
perfcheck baseline --list / perfcheck compare   # 基线列表 / 与基线对比裁决

# Unified CLI
deploy list                         # List all profiles
deploy start --profile vllm-prod    # Start by profile
deploy stop                         # Stop all services
deploy status
deploy test quick                   # 标准性能+正确性档位（= perfcheck suite quick）
deploy test full                    # 全矩阵
deploy test sweep                   # 换配置扫描（默认只出计划）

# 上下文窗口核对：事实源 = 引擎的 max_model_len（能力）+ profile YAML 的
#   context_length / agent_ctx_cap（意图与策略）。agent 侧配置必须与它对上。
#   OVER = window+输出 > 服务端 ⇒ 请求会被后端 400（会话断），exit 1
#   THIN = 余量 <5%；UNDER = 窗口不到可用预算一半（1M 上线但 agent 还停在 200K）
#   拿不到服务端事实 ⇒ exit 2，不下结论
deploy ctx check                    # 人读表格；--json 给 CI；--from-profile 离线核对某条链路
deploy ctx sync                     # 把越界的窗口改回来（默认只出计划，--yes 才写）
                                    #   target = min(cap, ctx − 输出 − 32K)，向下对齐 8K
                                    #   cap = profile 的 agent_ctx_cap（缺省 256K）
deploy ctx plan                     # 离线矩阵：切到任意链路时 agent 窗口会变成多少
                                    #   （--probe 标记正在跑的那条；不用启模型）
```

**切换链路会自动改 agent 配置**（2026-10-21 起）：每个 CLI wrapper 在
`wait_for_ready` 之后调 `set_desired_state running`，`common/desired-state.sh` 在
这个跳变上跑 `ctx_sync --auto --yes` —— 6 个 agent（opencode / grok / jcode /
openclaw / codex / claude-code）的窗口跟着当前链路走，不需要人记得敲命令。
`CI=true` 或 `DEPLOY_CTX_SYNC=0` 时跳过；失败不阻断启动，日志在
`/tmp/ctx-sync-last.log`。细节见 `docs/agent-context-windows.md`。

---

## 标准测试档位（V0）— `deploy test quick|full|sweep`

**先看这一条：性能数字只在环境干净时产出。**

```bash
deploy test quick     # ~10 min，任何改动提交前必跑
deploy test full      # 1-2 h，里程碑 / 夜间
```

退出码：**0 = PASS**（环境干净且全部通过）/ **3 = REFUSED**（环境脏，拒绝出速度数字；正确性格照跑）/ **1 = FAIL**（硬失败、答错、不出数据）。

| 规则 | 说明 |
|---|---|
| 两个口径必须同时给 | `per_req_tok_s`（体感）与 `aggregate_tok_s`（容量），只给一个视为无效报告（ADR-0003） |
| 环境脏就拒不出数 | GPU 上有外来 compute app / 活跃 swap I/O / 可用内存 <2GiB / 引擎未预热 → 硬阻断（ADR-0002） |
| 正确性格不被环境阻断 | "接口不出数据 / 挂起"本身就是故障，邻居在不在都要抓 |
| 基线带身份且不可变 | 指纹不一致判 `STALE-BASELINE`，不是 NEUTRAL；重启事件进同一记录流（ADR-0004） |
| 无数据不许判"通过" | 两侧都没有出过数的格 → `NO-DATA`（**不是 NEUTRAL** —— 后者在 `perfcheck compare` 里等于 exit 0）；REFUSED 的记录不得提升为基线，`--force` 也不行 |
| 记录位置 | `reports/bench/runs.jsonl`（只追加）+ `runs/<id>.json` + `baselines/<name>.json` |
| A 档 fixture | `tests/fixtures/bench/ctx170k.txt`，**167 694 token 已用真 tokenizer 校验**，冻结不可手改 |

**硬门**：单请求 180 s 无数据 = 硬失败；累计 2 次硬失败中止整轮；热态 TTFT p50 >60 s 判 SLOW-TTFT（冷 prefill 不计，170K 冷前缀实测 97–138 s 属正常）。

设计依据见 `docs/adr/0002`–`0004`；`deploy test` 的详细入口仍是 `perfcheck suite`。

---

## Test Lifecycle — CRITICAL

**This section defines the mandatory test flow for any operation involving model deployment or port 9070. Deviating from this flow risks leaving the system in an undefined state.**

### Phase 1: Pre-Test Check & Backup

Before running ANY test that involves deploying or starting a model:

1. **Check port 9070**: Determine if a model is already running.
   ```bash
   ss -tlnp | grep 9070
   # or
   curl -s http://localhost:9070/v1/models
   ```

2. **Record the current state**: If something is running, note which model it is (vllm-fp8, qwopus, qwen35b, etc.). This is your **restore target**.

3. **Stop the existing model** (if any):
   ```bash
   # Identify the running service and stop it
   vllm_fp8 stop   # or qwopus stop, or qwen35b stop
   ```

4. Verify port 9070 is free before proceeding.

### Phase 2: Hard Timeout

**Every test MUST have a hard-coded timeout.** The test process may hang indefinitely (vLLM startup hangs, GPU OOM, deadlocked proxy, etc.). Without a timeout, the system stays broken.

- Set a hard timeout of **300 seconds (5 minutes)** for the entire test run. This covers:
  - Model loading time (~60-120s)
  - Health check (~10s)
  - Actual test execution (~20s)
  - Buffer for slowdowns

- Implement via `timeout` command or equivalent:
  ```bash
  timeout 300 python3 your_test.py
  # or
  timeout 300 bash -c '_deploy.sh --profile some-profile'
  ```

- **On timeout expiry**: the process is killed, execution jumps to Phase 3 (Restore).

### Phase 3: Post-Test Restore

**Regardless of test outcome (success, failure, or timeout), the system MUST be restored to its pre-test state.**

1. **Offload the test model**:
   ```bash
   vllm_fp8 stop    # or whatever was started for the test
   ```

2. **Verify port 9070 is free**:
   ```bash
   ss -tlnp | grep 9070   # should return nothing
   ```

3. **Restore the original model** (if one was detected in Phase 1):
   ```bash
   # Example: if vllm_fp8 was running before the test
   vllm_fp8 start
   ```

4. **Verify the restored model is healthy**:
   ```bash
   curl -s http://localhost:9070/v1/models   # /health, /v1/models
   ```

### Test Lifecycle Checklist

Every task must follow this flow:

```
┌─────────────────────────────────────────────┐
│  Phase 1: Pre-Test                          │
│  1. Check port 9070                         │
│  2. Record current model state              │
│  3. Stop existing model (if any)            │
│  4. Verify port 9070 is free                │
├─────────────────────────────────────────────┤
│  Phase 2: Run Test (with timeout)           │
│  1. Start test model                        │
│  2. Run health checks                       │
│  3. Execute test                            │
│  4. Timeout kills after 300s if not done    │
├─────────────────────────────────────────────┤
│  Phase 3: Restore                           │
│  1. Stop test model                         │
│  2. Verify port 9070 is free                │
│  3. Start the original model                │
│  4. Verify restored model is healthy        │
└─────────────────────────────────────────────┘
```

### Proxy Layer Considerations

When the proxy (cc-switch on port 15721) is involved in tests:

- The proxy needs to be started/stopped alongside the model
- After restoring the original model, restart the proxy if it was stopped
- Check proxy health: `curl http://localhost:15721/health`

---

## Critical Constraints

### 1. Port 9070 is Exclusive

Only ONE model can run on port 9070 at any time. All ~27B vLLM models need ~29 GB GPU memory — you can't run two simultaneously.

**Enforced by**: `common/port9070-guard.sh` (sourced by all start scripts). If port 9070 is occupied, start scripts refuse to run and exit with code 1.

### 2. NEVER Touch vLLM Processes Without Authorization

vLLM on port 9070 is the primary model for Claude Code and ALL other agents on this machine. Stopping it breaks everyone's AI backend.

**Before starting/stopping ANY model on port 9070:**
1. Confirm what's currently running (`ss -tlnp | grep 9070`)
2. Confirm with the user if the current model is the production model
3. Plan to restore immediately after

### 3. flash-attn Must NOT Be Installed

Compilation fails on Blackwell (sm_120). Each vLLM project directory has a `.nocompile` sentinel file. Start scripts check for flash-attn and refuse to start if detected:

```bash
pip list 2>/dev/null | grep -q "^flash-attn " && echo "FATAL: flash-attn installed"
```

### 4. TRITON_ATTN Backend Required

Both Qwen3.6-27B-FP8 and Qwopus3.6-27B-v2-FP8 require `--attention-backend TRITON_ATTN`. FLASHINFER would crash (models lack q/k/v scaling calibrations).

### 5. Attention Backend Evolution

vLLM 0.21.0 deprecated `VLLM_ATTENTION_BACKEND` environment variable. Backend is now set via `--attention-backend TRITON_ATTN` on the CLI.

Current vLLM profiles use **TRITON_ATTN** (see `--attention-backend` in each `models/*.yaml` — the single source of truth). SGLang profiles use **flashinfer**. Change backends only via the YAML + `generate-artifacts.py`; never edit a generated `start.sh` by hand.

### 6. vLLM Version

- Production vLLM: **0.21.0** (Zero-Compile Mode)
- PyTorch: **cu130** (CUDA 13.2)
- Shared venv: `~/deploy/vllm-prod/.venv/`

### 7. YaRN Context Extension

Qwen3.6 requires `VLLM_ALLOW_LONG_MAX_MODEL_LEN=1` to exceed `config.json`'s `max_position_embeddings` (40960). The actual `--max-model-len` is set to 200K via YaRN RoPE extension.

### 8. Model Auto-Registration

After model deployment, the model metadata is auto-registered with the LiteLLM proxy. This is handled by the deployment pipeline — verify via `curl http://localhost:9070/v1/models` after start.

---

## Key Files

| File | Purpose |
|------|---------|
| `model-deploy/deploy` | Unified deploy CLI (start/stop/status/list/init) |
| `model-deploy/config.yaml` | Profile definitions (engines, models, args) |
| `proxy-switch/deploy.sh` | Health check framework entry |
| `proxy-switch/profiles/*.json` | Engine/proxy/model config per deployment |
| `proxy-switch/core/health_check.py` | vLLM + llama-server + proxy checkers |
| `proxy-switch/core/sub_agent_test.py` | End-to-end Claude Code test |
| `vllm-prod/start.sh` | vLLM serve entry point with all args |
| `vllm-prod/services/vllm-fp8.service` | systemd service |
| `common/port9070-guard.sh` | Port 9070 mutual exclusion guard |
| `qwen35b-prod/start.sh` | llama-server entry with YaRN config |
| `qwopus-prod/start.sh` | Qwopus vLLM entry point |

---

## Common Commands

```bash
# Check what's using port 9070
ss -tlnp | grep 9070

# Check vLLM health
curl http://localhost:9070/v1/models

# Check proxy health
curl http://localhost:15721/health
curl http://localhost:15721/v1/models

# Check GPU
nvidia-smi

# systemd logs
journalctl --user -u vllm-fp8 -n 50 --no-pager
journalctl --user -u cc-switch-proxy -n 50 --no-pager

# Monitoring
cd vllm-grafana && docker compose up -d    # Start
cd vllm-grafana && docker compose down    # Stop
# Prometheus: http://localhost:9091
# Grafana: http://localhost:3000 / admin:admin
```

---

## Frozen / Do Not Touch

The following areas are **explicitly frozen** — do not test, deploy, debug, or modify unless instructed directly by the user:

| Area | Path | Reason |
|------|------|--------|
| **NVFP4** | `nvfp4-prod/` | NVFP4 deployment — on hold. No testing or deployment. |
| **DeepSeek** | `qwen35-9b-deepseek-prod/` | DeepSeek-related models — too old, out of date, not worth debugging. |
| **vLLM Next** | `vllm-next/` | Next-gen vLLM experiments — paused. |
| **vLLM Nightly** | `vllm-nightly/` | Nightly build testing — paused. |

If the user asks about these or directs work on them, that instruction overrides this list and should be recorded as an update.

---

## Proxy Lifecycle (Port 15721) — CRITICAL

The proxy (LiteLLM) is the most fragile component. It has caused the most regressions.

### Architecture

```
Agent/Claude Code → LiteLLM proxy (15721) → vLLM backend (9070) → GPU
```

### Key Files

| File | Purpose |
|------|---------|
| `deploy-lib/litellm-register.sh` | Core registration script — generates config, manages proxy lifecycle |
| `proxy-switch/litellm-proxy-config.yaml` | Generated config (DO NOT edit manually) |
| `proxy-switch/litellm-proxy-config.template.yaml` | Template — has `__CURRENT_MODEL__` placeholder |
| `proxy-switch/core/generate-litellm-config.py` | Reads backend /v1/models, fills template → generates config |

### Regression History: "All Green but Broken" (2026-07-20, commit dd8738c)

**Symptom**: TUI showed "all green" but proxy was routing to wrong model (Qwen3.5-9B instead of Qwen3.6-27B-FP8).

**Root Cause**: `check_litellm_health()` only checked `/health` and `/v1/models` endpoints. These respond 200 even when routing is broken. The old proxy process from a different session/venv (PID 1368530 from ~/.venv) was still serving stale routes.

**Why it took 20+ iterations to fix**:
1. The PID file pattern was deeply embedded — every deploy script trusted it
2. The health check pattern was copied everywhere — no one questioned it
3. The TUI "all green" gave false confidence — it looked like success
4. The real test (send a request through the proxy) was never written

**Fix**: Added `verify_routing()` to `register_litellm` (deploy time) AND `check_litellm_health` (runtime). Both now send a real `chat/completions` request through the proxy to verify end-to-end routing.

**Rule**: A health check that doesn't test the actual data path is not a health check. `/health` returning 200 means the process is alive, not that it's doing the right thing.

### Critical Bug Pattern: PID File Mismatch (2026-07-20, commit 4b28fd9)

**Problem**: The proxy can be started from multiple sources (systemd, manual CLI, different venvs). The PID file (`/tmp/litellm-advanced.pid`) only tracks one process. When another process occupies port 15721 from a different session, `register_litellm` would:

1. Read PID file → find stale/dead PID
2. Think "no proxy running" → skip kill
3. Start new proxy → port 15721 already occupied → bind fails or binds to wrong port
4. Old proxy continues serving stale routes (e.g., `Qwen3.5-9B` instead of `Qwen3.6-27B-FP8`)
5. Health checks (`/health`, `/v1/models`) return 200 → TUI shows all-green
6. **Actual routing is broken**

**Fix**: `register_litellm` now uses `fuser 15721/tcp` to detect ANY process on the port, kills it with SIGTERM then SIGKILL, then starts fresh. After start, `verify_routing()` sends a real `chat/completions` request through the proxy to confirm end-to-end routing works before declaring success.

### Rules

- **NEVER trust the PID file** to determine if the proxy is running. Always use `fuser 15721/tcp`.
- **Always verify routing end-to-end**. A 200 on `/health` or `/v1/models` does NOT mean routing works.
- **判定的两层是「身份 + 有没有出词」**（`deploy-lib/verify_routing_check.py`）：
  响应自报的 `model` 必须等于请求的 `model`（这才是 routing），且 `content` /
  `reasoning_content` / `thinking_blocks` / `usage.completion_tokens` 任一非空。
  **不要只看 `content`** —— 推理模型会把 token 预算先花在 `reasoning_content` 上，
  旧判定因此在 2026-10-20 把好链路判成坏的（假阴性 → 会被回滚）。
- **The template `model_name` is intentionally hardcoded**. `Qwen3.6-27B-FP8` in `litellm-proxy-config.template.yaml` is a fixed alias — it's the name agents use to request the model. The backend routing (`litellm_params.model`) uses `__CURRENT_MODEL__` which is replaced dynamically.
- **When debugging proxy issues**, check: (1) what's on port 15721 (`fuser`), (2) what config LiteLLM loaded (`/tmp/litellm-advanced.log`), (3) send a real request through the proxy, not just health checks.
- **`anthropic/` prefix and `api_base` must be changed together**. The template uses `anthropic/__CURRENT_MODEL__` with `api_base: http://localhost:{{BACKEND_PORT}}` (no trailing `/v1`). LiteLLM's anthropic handler appends `/v1/messages` automatically. Changing the prefix without adjusting `api_base` (or vice versa) causes 404 errors on all requests.

### Regression: anthropic/ 前缀迁移不完整 (2026-07-20)

**Symptom**: All proxy requests returned 404 after config regeneration.

**Root Cause**: `model` prefix was changed from `openai/` to `anthropic/`, but `api_base` still had `/v1` suffix, causing LiteLLM to construct `http://localhost:9070/v1/v1/messages` → vLLM returned Not Found.

**Fix**: Changed `api_base` from `http://localhost:{{BACKEND_PORT}}/v1` to `http://localhost:{{BACKEND_PORT}}`.

**Why anthropic/ prefix**: The `openai/` prefix forces LiteLLM to convert OpenAI→Anthropic format, which emits duplicate `message_start` SSE events that break the Anthropic SDK (used by Claude Code), causing silent stream termination in tool_use scenarios. The `anthropic/` prefix uses vLLM's native Anthropic Messages API (vLLM 0.21.0+), bypassing the conversion layer entirely.

### Regression: Streaming Break — Duplicate message_start (Issue #11, 2026-07-24)

**Symptom**: Claude Code streaming breaks in ~50% of tool_use scenarios. SSE stream contains duplicate `message_start` events, causing Anthropic SDK to silently terminate.

**Root Cause**: LiteLLM's OpenAI→Anthropic SSE conversion layer (triggered by `openai/` prefix) emits two identical `message_start` events. The first is from LiteLLM's conversion wrapper, the second from the actual vLLM response.

**Fix** (deployed 2026-07-24):
1. Template uses `anthropic/` prefix + `api_base` without `/v1` suffix
2. `extract_system` hook (`proxy-switch/core/extract_system.py`) extracts system messages from the messages array into the `system` parameter (vLLM's strict Anthropic endpoint rejects system roles in the array)
3. `PYTHONPATH` set in systemd service (`cc-switch-proxy.service`) and `litellm-register.sh`
4. CI test: `proxy-switch/tests/test_streaming_sse.py` (required pass in proxy-ci.yml)

**Rules**:
- **NEVER revert to `openai/` prefix** — it produces duplicate SSE events
- **`anthropic/` prefix and `api_base` must be changed together** (see above)
- **OpenAI API clients are unaffected** — they call `/v1/chat/completions` which LiteLLM handles normally; only the internal routing to vLLM changed
- **SSE streaming test is CI-required** — any proxy config change must pass `test_streaming_sse.py`

---

## CI/CD Infrastructure — Self-Hosted Runner & GitHub Auth

The self-hosted runner and GitHub CLI auth are critical for CI/CD. Both have caused silent failures.

### Network Topology

```
GitHub Actions → WARP SOCKS5 (40000) → socks5-http-proxy (10801) → Internet
```

All outbound HTTPS traffic (git push, gh CLI, runner → GitHub) goes through WARP → socks5-http-proxy on port 10801.

### Runner Location — CRITICAL

```
/home/xuefeiz2/actions-runner/          ← ACTIVE runner (OLD installation)
~/.github-runner/deploy/                ← UNUSED (gh-runner-deploy.service is disabled)
```

**Always use `/home/xuefeiz2/actions-runner/`.** The systemd service is `actions-runner-deploy.service` (NOT `gh-runner-deploy`).

### Runner Labels

Managed via **GitHub Web UI** → Settings → Actions → Runners. Fine-grained PATs do NOT support the runner management API.

Required labels: `self-hosted`, `Linux`, `X64`, `gpu`, `deploy`

| Workflow | Needs |
|----------|-------|
| `daily-triage.yml` | `[self-hosted, deploy]` |
| `chain-test.yml` | `[self-hosted, gpu, linux]` |
| `e2e-test.yml` | `[self-hosted, gpu, linux]` |
| `proxy-ci.yml` | `[self-hosted, gpu, linux]` |

### GitHub CLI Authentication — CRITICAL

**Always use Fine-grained PAT, never `gh auth login`.**

| Auth Method | Expiry | Status |
|-------------|--------|--------|
| `gh auth login` (OAuth `gho_`) | ~8 hours, no refresh | **DO NOT USE** |
| Fine-grained PAT (`github_pat_`) | Never (unless manually set) | **USE THIS** |

Required PAT permissions: Contents (R+W), Actions (R+W), Issues (R+W), Pull requests (R+W). Repository access must be "All repositories".

Configure: `gh auth login --with-token <<< "github_pat_11..."`

### Git Configuration

`~/.gitconfig` has `sslVerify = false` (WARP can cause SSL issues), `git://` rewritten to `https://`, and localhost proxy bypassed. Push/pull uses `gh auth git-credential` helper.

### Regression History

#### GH Auth Silent Expiry (2026-07-27)

**Symptom**: `gh` CLI commands suddenly fail with authentication errors after ~8 hours. No warning, no notification.

**Root Cause**: `gh auth login` stores an OAuth `gho_` token without refresh_token. The token expires in ~8 hours silently.

**Fix**: Switched to Fine-grained PAT via `gh auth login --with-token`. PAT does not expire unless manually revoked or given an expiration date.

**Rule**: NEVER use `gh auth login` interactively. Always use `gh auth login --with-token` with a Fine-grained PAT.

#### Runner Not Receiving Jobs — Missing Label (2026-07-27)

**Symptom**: Runner process is alive, connected to GitHub, but workflows remain `queued` indefinitely.

**Root Cause**: Runner had labels `self-hosted`, `Linux`, `X64`, `gpu` but workflows require `deploy` label. Label was never added because runner registration was done via Web UI and labels weren't configured.

**Fix**: Added `deploy` label via GitHub Web UI → Settings → Actions → Runners. Runner auto-reconnected after receiving `ForceTokenRefreshMessage`.

**Rule**: After runner registration or label changes, verify with a test workflow dispatch before assuming it works.

#### Two Runner Services Confusion (2026-07-27)

**Symptom**: Two runner systemd services exist, only one is active. New service fails because it's not configured.

**Root Cause**: Runner was installed twice — old at `/home/xuefeiz2/actions-runner/` (active), new at `~/.github-runner/deploy/` (unconfigured). AGENTS.md documented the new path, which was wrong.

**Fix**: Disabled `gh-runner-deploy.service`, confirmed `actions-runner-deploy.service` is the correct service. Updated documentation.

---

## Loop Engineering — Automation Pipeline

This project uses a **Loop Engineering** system: an automated pipeline where GitHub Actions schedules triage runs, a self-hosted runner on this machine executes them, and local Agents (Grok/OMP) classify Issues, implement fixes, and update state.

### Architecture — Two Layers

```
┌─────────────────────────────────────────────────────────────────┐
│  Cloud: GitHub Actions (.github/workflows/daily-triage.yml)      │
│  Schedule: cron 08:00 UTC weekdays + issue/PR event triggers    │
│  Runs on: self-hosted runner (this machine, label: "deploy")    │
│                                                                  │
│  1. scripts/loop-agent-run.sh (wrapper)                         │
│     → model readiness check (port 9070 + 15721)                 │
│     → build prompt from triage.mds + STATE.md + GitHub signals  │
│     → spawn Agent (Grok primary, OMP fallback)                  │
│     → Agent triages Issues/PRs into Fix/Quarantine/Escalate     │
│     → Agent comments on Issues, updates STATE.md                │
│     → git commit + push results                                 │
└────────────────────┬────────────────────────────────────────────┘
                     │ git push results
                     ▼
┌─────────────────────────────────────────────────────────────────┐
│  Local: Harness (scripts/loop-harness.py)                       │
│  Schedule: systemd timer (every 6h on weekdays)                 │
│  1. git pull → get latest state                                 │
│  2. Model readiness check                                       │
│  3. Read task_list.md + STATE.md                                │
│  4. Spawn Agents with concurrency control (max 3)              │
│  5. Agents triage, comment, implement fixes                     │
│  6. git commit + push results                                   │
└─────────────────────────────────────────────────────────────────┘
```

### Agent Binary Paths — CRITICAL

Grok and OMP are **shell aliases**, not PATH binaries. In non-interactive bash (scripts, runner), aliases are NOT expanded. Always use the real binary paths:

```bash
GROK_BIN="/home/xuefeiz2/3rd/grok-build/target/debug/xai-grok-pager"
OMP_BIN="/home/xuefeiz2/3rd/llm_agent/oh-my-pi/packages/coding-agent/dist/omp"
```

Both `loop-agent-run.sh` and `loop-harness.py` use `GROK_BIN`/`OMP_BIN` environment variables with these defaults. **Never use `command -v grok` in scripts.**

### Classification Buckets

Every Issue/PR signal goes into exactly one bucket:

| Bucket | Meaning | Follow-up |
|--------|---------|-----------|
| **Fix** | Can be resolved automatically | Agent implements the fix |
| **Quarantine** | Uncertain — isolate and observe | Re-review next run |
| **Escalate** | Beyond Agent capability | Record in `.loop/escalations.md` |
| **Noise** | Not actionable | Ignore |

### Loop Level: L2 (Triage + Fix)

- Agent **may implement fixes** for items classified as "Fix"
- Each fix is committed separately with a descriptive message
- Frozen areas are never touched (see below)
- Same issue fails 3 consecutive fix attempts → escalate, stop retrying

### Key Files

| File | Purpose |
|------|---------|
| `.github/workflows/daily-triage.yml` | Cloud scheduler — self-hosted runner |
| `scripts/loop-agent-run.sh` | Runner entry — model check + prompt build + Agent spawn + commit |
| `scripts/loop-harness.py` | Local executor — concurrency + task processing |
| `scripts/model-ready-check.sh` | Model readiness check + two-phase auto-restore |
| `scripts/install-runner.sh` | Install self-hosted runner as systemd --user service |
| `.loop/STATE.md` | Persistent state (current tasks, priorities, context) |
| `.loop/LOOP.md` | Loop configuration (architecture, levels, upgrade path) |
| `.loop/loop-run-log.md` | Run history (append-only) |
| `.loop/escalations.md` | Escalation log (append-only) |
| `.loop/skills/triage.mds` | Triage skill definition (rules, constraints) |

### Runner Setup

The self-hosted runner lives at `/home/xuefeiz2/actions-runner/` and runs as a systemd --user service (`actions-runner-deploy`). It requires `loginctl enable-linger` for boot auto-start.

```bash
# Check runner status
systemctl --user status actions-runner-deploy

# Check runner logs
journalctl --user -u actions-runner-deploy -n 20 --no-pager

# Check diag logs
tail -30 /home/xuefeiz2/actions-runner/_diag/Runner_*.log

# Manual trigger for testing
# Go to: https://github.com/Xuefei-Zhang/deploy/actions/workflows/daily-triage.yml
# Click "Run workflow" → workflow_dispatch
```

**Note**: Runner labels are managed via GitHub Web UI, not CLI. Fine-grained PATs do not support the runner management API.

### Local Harness

```bash
# Run harness manually
python3 scripts/loop-harness.py          # run all pending tasks
python3 scripts/loop-harness.py --dry    # show what would run
python3 scripts/loop-harness.py --agent grok   # use Grok (default)
python3 scripts/loop-harness.py --agent omp    # use OMP

# systemd timer
systemctl --user status deploy-loop-harness.timer
```

### Model Readiness Gate

Before spawning any Agent, both the runner wrapper and local harness run `model-ready-check.sh`:

1. Check port 9070 (vLLM) and port 15721 (LiteLLM proxy) via `health_check.py`
2. If either is down → two-phase auto-restore:
   - Phase 1: `vllm_fp8 stop && vllm_fp8 start` (also triggers proxy registration)
   - Phase 2: Verify proxy independently, force-restart LiteLLM if needed
3. If restore fails → record escalation, skip the run, auto-retry next cycle

### Loop-Specific Constraints

- **Max concurrent Agents**: 3 (GPU/KV cache constraint)
- **Agent timeout**: 300 seconds per spawn
- **Frozen areas**: Never touch `nvfp4-prod/`, `qwen35-9b-deepseek-prod/`, `vllm-next/`, `vllm-nightly/`
- **Kill switch**: `loop-pause-all` label on any Issue stops processing
- **Escalation**: Async — never blocks waiting for user response

---
## A2A Workers (Agent2Agent Protocol)

Grok 和 Claude Code 被包成本机 A2A v1.0 server（JSON-RPC over HTTP），供其他程序以标准 agent-to-agent 方式委托任务。模型链路不变（各自 CLI 走自己的本地模型）。

|服务|Agent|端口|端点|
|---|---|---|---|
|`a2a-grok.service`|Grok CLI|41241|`http://127.0.0.1:41241/a2a/jsonrpc`|
|`a2a-claude.service`|Claude Code CLI|41242|`http://127.0.0.1:41242/a2a/jsonrpc`|

```bash
# 查看 agent card（能力发现）
curl -s http://127.0.0.1:41241/.well-known/agent-card.json

# 发一个任务（纯标准库 client，无需 SDK）
python3 a2a/a2a_client.py http://127.0.0.1:41241 "任务文本" --timeout 300
```

- 实现：`a2a/worker.py`（a2a-sdk 1.1.2，独立 venv `a2a/.venv`）；任务 = CLI 一次性 prompt（`-p`），stdout 作为 task artifact 返回；单任务超时 800s（`AGENT_WORKER_TIMEOUT`）。
- 协议要点：v1.0 请求必须带 `A2A-Version: 1.0` 头；JSON-RPC 方法名为 PascalCase（`SendMessage`/`GetTask`）；message 需要 `message_id`。
- 端口 41241/41242 为 A2A 专属，勿与其他服务复用；不碰 9070/15721。

---


## Git

---

## 当前服役模型与上下文纪律（2026-10-14 起，覆盖上方旧条目）

**9070 现在跑的是 `sglang-coder390-mixed`**（Qwen3.8-27B-Coder390 NVFP4 W4A4-W8A8 + DFlash2 8 草稿 + decode CUDA graph），经 15721 统一 alias `Qwen3.6-27B-FP8` 服务所有 agent。vLLM FP8 生产（`vllm-qwen38-fp8`）退为备用 profile。

**上下文硬纪律（违反 = 请求 400 直接断，不是变慢）**：

| 项 | 值 |
|---|---|
| 服务端硬顶 | **262,144 token（原生，未开 YaRN）** |
| 触发条件 | prompt + max_completion_tokens > 262144 即 400 |
| agent 侧 compact 阈值 | **200,000**（已配：jcode / grok `qwen-local` / OpenCode / OpenClaw 全部 200K） |
| 为什么不是 256K | grok 输出配额 32K：200K+32K=232K ≤ 262K，留 29K 余量吸收工具结果洪峰；256K+32K 必爆 |

**速度随上下文的实测（graph-on）**：2K=168 → 64K=95 → 200K=81 tok/s（真 token 率）。**短会话本身就是最大的提速手段**，compact 不只是纪律，是性能。数据与调参记录见 `docs/coder390-perf-report-2026-10-14.md`。

**回到旧 1M 配置的方法**（不推荐，仅记录）：旧 vLLM 的 YaRN factor 4.0 override 可迁移到 SGLang `--json-model-override-args`，但 mrope+yarn 组合未经发布方验证、1M 质量无人测过。要开先跑长程 needle 冒烟。

---

## RAG 嵌入 sidecar（2026-10-21 起）

9075 上跑 **Qwen3-Embedding-8B**（bf16，4096 维），作为 `sglang-coder390-mixed-prod`
的 **sidecar**（不是可切换链路，不在 `config.yaml` 注册表里，没有独立 CLI）。
agent 侧统一走 15721 的 `/v1/embeddings`，模型名 **`qwen3-embedding-8b`**。

| 项 | 值 |
|---|---|
| 事实源 | `model-deploy/models/sglang-coder390-embed-prod.yaml`（`kind: embedding`） |
| 端口 / 入口 | 9075 直连 / `http://127.0.0.1:15721/v1/embeddings` |
| 显存 | 实占 **18.17 GiB**（权重 15.27 + KV 1.13 + 运行时 1.7），卡片留白 ~2 GiB |
| 生命周期 | **独立**：`qwen3_embed start/stop`。主链 start 不拉起它，stop 会回收它 |
| 路由来源 | `generate-litellm-config.py` 从 YAML 里 `kind: embedding` 派生（不探测端口） |

**它是独立单元，不是链路的一部分**（2026-10-22 起）：主链起来不会带它，要显式
`qwen3_embed start`；主链 stop 会顺手回收它（防孤儿）。做这个拆分的原因很实际：
主链 73 GiB + sidecar 19.5 GiB 长驻 = **92 GiB**，卡片只剩 89 MiB，
`~/data/sinsoft/training` 的 YOLO 训练被挤在 3.7 GiB 里跑不动。
要跑训练：`qwen3_embed stop` → `sglang_coder390_mixed stop`。

**顺序铁律仍然有效：先聊天模型 ready，再起嵌入模型。** SGLang 的 `--mem-fraction-static`
是相对「启动那一刻的空闲显存」算的，8B 先占 19 GiB 会让 27B 直接
`Loaded weights leave no GPU memory`。这条由 `qwen3_embed start` 的主链门禁（看
systemd + 端口，**不看 `/health`** —— 训练压住时它要 7 s 才回）、start.sh 的
「等主链 + `min_free_mib` 预检」和 unit 的 `PartOf=` 共同保证，**不要改成并行启动**。

**显存不够时**：`sglang.max_total_tokens`（当前 8192）是唯一有效的旋钮 ——
降到 4096 省 1.13 GiB，代价是并发嵌入批量减半。1M 链路下 sidecar 会被
`min_free_mib` 预检挡下，这是有意为之。

**这个池同时也是单请求的硬上限，且超池不报错**（2026-10-22 实测）：
单个请求超过 8,192 token 时调度器排不上它，请求**永远排队**——不返回 400、
服务端无日志、客户端挂到超时，而服务本身健康（其他请求仍 16 ms）。
8,135 tok → 200（0.0 s）；~10,013 tok → 挂住。所以「客户端超时」的正确读法
是「块切太大」，出路是调大池或客户端切块。

**验证它不是「进程活着」**：`qwen3_embed test`（= `deploy embed test`
= `sglang_coder390_mixed embed-test` = `scripts/embed-smoke.py`，唯一实现处）。判据落在数据上：维度 == profile 的
`embedding_dim`、向量非常数、`同义 > 相关 > 无关` 且差值 ≥ 0.15、检索 top-1 命中、
过代理时 `response.model` == 别名、按池的 80% 发一个大块。退出码 **0 PASS /
3 NO-DATA（没跑就不下结论）/ 1 FAIL**。`--probe-ceiling` 可复现「超池 = 挂住」。
离线回归：`tests/test_embedding_smoke.py`（假后端构造三种坏法，断言脚本必须失败）、
`tests/test_embedding_sidecar.py`（profile 形态 / 生命周期接线 / 路由派生）。

细节、实测性能、rerank 说明与排障：`docs/embedding-rag.md`。
