# ADR-0001: 3-Tier CI Tiering on GitHub Actions

Status: Accepted (2026-08-30)

## Context

- The repo had 5 GitHub Actions workflows — `demo-hello`, `daily-triage`,
  `proxy-ci`, `chain-test`, `e2e-test` — plus a local triage timer
  (`deploy-loop-harness.timer`).
- Three of the five workflows (`proxy-ci`, `chain-test`, `e2e-test`) all target
  the same single-GPU self-hosted runner (`[self-hosted, gpu, linux]`) and share
  the same Friday 04:00 UTC cron with no serialization between them. Operators
  could not remember what ran when.
- CI failures produced noise issues (#36–#39 on 2026-08-29: thinking-block test
  breakage and a dropped config attribute) because failure paths created GitHub
  issues unconditionally, with no way to gate that.
- The machine is a 7x24 single-GPU server: production vLLM serves on port 9070
  (alias `Qwen3.6-27B-FP8`) behind the LiteLLM proxy on 15721, and the GitHub
  Actions self-hosted runner is installed on this same box. There is no second
  GPU, so any invasive model test must offload the production model and stop
  serving on 9070 for the duration of the run.

## Decision

### D1 — GitHub Actions as the CI substrate (vs pure local systemd timers)

Chosen over a pure local timer setup:

- 7x24 server with the self-hosted runner on the box. GitHub queues jobs while
  the runner is offline and runs them when it comes online — built-in catch-up
  for missed runs, so no custom on-boot trigger is needed.
- Built-in run history, artifacts, and manual dispatch, associated with
  pushes/PRs.
- Issue creation on failure is gated by a repo variable `CI_NOTIFY`: variable
  present = create issue on failure; variable absent = off. This lets CI be
  rebuilt quietly first and noise gating turned on only once it is green.

Honest single-machine cost:

- The invasive tests (model-ci tier, D2) offload the production model and stop
  serving on port 9070 for the duration of the run. Acceptable only at the
  scheduled/manual tier — never on push.

### D2 — 3-tier trigger model

**Tier 1 — Default test, `ci.yml`** (every push/PR to main + manual dispatch).
NON-invasive; never swaps or stops models:

- `validate` job (cloud runner): drift gate
  `model-deploy/generate-artifacts.py --check`, YAML/Python syntax checks, and
  pure-unit tests (proxy-switch, deploy-lib, topology regression).
- `prod-chain` job (self-hosted): observes the LIVE production chain — LiteLLM
  proxy 15721 → vLLM 9070 — with smoke + SSE streaming integrity +
  `e2e_streaming`. If production is down it skips with a warning, not a
  failure.

**Tier 2 — Regular set, `model-ci.yml` schedule** (`0 4 * * *` UTC).
Invasive, serial: 2 profiles — `qwen38-fp8-prod` (the production default model)
+ `vllm-prod` (Qwen3.6-27B-FP8 weights).

**Tier 3 — Full matrix, `model-ci.yml` manual** (`workflow_dispatch`, input
`profiles=all`). Invasive, serial: all `ci_status=active` profiles plus all
`ci_status=watch` profiles. Watch failures are NON-blocking.

`ci_status` values on `model-deploy/models/*.yaml`:

- `active` (5) — run in the full matrix.
- `disabled` (2) — `qwen38-prod`, `sglang-qwen38-prod` (BF16): never run.
- `watch` (2) — `qwen35-9b-prod`, `qwen25-14b-1m-prod`: known unstable, may
  crash the host or hang the agent after deploy; run only in the full matrix,
  non-blocking.

## Consequences

- 5 workflow files → 2 (`ci.yml`, `model-ci.yml`):
  - `demo-hello` deleted (demo artifact).
  - `daily-triage` (GitHub side) deleted as a redundant zombie: its function
    (agent-based triage) continues LOCALLY via `deploy-loop-harness.timer`
    (weekdays 02/08/14/20:00, `Persistent=true`) driving
    `scripts/loop-harness.py`.
  - `proxy-ci` + `chain-test` + `e2e-test` absorbed: non-invasive checks into
    `ci.yml`, the invasive serial pipeline into `model-ci.yml`.
- A concurrency group serializes `model-ci` runs: one GPU, never overlap.
- Push/PR CI is guaranteed non-invasive: port 9070 serving is never stopped
  outside the scheduled (04:00 UTC) and manual tiers.
- No GitHub issues are created by CI until the `CI_NOTIFY` repo variable is set.
- The next scheduled (Tier 2) run after merge is 04:00 UTC.
