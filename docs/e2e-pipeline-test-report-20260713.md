# E2E Serial Deployment Pipeline — Test Report

- **Run Date**: 2026-07-13
- **Start Time**: 16:24:53 CST
- **End Time**: 16:35:44 CST
- **Runtime**: ~11 minutes
- **GPU**: NVIDIA RTX PRO 6000 Blackwell (96GB VRAM)
- **Orchestrator**: `model-deploy/run-e2e-all.sh`
- **Fail-fast**: Enabled — pipeline halted on first failure
- **Result**: ❌ FAIL — pipeline stopped at profile 2 of 6

---

## Pipeline Summary

| Phase | Description | Duration | Result |
|-------|-------------|----------|--------|
| Phase 1 | Detect production model | <1s | ✅ Detected `Qwen3.6-27B-FP8` via systemd `vllm-fp8` |
| Phase 2 | Offload production | ~6s | ✅ Stopped `vllm-fp8`, GPU reset, port freed |
| Phase 3 | Profile loop (1 of 6 passed) | ~9 min | ❌ Failed at qwen35-9b-deepseek-prod |
| Phase 4 | Restore production | ~1s | ✅ Restored `vllm-fp8`, verified port 9070 |

---

## Profile 1: qwen35-9b-prod — ✅ PASS

**Total duration**: 80.1s

### Step 1 — Hardware Check (5.3s)

| Check | Result | Detail |
|-------|--------|--------|
| GPU | ✅ | RTX PRO 6000, 97245/97887 MB free (req: 20480 MB) |
| Port 9070 | ✅ | Free |
| vllm | ✅ | Available |
| nvidia-smi | ✅ | Available |
| Model path | ✅ | `/home/xuefeiz2/models/Qwen3.5-9B` exists |

### Step 2 — E2E Test (65.7s)

| # | Test | Status | Duration | Response |
|---|------|--------|----------|----------|
| 1 | model-startup | ✅ | <1s | Ready after ~56s |
| 2 | basic-chat | ✅ | 4.9s | "hello" |
| 3 | multi-turn | ✅ | 2.0s | "Your name is Alice." |
| 4 | streaming | ✅ | 1.9s | "1, 2, 3, 4, 5." |
| 5 | tool-calling | ✅ | 0.9s | Tool calls returned |

### Step 3 — Offload (7.0s)

| Action | Result |
|--------|--------|
| Kill process | ✅ Process terminated |
| Port freed | ✅ Port 9070 free |

### Step 3b — Fail-safe restore

| Action | Duration |
|--------|----------|
| Restart `vllm-fp8` | 104s |
| Production ready on :9070 | ✅ |

---

## Profile 2: qwen35-9b-deepseek-prod — ❌ FAIL

**Total duration**: 313.7s

### Step 1 — Hardware Check (6.5s)

| Check | Result | Detail |
|-------|--------|--------|
| GPU | ✅ | RTX PRO 6000, 97245/97887 MB free |
| Port 9070 | ✅ | Free |
| vllm | ✅ | Available |
| nvidia-smi | ✅ | Available |
| Model path | ✅ | `/home/xuefeiz2/models/Qwen3.5-9B-DeepSeek-V4-Flash` exists |

### Step 2 — E2E Test (300.1s) — FAILED

| # | Test | Status | Detail |
|---|------|--------|--------|
| 1 | model-startup | ❌ | **Timeout after 300s** — model never became ready on port 9070 |

**Root cause**: vLLM failed to start due to a model config validation error. From the server log:

```
pydantic_core.ValidationError: 1 validation error for ModelConfig
  Value error, The text_config extracted from the model config does
  not have `num_attention_heads` attribute. This indicates a mismatch
  between the model config and vLLM's expectations.
  model: /home/xuefeiz2/models/Qwen3.5-9B-DeepSeek-V4-Flash
```

The model `Qwen3.5-9B-DeepSeek-V4-Flash` has an incompatible `config.json` — it is missing the `num_attention_heads` attribute that vLLM 0.21.0 expects. This is not an orchestrator or test framework issue; the model itself is incompatible with the vLLM version installed.

**No E2E tests were executed** — the model never started.

### Step 3 — Offload (5.0s)

| Action | Result |
|--------|--------|
| Kill process | ✅ Process terminated |
| Port freed | ✅ Port 9070 free |

### Fail-safe restore

| Action | Duration |
|--------|----------|
| Restart `vllm-fp8` | 142s |
| Production ready on :9070 | ✅ |

---

## Profiles 3-6: Not executed

Fail-fast triggered. Remaining profiles did not run:

- `qwen25-14b-1m-prod`
- `qwopus-prod`
- `vllm-prod`
- `qwen35b-prod`

---

## Performance Summary

### Wall-clock timing

| Phase | Start | End | Duration |
|-------|-------|-----|----------|
| Detect + Offload | 16:24:53 | 16:24:59 | ~6s |
| qwen35-9b-prod test | 16:24:59 | 16:28:05 | ~3m 6s |
| GPU reset + fail-safe restore | 16:28:05 | 16:28:37 (inferred) | ~32s (incl 104s restore overlap) |
| qwen35-9b-deepseek-prod test | 16:28:07 | 16:35:44 | ~7m 37s |
| Final restore | 16:35:44 | 16:35:44 | <1s |

### Per-profile breakdown

| Profile | Hardware | Deploy+Test | Offload | Fail-safe | Total |
|---------|----------|-------------|---------|-----------|-------|
| qwen35-9b-prod | 5.3s | 65.7s | 7.0s | 104s (restore) | 80.1s (excl. fail-safe) |
| qwen35-9b-deepseek-prod | 6.5s | 300.1s | 5.0s | 142s (restore) | 313.7s (excl. fail-safe) |

### Key observations

- **qwen35-9b-prod startup**: ~56s to become ready. Tests themselves took <10s total.
- **qwen35-9b-deepseek-prod**: Never started — crashed during config validation with 0 useful test output.
- **Fail-safe restore**: 104s (first) and 142s (second) to restore production. These are dominated by systemd `vllm-fp8` startup time, which includes the full 27B-FP8 model loading.

---

## Issues Found

| # | Severity | Profile | Issue |
|---|----------|---------|-------|
| 1 | **Blocker** | qwen35-9b-deepseek-prod | Model config incompatible with vLLM 0.21.0 — missing `num_attention_heads`. Model cannot start. |
| 2 | Low | All profiles | `nvidia-smi --gpu-reset` fails with "Insufficient Permissions" (persistence mode). Fallback to `fuser -k` works but is noisier. |

## Recommendations

1. **Fix qwen35-9b-deepseek-prod model config** — the `config.json` in `/home/xuefeiz2/models/Qwen3.5-9B-DeepSeek-V4-Flash` needs `num_attention_heads` added, or the model needs to be re-exported with a compatible config. This is not something the orchestrator can work around.

2. **Fix GPU reset permissions** — either run the orchestrator as root, or configure persistence mode correctly. Currently falls back to `fuser -k` which works but leaves GPU state less clean.

3. **Skip proxy tests for profiles that don't have proxy configured** — qwen35-9b-prod has `proxy.enabled: false` in its YAML, so proxy tests were skipped. This is correct behavior per the decoupled proxy design.

---

## Artifacts

| File | Description |
|------|-------------|
| `/tmp/e2e-run-full.log` | Full orchestrator log (all output) |
| `/tmp/e2e-orchestrator.log` | Timestamped log file |
| `/tmp/e2e-reports/qwen35-9b-prod/report.json` | qwen35-9b-prod JSON report |
| `/tmp/e2e-reports/qwen35-9b-prod/report.md` | qwen35-9b-prod Markdown report |
| `/tmp/e2e-reports/qwen35-9b-deepseek-prod/report.json` | qwen35-9b-deepseek-prod JSON report |
| `/tmp/e2e-reports/qwen35-9b-deepseek-prod/report.md` | qwen35-9b-deepseek-prod Markdown report |
| `/tmp/e2e-test-vllm-9070.log` | vLLM server log (last model started) |
