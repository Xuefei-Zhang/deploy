# Deploy Refactor Report — 2026-07-07

Branch `refactor/deploy-2026` (worktree `/home/xuefeiz2/deploy-refactor`).
The production checkout `/home/xuefeiz2/deploy` was **not touched** — all changes
live in the worktree, ready for review/merge. Production backend (vLLM PID 30981
on :9070, LiteLLM on :15721) was verified intact before and after every step.

## What was done (5 commits on top of the SGLang WIP import)

### Phase 0 — stop the bleeding (no behavior change)
- **`generate-artifacts.py`** hardened: `DEPLOY_ROOT` now derived from script
  location (worktree-safe, can no longer write into the production dir);
  added `--check` (drift gate, exit 1 on drift) and `--no-restart` (skip the
  LiteLLM restart side-effect).
- **pgrep false-positives fixed** — the root bug class: a short pattern like
  `models/Qwen3.8-27B` is a *substring* of the FP8 sibling's cmdline, so
  `deploy status`/TUI showed two models "running" at once. All 4 affected
  profiles now use **engine-anchored + trailing-boundary** patterns
  (`vllm serve /path/Model ` / `sglang serve --model-path /path/Model `).
- **`sglang_qwen38` CLI bug** — its symlink pointed at a bare `serve` start
  script (no start/stop/status), so the watchdog could not manage it. A proper
  management wrapper was added (mirrors the other CLIs). *(Symlink retarget is
  a user-space step — see "User decisions".)*
- **Docs de-lied**: AGENTS.md `FLEX_ATTENTION` claim corrected to the actual
  `TRITON_ATTN`/flashinfer reality; CLI table completed (12 entries);
  directory structure refreshed; `models/*.yaml` declared the source of truth.
  proxy-switch/CLAUDE.md rewritten to match reality.
- **Junk removed**: 6 stale root loop-*.md files archived to docs/archive/,
  claude.md (byte-identical AGENTS.md dup), .aider.chat.history.md, and two
  junk dirs deleted.

### Phase 1 — single source of truth
- **4 missing `models/*.yaml`** recovered from their start.sh (serve args
  verified identical): qwen38-fp8, sglang-qwen38-fp8, qwen35-9b, qwen25-14b-1m.
  All 9 profiles now generate byte-identical artifacts.
- **pgrep-collision gate** in the generator: rejects any pattern that is a
  substring of a *sibling* profile's cmdline. Runs on every invocation and in
  CI (`--check`). Verified it flags the old buggy pattern and passes the fixed
  ones. This is the structural guarantee the false-positive class stays dead.
- **NEW-MODEL-GUIDE** documents the engine-anchoring rule with per-engine
  examples.

### Phase 2 — shared runtime lib (`deploy-lib/deploylib`)
Stdlib-only (PyYAML for models), unit-tested, CI-gated:
- **process.py** — the /proc scan (read_proc_cmdlines/find_pid/process_running),
  promoted from the TUI. Pattern lives in Python memory, never in any process
  argv → no pgrep self-match, no sibling-prefix false-positive.
- **state.py** — Python port of common/desired-state.sh.
- **models.py** — model registry **derived** from models/*.yaml
  (load_models/known_cli_names/detect_cli_name); the watchdog's hardcoded
  KNOWN_MODELS becomes data.
Wired into both Python consumers (deploy CLI + TUI) with a graceful fallback.
**22 unit tests** (fake-/proc + yaml fixtures). Verified live: FP8→PID 30981,
BF16→None.

### Phase 3 — TUI split + regression tests
- **deploy-tui.py 1821 → 1496 lines.** The topology/health layer moved to
  **model-deploy/tui_topology.py** (curses-free, pure); the TUI re-exports the
  6 symbols it uses, body unchanged. ~150 lines of dead comments removed to
  docs/archive/.
- **test_tui_topology.py (9 tests)** — hermetic (no TTY/GPU/live proxy)
  regression tests for the AGENTS.md "all-green but broken" class:
  `routing_ok` is True only when a backend model is registered with the proxy;
  `chain_ok` = litellm-ok AND routing-ok AND vllm-ok, so a stale proxy serving
  the wrong model reports chain_ok=False even though /health + /v1/models are
  both 200. This is the **stale-proxy regression test** the refactor planned.

### Phase 4 — robustness (behavior-preserving)
- **`deploy start` port guard was dead** — `port_in_use` did `int in str`,
  raised TypeError, swallowed → always False. The unified CLI's port-9070 guard
  never fired (only the wrappers' own guard did). Fixed (`str(port)`).
  Verified: now detects the live occupier.
- **Non-interactive auto-kill removed** — on a busy port, `deploy start`
  previously called input() then could os.kill the occupier. In a non-TTY
  (script/agent/CI) that hangs or raises, and could SIGTERM the *production*
  model. Now: non-TTY ⇒ refuse + exit 1 + hint; interactive TTY behavior
  preserved. Verified against the live backend: nothing killed.
- **API key env override** — `DEPLOY_LITELLM_API_KEY` (default unchanged) so a
  rotation never needs 30+ edits. See "User decisions" for the full migration.

## Verification
- Full local suite: **89 passed** (22 deploylib + 9 topology + 35 proxy-switch
  + e2e configs). Drift gate: clean. CI proxy-ci.yml runs all cloud tests.
- Production verified intact at every step (port 9070 held only by PID 30981,
  Qwen3.8-27B-FP8, before and after).

## User decisions / follow-ups (intentionally NOT done unilaterally)
1. **Merge** `refactor/deploy-2026` into the main branch (needs your sign-off).
2. **Retarget the `sglang_qwen38` symlink** in `~/.local/bin` to the new
   management wrapper (user-space, post-merge).
3. **Migrate scripts/watchdog.sh** (a LIVE daemon, PID 2702) to deploylib for
   KNOWN_MODELS/desired-state — needs a coordinated daemon restart, a
   production action. The daemon's own detect_current_model() is already
   robust (finds the PID on :9070 and classifies the real cmdline), so this is
   deduplication, not a bug fix.
4. **API key migration** — the loopback proxy key `sk-litellm-proxy` is
   hardcoded in 30+ files including the LIVE proxy config, systemd service,
   and CI. Per AGENTS.md the proxy is loopback-only ("zero external network"),
   so rotation is low security value but high churn (restarts the live proxy).
   Env override is in place; full migration deferred to your call.
5. **Merge the 3 E2E orchestrators / 2 proxy watchdogs** (Phase 3b) — requires
   running the GPU pipeline to validate, a production-sensitive action.
6. **config.yaml generation** — the legacy `model-deploy/config.yaml`
   profile entries (short keys like `qwen35b`) could be generated from
   models/*.yaml, but the free-form `args:` block is display-only and the
   keys are a mixed naming scheme; deploylib.models now supersedes it as the
   detection source. Low priority.
