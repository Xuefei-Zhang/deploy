# E2E Test Architecture — Before & After

## 1. Current Architecture

### CI Pipeline

```
GitHub CI (push / PR / schedule)
│
├─── Cloud Runner (ubuntu-latest) ── no GPU
│     ├── Validate Configs (YAML syntax + py_compile)
│     ├── Unit Tests (pytest)
│     └── Dry-run (config lint for all profiles)
│
└─── Self-Hosted Runner (GPU)
      └── Smoke Test (EXISTING)
            --profile vllm-prod --no-deploy --steps 2
            Tests proxy against ALREADY-RUNNING backend
            Does NOT deploy any models
```

### Smoke Test Data Flow

```
Smoke Test → Proxy Layer (port 15721) → Already-Running Backend (port 9070)
              LiteLLM / cc-switch            Whatever you booted with
```

### File Structure

```
~/deploy/
├── model-deploy/
│   ├── e2e-test.py              ← 1500-line 3-step framework
│   ├── e2e-proxy-test.py        ← ~25 test cases (NOT called by CI)
│   └── e2e-test-config/*.yaml   ← 8 profiles
│
├── vllm-prod/e2e-test.sh  ──────┐
├── qwopus-prod/e2e-test.sh ─────┤
├── qwen35-9b-prod/e2e-test.sh ─┤  shell wrappers (1-liners)
├── qwen35b-prod/e2e-test.sh ───┤  all call e2e-test.py --profile <name>
│                                │
└── ...                          ─┘
                                  ↓
                          model-deploy/e2e-test.py
                          (3-step: hardware → deploy+test → offload)
                          run_all_models() SKIPS profiles sharing port 9070
                          → only runs first model, then stops
```

### Problems

| # | Problem |
|---|---------|
| 1 | Smoke test only checks proxy → existing backend; does NOT deploy models |
| 2 | No serial model deployment cycle |
| 3 | `run_all_models()` skips profiles sharing port 9070 (they all do) |
| 4 | `e2e-proxy-test.py` (~25 cases) not integrated into CI |
| 5 | No production detection / restoration |
| 6 | qwopus-prod has `proxy.enabled: false` — inconsistent |

---

## 2. Target Architecture

### CI Pipeline

```
GitHub CI (push / PR / schedule)
│
├─── Cloud Runner (ubuntu-latest) ── no GPU (unchanged)
│     ├── Validate Configs
│     ├── Unit Tests
│     └── Dry-run
│
└─── Self-Hosted Runner (GPU)
      │
      ├── Smoke Test (kept — fast proxy-only check)
      │
      └── Full E2E Serial Test (NEW)
            model-deploy/run-e2e-all.sh
            │
            ├── Phase 1: Detect production model on port 9070
            ├── Phase 2: Offload production
            ├── Phase 3: Loop 6 profiles (SERIAL, one GPU)
            │     │
            │     ├── [1] qwen35-9b-prod/e2e-test.sh ──deploy──→ GPU :9070 ──proxy test──→ report.md
            │     ├── GPU reset (nvidia-smi --gpu-reset)
            │     │
            │     ├── [2] qwen35-9b-deepseek-prod/e2e-test.sh ──deploy──→ GPU :9070 ──proxy test──→ report.md
            │     ├── GPU reset
            │     │
            │     ├── [3] qwen25-14b-1m-prod/e2e-test.sh ──deploy──→ GPU :9070 ──proxy test──→ report.md
            │     ├── GPU reset
            │     │
            │     ├── [4] qwopus-prod/e2e-test.sh ──deploy──→ GPU :9070 ──proxy test──→ report.md
            │     ├── GPU reset
            │     │
            │     ├── [5] vllm-prod/e2e-test.sh ──deploy──→ GPU :9070 ──proxy test──→ report.md
            │     ├── GPU reset
            │     │
            │     └── [6] qwen35b-prod/e2e-test.sh ──deploy──→ GPU :9070 ──proxy test──→ report.md
            │
            └── Phase 4: Restore production model
```

### Timeout Handling

```
Each profile has a 10-minute hard ceiling:
  - Deploy phase: 5 minutes (model load + wait-for-ready)
  - Test phase:   5 minutes (full proxy test suite)
  - On timeout:   SIGKILL → nvidia-smi --gpu-reset → move to next
```

### Per-Profile Test (inside e2e-test.py)

```
Profile YAML config
  │
  ├── Step 1: Hardware check (GPU memory, port, dependencies)
  │
  ├── Step 2: Deploy + Test
  │     ├── Start model (vllm serve / llama-server)
  │     ├── Start proxy (cc-switch / LiteLLM)
  │     ├── Wait for ready (/v1/models)
  │     │
  │     ├── Run e2e-proxy-test.py (full suite):
  │     │     ├── OpenAI: basic chat, multi-turn, streaming
  │     │     ├── OpenAI: tool calling, concurrent requests
  │     │     ├── Anthropic: basic messages, streaming, multi-turn
  │     │     ├── Error handling: wrong API key, unknown model, bad JSON
  │     │     └── Proxy: /v1/models, /health, API key isolation
  │     │
  │     └── Generate markdown report
  │
  └── Step 3: Offload
        ├── Stop model process
        ├── Stop proxy
        └── Verify port freed
```

### File Structure (After)

```
~/deploy/
├── model-deploy/
│   ├── e2e-test.py              ← 3-step framework (unchanged)
│   ├── e2e-proxy-test.py        ← Full proxy test suite (NOW called by CI)
│   ├── run-e2e-all.sh           ← NEW orchestrator
│   └── e2e-test-config/*.yaml   ← 6 profiles (nvfp4 & vllm-next excluded)
│
├── vllm-prod/e2e-test.sh  ──────┐
├── qwopus-prod/e2e-test.sh ─────┤  Still 1-liner wrappers
├── qwen35-9b-prod/e2e-test.sh ─┤  Independently callable
├── qwen35-9b-deepseek-prod/ ───┤
├── qwen25-14b-1m-prod/e2e-test.sh ─┤
├── qwen35b-prod/e2e-test.sh ──┤
│                                │
└── ...                          ─┘
                                  ↓
                          model-deploy/e2e-test.py
                          (same 3-step framework)
                                  ↓
                          model-deploy/e2e-proxy-test.py
                          (full proxy test suite — ~25 cases)
```

---

## 3. Shell and Python Relationship

```
                    ┌─────────────────────────────┐
                    │  model-deploy/run-e2e-all.sh │  ← NEW orchestrator
                    │  (shell, manages serial     │
                    │   cycle + GPU reset)        │
                    └──────────┬──────────────────┘
                               │ calls (serial)
                               ▼
    ┌────────────────────────────────────────────────────┐
    │  <profile>/e2e-test.sh  (shell wrapper, 1-liner)  │
    │  "exec python3 ~/deploy/model-deploy/e2e-test.py  │
    │   --profile <name> $@"                           │
    └────────────────────┬──────────────────────────────┘
                         │ calls
                         ▼
    ┌────────────────────────────────────────────────────┐
    │  model-deploy/e2e-test.py  (Python, 1500 lines)    │
    │  Step 1: hardware check                            │
    │  Step 2: deploy + test (calls e2e-proxy-test.py)   │
    │  Step 3: offload                                   │
    └────────────────────┬──────────────────────────────┘
                         │ uses
                         ▼
    ┌────────────────────────────────────────────────────┐
    │  model-deploy/e2e-proxy-test.py  (Python)           │
    │  ~25 test cases: OpenAI + Anthropic + error + proxy│
    └─────────────────────────────────────────────────────┘
```

---

## 4. CI Serial Execution Flow

```
[Phase 1: DETECT]
  curl http://localhost:9070/v1/models
  → If responds: capture served_model_name + systemd service name
  → If no response: mark "no production detected"

[Phase 2: OFFLOAD]
  systemctl --user stop <detected-service>
  Wait for port 9070 to free
  → If nothing detected, skip

[Phase 3: LOOP 6 PROFILES]
  For profile in [qwen35-9b, qwen35-9b-deepseek, qwen25-14b-1m,
                  qwopus, vllm-prod, qwen35b]:

    timeout 600s <profile>/e2e-test.sh
    │
    ├── PASS → record report, continue
    │
    └── FAIL/TIMEOUT → kill + nvidia-smi --gpu-reset → record FAIL → continue

    After each: nvidia-smi --gpu-reset (clean GPU state)

[Phase 4: RESTORE]
  If production was detected in Phase 1:
    systemctl --user start <detected-service>
    Wait for port 9070 to respond
  → If nothing detected, skip

[Exit]
  Any FAIL → CI job fails (exit 1)
  All PASS → CI job passes (exit 0)
  Reports uploaded as CI artifacts
```

---

## 5. Key Changes Summary

| Aspect | Before | After |
|--------|--------|-------|
| **CI GPU job** | Smoke test only (proxy vs existing backend) | Full serial deployment cycle |
| **Models tested** | 1 (vllm-prod, already running) | 6 (each deployed fresh) |
| **Test coverage** | Basic proxy check (test_smoke.py) | Full proxy suite (e2e-proxy-test.py, ~25 cases) |
| **Profiles** | nvfp4 + 7 profiles in config | 6 profiles (nvfp4 + vllm-next excluded) |
| **GPU management** | None (assumes backend running) | GPU reset between each model |
| **Production safety** | None | Auto-detect and restore |
| **Timeout** | None per model | 10 min hard ceiling per model |
| **qwopus proxy** | disabled | enabled |
| **Orchestrator** | run_all_models() skips on port conflict | run-e2e-all.sh drives serial cycle |
| **Reports** | JSON to /tmp | Per-profile markdown + CI artifacts |
