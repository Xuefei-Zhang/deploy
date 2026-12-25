# Deploy — Architecture Map

> First honest map of a repo refactored repeatedly by AI agents without human review.
> Every claim below was verified against the live machine and the code on **2026-08-31**.
> Things marked **[DEVIATION]** contradict the pre-refactor operating brief; they are
> reported, not fixed, by this document.

## 1. Topology

- **1 GPU** (NVIDIA Blackwell RTX PRO 6000, CUDA 13.2), a 7×24 server.
- **Port 9070 is exclusive** — one large model at a time. Every generated `start.sh`
  sources `common/port9070-guard.sh` and calls `guard_port9070 <id>`: it scans
  `ss -tlnp :9070` and hard-`exit 1` if any engine already binds the port. Switching
  models means stop-the-current-first.
- **Port 15721 always fronts 9070.** The LiteLLM proxy (user unit `cc-switch-proxy.service`)
  is the single public entry; agents never call 9070 directly.
- **One public serving alias: `Qwen3.6-27B-FP8`.** All agents request this alias, never a
  weight name. The proxy exposes `Qwen3.6-27B-FP8`, `claude-*`, and `*`.
- **Current production weights: `/home/xuefeiz2/models/Qwen3.8-27B-FP8`**, served under the
  alias `Qwen3.6-27B-FP8`, `max_model_len 262144` (verified from live `/v1/models` `root`
  field and the live process cmdline).

**How the serving process is actually supervised (factual, verified 2026-08-31):**
It IS under a systemd **user** unit. The active serving unit is **`vllm-fp8.service`**
→ `ExecStart=/bin/bash /home/xuefeiz2/deploy/vllm-prod/start.sh`, venv
`~/deploy/vllm-prod/.venv`, flags `TRITON_ATTN --gpu-memory-utilization 0.85
--max-model-len 262144`. This is the PID bound to :9070.

> **[DEVIATION 1]** The operating brief states production runs under
> `vllm-qwen38-fp8.service` → `qwen38-fp8-prod/start.sh`. That unit is **inactive/dead**
> right now. The live unit is `vllm-fp8.service` → `vllm-prod/start.sh`. Both serve the same
> weights + alias through the same venv, but via *different* `start.sh` files.

> **[DEVIATION 2 — latent]** The documented boot-default *restore* path targets the dead
> unit: `scripts/model-ready-check.sh` sets `DEFAULT_MODEL_CLI=qwen38_fp8` and
> `scripts/watchdog.sh` sets `DEFAULT_MODEL=qwen38_fp8`; the `qwen38_fp8` CLI wraps
> `systemctl --user start vllm-qwen38-fp8` — a different unit than the one currently live
> (`vllm-fp8`). A watchdog/`model-ready-check` restart would bring up the other unit.

## 2. Generated-artifact chain

`model-deploy/models/*.yaml`  —**(generate-artifacts.py + jinja2 templates)**→  5 files/profile

```
models/<id>.yaml (SOURCE OF TRUTH)
        │  model-deploy/generate-artifacts.py  +  templates/*.j2
        ├─► <folder>/start.sh                     (start.sh.j2)
        ├─► <folder>/services/<name>.service      (service.j2)
        ├─► <folder>/e2e-test.sh                  (e2e-test.sh.j2 → python3 e2e-test.py --profile <id>)
        ├─► model-deploy/e2e-test-config/<id>.yaml (e2e-test-config.j2)
        └─► proxy-switch/profiles/<id>.json       (proxy-profile.j2)
```

- **GENERATED (do-not-edit):** the five files above, for all 11 profiles in `models/`.
- **HAND-WRITTEN:** `models/*.yaml` (SoT); the 5 `templates/*.j2`; the per-folder CLI
  scripts (`<folder>/<cli_name>` e.g. `qwen38_fp8`, `vllm_fp8`); `e2e-test.py`,
  `run-e2e-all.sh`; the watchdog/guardian units (`vllm-prod/services/*.service`,
  `scripts/services/deploy-watchdog.service`); `proxy-switch/start-litellm.sh` and
  `litellm-proxy-config.template.yaml`; and the legacy `model-deploy/config.yaml`.

**Drift gate: `generate-artifacts.py --check`** — renders every artifact in memory, diffs
against disk, `exit 1` on any drift; plus a global gate rejecting sibling `pgrep_pattern`s
that substring-match another profile's cmdline. It is **already wired into CI**:
`proxy-ci.yml` job `validate` (ubuntu-latest) runs it.
- *Protects:* the 5 generated files stay in lock-step with `models/*.yaml`; cross-profile
  pgrep false-positives (the qwen38-BF16 vs qwen38-fp8 class).
- *Blind spots:* (a) does **not** cover `config.yaml` (not in `ARTIFACTS`) — its drift is
  invisible to the gate; (b) does not check hand-written files, nor the **installed**
  `~/.config/systemd/user/*.service` (repo `.service` can differ from what's installed —
  e.g. the live `vllm-fp8.service` Description differs from the repo copy); (c) the pgrep
  check uses an approximated cmdline, not a guarantee; (d) it compares disk-vs-render, so a
  co-edited YAML+artifact passes silently.
- **Current state: the gate is RED.** `vllm-prod/start.sh` has drifted — live serves
  `Qwen3.8-27B-FP8 / 0.85`, while `models/vllm-prod.yaml` would render
  `Qwen3.6-27B-FP8 / 0.70`. So `proxy-ci.yml`'s `validate` job fails today.

## 3. Module responsibilities + dependency / call graph

- **model-deploy/** — declarative SoT (`models/`), the generator, and the *deploy-test*
  engine `e2e-test.py` (1647 ln, 3 steps: hardware → deploy+test → offload, with
  fail-safe stop/restore of production) + serial orchestrator `run-e2e-all.sh`.
- **e2e_streaming/** (underscore package) — *live-chain* tests, `python3 -m e2e_streaming`;
  `config.py` defaults to PROXY 15721 / VLLM 9070 / key `sk-litellm-proxy`; groups
  `anthropic/openai/agents/scenarios/jcode`; assumes services already running.
  (Legacy `e2e-streaming/` **hyphen** dir is a dead 1-file stub — naming collision.)
- **model-deploy/e2e-proxy-test.py** (1159 ln) — proxy-layer full-chain suite (OpenAI +
  Anthropic + error handling + model mapping); **manual only, not in CI.**
- **proxy-switch/** — the LiteLLM proxy + its control plane: `core/generate-litellm-config.py`
  (rebuilds `litellm-proxy-config.yaml` from template + live `/v1/models`),
  `core/backend_detect.py`, `core/health_check.py` (`check_backend`/`check_proxy_health` —
  reused by watchdog + model-ready-check), `core/model_mapping.py` (alias resolution),
  `profiles/` (generated JSON, read by health_check/backend_detect), `start-litellm.sh`
  (starts `cc-switch-proxy.service`), `tests/` (pytest: unit + smoke + SSE).
- **scripts/** — loop harness (`loop-harness.py` = local executor: reads `task_list.md`,
  spawns agents, `MAX_CONCURRENT_AGENTS=3`; `loop-agent-run.sh` = GitHub-side triage runner)
  + `watchdog.sh` + `model-ready-check.sh`.
- **.github/workflows/** — `e2e-test.yml` (runs `run-e2e-all.sh`), `chain-test.yml`
  (`python3 -m e2e_streaming`), `proxy-ci.yml` (drift gate + pytest + smoke + SSE),
  `daily-triage.yml` (`loop-agent-run.sh`), `demo-hello.yml`. Runner labels (copy, don't
  guess): `[self-hosted, gpu, linux]` for GPU jobs; `[self-hosted, deploy]` for
  `daily-triage.yml`; `ubuntu-latest` for no-GPU jobs.

```
                         .github/workflows/*.yml   (CI triggers; labels above)
        ┌───────────────┬──────────────────┬──────────────────────┐
        ▼               ▼                  ▼                      ▼
  e2e-test.yml      chain-test.yml     proxy-ci.yml            daily-triage.yml
        │               │                │  │                     │
        ▼               ▼                ▼  ▼                     ▼
 run-e2e-all.sh   python3 -m        drift gate             loop-agent-run.sh
   (serial)      e2e_streaming      (gen --check)          (Grok/OMP agent)
        │             │           pytest + smoke             │
        ▼             │            + SSE                    ▼
 <profile>/        live chain      ▲ reads                 loop-harness.py
 e2e-test.sh       15721→9070      │        (also local deploy-loop-harness.timer)
        │                          │
        ▼                          │
 e2e-test.py  ──offload/restore──► model CLIs (qwen38_fp8, vllm_fp8 …)
        ▲                          │   │ systemctl --user stop/start
        │ reads                    │   │ + desired-state + register_litellm
 e2e-test-config/*.yaml            │   ▼
        ▲                          ▼  vLLM :9070 ──► GPU
        │  generate-artifacts.py    ▲
 models/*.yaml  ────────────────────┘ (start.sh via <name>.service)
        │  also renders proxy-switch/profiles/*.json
        ▼  consumed by
 proxy-switch/core/{health_check,backend_detect}.py
        │  + generate-litellm-config.py + start-litellm.sh
        ▼
 LiteLLM proxy :15721  (cc-switch-proxy.service)
        ▲
        │ ANTHROPIC_BASE_URL=http://127.0.0.1:15721  token sk-litellm-proxy
 agent clients (claude / omp / grok / any OpenAI- or Anthropic-SDK client)

 watchdog layer (safety net) ──► polls 9070 + 15721, calls the same model CLIs
```

## 4. The seams and overlaps (these are PROBLEMS, not features)

**(a) THREE config schemas**
1. `model-deploy/config.yaml` (legacy) — flat `profiles:`, kebab-case args. **Zombie:**
   the only reader is `model-deploy/test-and-rollback.sh`; nothing in the generator or
   e2e path reads it. Already **drifted** (vllm-prod `0.85/200000`) vs the SoT
   (`0.70/262144`). Docs (`qwen38-deployment-analysis.md`) say it "应逐步淘汰".
2. `model-deploy/models/*.yaml` — the **source of truth**, read only by the generator.
3. `model-deploy/e2e-test-config/*.yaml` — **generated**, read by `e2e-test.py`.

**(b) THREE e2e engines** (plus a 4th surface: `proxy-switch/tests/` pytest)
1. `e2e-test.py` (~1647 ln) — per-model **deploy** test; deploys the model itself,
   offloads prod, fail-safe restores; driven per-profile by the generated
   `e2e-test.sh`, orchestrated by `run-e2e-all.sh`; CI `e2e-test.yml`.
2. `e2e_streaming/` — **live-chain** tests; assumes services are up;
   `python3 -m e2e_streaming`; CI `chain-test.yml`.
3. `e2e-proxy-test.py` (~1159 ln) — proxy-layer suite; **not wired into any CI
   workflow** (verified: zero references under `.github/`); manual only.

**(c) Offload/restore logic duplicated in ~3 places (plus fragments)**
1. `e2e-test.py`: `stop_production` / `restore_production` / `run_step3_offload`.
2. `run-e2e-all.sh`: `detect_production` / `offload_production` / `restore_production` / `gpu_reset`.
3. `scripts/model-ready-check.sh`: two-phase restore via `$DEFAULT_MODEL_CLI stop|start`.
   Fragments also in `scripts/watchdog.sh` (`restart_vllm`/`restart_proxy`/`offload_model`)
   and `vllm-prod/restore.sh`. All three ultimately call the **model CLIs**, the shared
   atomic stop/start primitive (systemctl + desired-state + register_litellm).

**(d) Extra overlaps:** two `e2e-streaming` dirs (hyphen = dead, underscore = real);
two loop mechanisms doing the same "triage → spawn agent" idea — local
`deploy-loop-harness.timer/service` (`loop-harness.py`, currently in **failed** state)
vs GitHub `daily-triage.yml` (`loop-agent-run.sh`) — different scripts, different runners.

## 5. Runtime chain

```
agent client  ──►  LiteLLM proxy :15721  ──►  vLLM :9070  ──►  GPU
(claude/omp/          (cc-switch-proxy         (vllm-fp8.service
 grok; ANTHROPIC_      .service)                → vllm-prod/start.sh,
  BASE_URL=127.0.0.1:                         venv ~/deploy/vllm-prod/.venv)
  15721, token
  sk-litellm-proxy)
```
LiteLLM routes the alias `Qwen3.6-27B-FP8` (and `*`/`claude-*`) to backend 9070; its
config is regenerated from `litellm-proxy-config.template.yaml` + live `/v1/models`.

**Watchdog layer (safety net) — actual units and what each watches:**
- **`deploy-watchdog.service`** (user) → `scripts/watchdog.sh`: 30 s poll of `:9070`
  (`check_backend`) + `:15721` (`check_proxy`); **self-learns** the running model from the
  live cmdline/`root`; auto stop+start via the model CLI and regenerates the litellm config
  on proxy restart; respects `desired-state` (won't fight an e2e offload); 300 s boot grace;
  after 3 failed restarts writes `.loop/escalations.md`.
- **`gpu-watchdog.service`** (system) → `/usr/local/bin/gpu-watchdog.sh`: `nvidia-smi`
  health every 5 min; PCI rescan after 3 consecutive failures.
- **`guardian.service`** (a **system** unit is installed and enabled; a user unit is also
  present) → `~/guardian/guardian.py` (repo copy `vllm-prod/services/guardian.py`): GPU /
  vLLM / system health monitor, `Restart=always`.
- (Not a safety net: `deploy-loop-harness.timer`, weekdays 6 h, drives the loop; **failed**.)

## 6. 已知问题清单（独立立项，本次不改）

These are deliberately **NOT** addressed by the CI refactor — each needs its own project.

1. **Three config schemas** (see 4a) — `config.yaml` is an un-gated zombie.
2. **Three e2e engines** (+ `proxy-switch/tests` = 4 surfaces) (see 4b) — overlapping
   scope; `e2e-proxy-test.py` is orphaned from CI.
3. **Triplicated offload/restore** (see 4c) — divergent semantics (systemd vs CLI vs
   force-kill), each with its own port-wait/GPU-reset behavior.
4. **`config.yaml` drift, concrete values** — `vllm-prod`: `gpu-memory-utilization`
   **0.85** (config.yaml) vs **0.70** (models/vllm-prod.yaml); `max-model-len`
   **200000** (config.yaml) vs **262144** (models/vllm-prod.yaml). Related: the live
   `vllm-prod/start.sh` is `0.85/262144` while the SoT renders `0.70/262144` — this is what
   makes the drift gate red today.
5. **`e2e-test.py` monolith** — single 1647-line file mixing config parse, deploy, test,
   offload/restore, and 3 report formats.
6. **Thinking-block test fragility** — Qwen3.8 emits reasoning blocks that consume the
   `max_tokens` budget; tiny-budget tests (`max_tokens` 500/200/100 in `models/*.yaml`)
   broke on **2026-08-29** (fixed ad hoc in commit `6b582f6`, "handle thinking blocks in
   smoke/SSE tests after Qwen3.8 upgrade"). No structural fix (e.g. reserving a
   reasoning-token budget or parsing `reasoning` separately).
7. **CI issue-creation noise** — `proxy-ci.yml` `smoke-test` and `streaming-sse` jobs file a
   GitHub issue on *every* failure via `actions/github-script`; `e2e-test.yml`'s
   "Notify on failure" step only echoes to the log. Repeated failures → issue spam.
