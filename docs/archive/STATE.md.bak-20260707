# Loop State — vLLM Deploy / NVFP4 Testing

Last run: 2026-07-07 (Day 1 — report-only)

## High Priority (loop is acting or waiting on human)

1. **NVFP4 Step 0 test not started** — Step test script (`vllm-next/nvfp4-step-test.py`) ready, but no test run executed yet. Blocked on: human decision to begin step-by-step testing. All 9 steps pending (Step 0 → Step 8).
2. **NVFP4 Step 6 (Marlin repack) — known crash point** — `nvfp4_marlin_process_scales` OOMs when weights need ~1.19GB extra. Previous attempts on Qwen3.6-27B-NVFP4 and Qwen3.6-35B-A3B-NVFP4 failed here. Documented in `vllm-next/nvfp4-step6-crash-analysis.md` and `nvfp4-step6-hang-deep-analysis.md`.
3. **GPU memory bottleneck** — ~26GB free / 96GB total. vllm-prod (Qwen-35B on port 9070) holds ~70GB. Larger models (27B+: ~22-54GB) cannot load concurrently.

## Watch List

- **vllm-prod** — running Qwen-35B-FP8 on port 9070. Do not touch (safety rule).
- **vllm-next** — custom build v0.23.1rc1.dev774. Two 9B models pass (Qwen3.5-9B, Qwen3.5-9B-DeepSeek-V4-Flash). Four larger models untested.
- **Untracked docs** — `docs/nvfp4-vllm-analysis.md`, `docs/fp8-baseline-report.md` added but not committed.
- **Untracked vllm-next files** — `TODO.md`, `docs/`, `nvfp4-step-test.py`, `test_models.py`, crash analysis docs.

## Recent Noise (ignored this run)

- `loop-run-log.md` still has template header, no prior runs logged (first run).
- `loop-budget.md` still says "YOUR_PROJECT" — placeholder not customized yet.

## Triage Summary

| Area | Status | Action Needed |
|------|--------|---------------|
| vLLM compile & deploy | ✅ Done | — |
| 9B model tests | ✅ Pass (2/2) | — |
| NVFP4 step tests | ⏳ Not started | Human: ready when you say go |
| 27B+ NVFP4 models | 🔴 OOM at Step 6 | Memory constraint or workaround needed |
| Documentation | 🟡 Untracked | Commit when ready |

---
Run log: 2026-07-07T00:00:00Z daily-triage report-only day-1
