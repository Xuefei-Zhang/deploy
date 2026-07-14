# E2E CI Workflow 架构图

## 整体架构

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                                GitHub Actions                                │
│                                                                              │
│   Trigger: push/main │ PR │ schedule(UTC 06:00) │ workflow_dispatch         │
│                                                                              │
│  ┌──────────────┐    ┌──────────────┐    ┌──────────────┐                   │
│  │  Job 1:      │───▶│  Job 2:      │    │  Job 3:      │                   │
│  │  Validate    │    │  E2E Serial  │    │  Dry-run     │                   │
│  │  (ubuntu)    │    │  (self-host) │    │  (ubuntu)    │                   │
│  │  YAML+Py     │    │  GPU runner  │    │  Schema      │                   │
│  └──────────────┘    └──────────────┘    └──────────────┘                   │
│                              │                                               │
│                              │  Artifacts:                                   │
│                              │  e2e-test-reports/                            │
│                              │  e2e-orchestrator.log                          │
│                              ▼                                               │
└──────────────────────────────┼───────────────────────────────────────────────┘
                               │
                               ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│                          Self-Hosted Runner (GPU)                             │
│                                                                               │
│  ┌─────────────────────────────────────────────────────────────────────────┐ │
│  │                     run-e2e-all.sh (Orchestrator)                        │ │
│  │                                                                          │ │
│  │  Phase 1: Detect Production                                              │ │
│  │  ┌─────────────────────────┐                                            │ │
│  │  │ curl :9070/v1/models  ──▶ Qwen3.6-27B-FP8                           │ │
│  │  │ systemctl is-active  ──▶ vllm-fp8                                   │ │
│  │  └─────────────────────────┘                                            │ │
│  │                        │                                                 │ │
│  │                        ▼                                                 │ │
│  │  Phase 2: Offload Production                                             │ │
│  │  ┌─────────────────────────┐                                            │ │
│  │  │ systemctl stop vllm-fp8 │                                            │ │
│  │  │ wait :9070 free (60s)   │                                            │ │
│  │  │ nvidia-smi --gpu-reset  │                                            │ │
│  │  └─────────────────────────┘                                            │ │
│  │                        │                                                 │ │
│  │                        ▼                                                 │ │
│  │  Phase 3: Serial Profile Loop (Fail-Fast)                               │ │
│  │                                                                          │ │
│  │  ┌──── Profile ───────────────────────────────────────────────────────┐  │ │
│  │  │ Step 1: Hardware Check                                              │  │ │
│  │  │  ┌─ GPU memory ─┐  ┌─ Port 9070 ─┐  ┌─ Dependencies ─┐            │  │ │
│  │  │  │ nvidia-smi    │  │ lsof :9070  │  │ vllm --version │            │  │ │
│  │  │  └───────────────┘  └─────────────┘  └────────────────┘            │  │ │
│  │  │                                                                     │  │ │
│  │  │ Step 2: Deploy + Test                                               │  │ │
│  │  │  ┌─ Start vLLM ──────────────────────────────────────────┐         │  │ │
│  │  │  │ vllm serve /path/to/model --port 9070 ...             │         │  │ │
│  │  │  └────────────────────────┬──────────────────────────────┘         │  │ │
│  │  │                           │ wait :9070 ready (300s)                │  │ │
│  │  │                           │                                        │  │ │
│  │  │  ┌─ Proxy (if enabled) ──────────────────────────────────┐        │  │ │
│  │  │  │ type=litellm:  start-litellm.sh --port 15721 --force  │        │  │ │
│  │  │  │ type=cc-switch: python cc-switch-proxy.py :15721      │        │  │ │
│  │  │  └────────────────────────┬──────────────────────────────┘        │  │ │
│  │  │                           │ wait :15721 ready (30s)              │  │ │
│  │  │                           │                                        │  │ │
│  │  │  ┌─ Direct Tests ──────────────────────────────────────────┐      │  │ │
│  │  │  │ OpenAI SDK → :9070 (basic-chat, multi-turn, stream, tool)│     │  │ │
│  │  │  └─────────────────────────────────────────────────────────┘      │  │ │
│  │  │  ┌─ Proxy Tests ───────────────────────────────────────────┐      │  │ │
│  │  │  │ OpenAI SDK → :15721 (proxy-basic-chat, proxy-...)       │      │  │ │
│  │  │  │ Key: sk-litellm-proxy                                    │      │  │ │
│  │  │  └─────────────────────────────────────────────────────────┘      │  │ │
│  │  │  ┌─ Anthropic Tests ───────────────────────────────────────┐      │  │ │
│  │  │  │ HTTP → :15721/messages (if configured)                  │      │  │ │
│  │  │  └─────────────────────────────────────────────────────────┘      │  │ │
│  │  │                                                                     │  │ │
│  │  │ Step 3: Offload                                                     │  │ │
│  │  │  ┌─ Stop vLLM ──────┐  ┌─ Stop Proxy ────┐  ┌─ Verify ────────┐   │  │ │
│  │  │  │ systemctl/kill   │  │ kill litellm    │  │ :9070 freed     │   │  │ │
│  │  │  └──────────────────┘  └─────────────────┘  └─────────────────┘   │  │ │
│  │  │                                                                     │  │ │
│  │  │ Report: /tmp/e2e-reports/{profile}/{report.md, report.json}         │  │ │
│  │  └─────────────────────────────────────────────────────────────────────┘  │ │
│  │                                                                          │ │
│  │  GPU Reset between profiles                                               │ │
│  │  nvidia-smi --gpu-reset │ fuser -k /dev/nvidia*                           │ │
│  │                                                                          │ │
│  │  Phase 4: Restore Production                                             │ │
│  │  ┌─────────────────────────┐                                            │ │
│  │  │ systemctl start vllm-fp8 │                                           │ │
│  │  │ wait :9070 ready (180s) │                                           │ │
│  │  └─────────────────────────┘                                            │ │
│  └─────────────────────────────────────────────────────────────────────────┘ │
│                                                                               │
│  Profile Matrix:                                                              │
│  ┌─────────────────────┬────────┬──────────┬──────────┬────────┬──────────┐  │
│  │ Profile             │ Engine │ VRAM     │ Proxy    │ Tests  │ Duration │  │
│  ├─────────────────────┼────────┼──────────┼──────────┼────────┼──────────┤  │
│  │ qwen35-9b-prod      │ vLLM   │ ~18GB    │ (none)   │ 5      │ ~73s     │  │
│  │ qwen25-14b-1m-prod  │ vLLM   │ ~28GB    │ (none)   │ 4      │ ~71s     │  │
│  │ qwopus-prod         │ vLLM   │ ~54GB    │ litellm  │ 10     │ ~136s    │  │
│  │ vllm-prod           │ vLLM   │ ~54GB    │ cc-sw    │ 11     │ ~147s    │  │
│  │ qwen35b-prod        │ llama  │ ~30GB    │ (none)   │ 3      │ ~38s     │  │
│  └─────────────────────┴────────┴──────────┴──────────┴────────┴──────────┘  │
│  Total: 33 tests in ~20 minutes (serial, single GPU)                          │
│                                                                               │
│  Fail-Fast: first profile FAIL → break loop → restore production              │
│  Timeout: 600s per profile                                                    │
└────────────────────────────────────────────────────────────────────────────────┘
```

## 代理链数据流

```
Client (Cloud Code / Agent)
    │
    │  base_url=http://localhost:15721/v1
    │  api_key=sk-litellm-proxy
    │  model=Qwen3.6-27B-FP8  (or any model name)
    │
    ▼
┌──────────────────┐
│  LiteLLM Proxy   │  :15721
│  (FastAPI)       │
│                  │
│  Route:          │
│  Qwen3.6-27B-FP8 │──→ openai/Qwen3.6-27B-FP8
│  claude-*        │──→ openai/Qwen3.6-27B-FP8  (Anthropic→OpenAI)
│  * (wildcard)    │──→ openai/Qwen3.6-27B-FP8  (passthrough)
└────────┬─────────┘
         │
         │  api_base=http://localhost:9070/v1
         │  api_key=sk-vllm-local
         │
         ▼
┌──────────────────┐
│  vLLM / llama-   │  :9070
│  server          │
│                  │
│  GPU: RTX PRO    │
│  6000 Blackwell  │
│  (96GB VRAM)     │
└──────────────────┘
```

## Fail-Safe 包装

```
Each profile is wrapped in a fail-safe:

  ┌──────────────────────────────────────────────────┐
  │ Fail-Safe                                        │
  │ ┌──────────────────────────────────────────────┐ │
  │ │ 1. Stop production (systemctl --user stop)   │ │
  │ │ 2. Free port 9070                            │ │
  │ │ 3. Run Step 1 → Step 2 → Step 3              │ │
  │ │ 4. Restore production (systemctl --user start)│ │
  │ │ 5. Wait production ready on :9070            │ │
  │ └──────────────────────────────────────────────┘ │
  │ Even on crash → production restored               │
  └──────────────────────────────────────────────────┘

Overall pipeline:
  - Fail-fast: first profile fails → stop → restore → exit 1
  - Each profile max 600s (10 min)
  - GPU reset between profiles
```

## 触发与执行时间线

```
Push/PR/CRON → GitHub Actions
                  │
                  ├─▶ Job 1: Validate (parallel, ~10s)
                  │
                  ├─▶ Job 3: Dry-run (parallel, ~10s)
                  │
                  └─▶ Job 2: E2E Serial (needs: validate)
                          │
                          │  ~20 min total
                          │
                          ├─ Phase 1: Detect     (~1s)
                          ├─ Phase 2: Offload    (~90s)
                          ├─ Phase 3: Loop       (~20min)
                          ├─ Phase 4: Restore    (~100s)
                          │
                          └─ Upload artifacts    (~10s)
```
