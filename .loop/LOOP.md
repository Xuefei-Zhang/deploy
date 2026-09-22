# Loop Configuration — Deploy Project

## Architecture

```
┌──────────────────────────────────────────────────────────────┐
│  Cloud: GitHub Actions (.github/workflows/daily-triage.yml)  │
│  Schedule: cron 08:00 UTC weekdays + event triggers          │
│  Runs on: self-hosted runner (local machine)                 │
│                                                              │
│  1. scripts/loop-agent-run.sh (wrapper)                      │
│     → model readiness check (port 9070 + 15721)             │
│     → build prompt from triage.mds + STATE.md + signals     │
│     → spawn Agent (Grok primary, OMP fallback)              │
│     → Agent triages Issues/PRs into Fix/Quarantine/Escalate │
│     → Agent comments on Issues, updates STATE.md            │
│     → git commit + push results                             │
└──────────────┬───────────────────────────────────────────────┘
               │ git push results
               ▼
┌──────────────────────────────────────────────────────────────┐
│  Local: Harness (scripts/loop-harness.py)                    │
│  Schedule: systemd timer (every 6h weekdays)                 │
│  1. git pull → get latest state                              │
│  2. Model readiness check                                    │
│  3. Read task_list.md + STATE.md                             │
│  4. Spawn Agents with concurrency control (max 3)           │
│  5. Agents triage, comment, update state                     │
│  6. git commit + push results                                │
└──────────────────────────────────────────────────────────────┘
```

## Active Loops

| Component | Cadence | Status | File |
|-----------|---------|--------|------|
| Cloud Scheduler | 1d + events | Active | `.github/workflows/daily-triage.yml` |
| Self-Hosted Runner | — | Active | `~/.github-runner/deploy/` |
| Local Harness | 6h weekdays | Active | `scripts/loop-harness.py` |
| systemd Timer | 6h weekdays | Active | `~/.config/systemd/user/deploy-loop-harness.timer` |

## Level: L1 (Report-Only)

- **Cloud + Runner**: Model check → Agent triage → Fix/Quarantine/Escalate/Noise → comments
- **Local**: Reads tasks → spawns Agents (max 3 concurrent) → triages and comments → updates STATE.md
- **No code changes** — Agent only reports, classifies, and comments

## Classification

Four buckets per Loop Engineering convention:

| Bucket | Meaning | Follow-up |
|--------|---------|-----------|
| **Fix** | Can be resolved automatically | L2+: Agent implements |
| **Quarantine** | Uncertain — isolate and observe | Re-review next run |
| **Escalate** | Beyond Agent capability | `.loop/escalations.md` |
| **Noise** | Not actionable | Ignore |

## What This Loop Does NOT Do

- No code changes (L1 report-only)
- No auto-close or auto-assign
- No architectural decisions
- Never touches Frozen areas (NVFP4, DeepSeek, vLLM Next, vLLM Nightly)

## Human Gates

- All implementations require human approval
- High-risk changes (proxy config, systemd services) always need review
- Loop can suggest, never execute

## Escalation

- All escalations written to `.loop/escalations.md` (append-only)
- Async — never blocks waiting for user response
- Same issue fails 3 consecutive attempts → escalate, stop retrying

## Budget

- Max concurrent Agents: 3 (GPU/KV cache constraint)
- Agent timeout: 5 minutes per spawn
- Append each run to `loop-run-log.md`
- Kill switch: `loop-pause-all` label on any Issue
- Shadow triage (TypeSafe): after each run, `scripts/triage_judgments.py --shadow` judges pending issues via `api.typesafe.ai` (the loop's only external call) and appends typed answers to `.loop/triage-answers.jsonl`. Judgment-only — never comments, never writes STATE.md, silent no-op without a key, CI notifications (`proxy-ci` label) short-circuit to noise without an API call

## Agent

- **Primary**: Grok (`grok -p --always-approve`, headless)
- **Fallback**: OMP (`omp -p --auto-approve --no-session`)
- **Connectors**: `gh` CLI for GitHub Issues/PRs
- **State**: `.loop/STATE.md` (markdown, human-readable)

## Model Readiness

Before spawning Agents, the harness and wrapper both check:
1. Port 9070 (vLLM backend) — via `proxy-switch/core/health_check.py`
2. Port 15721 (LiteLLM proxy) — via `proxy-switch/core/health_check.py`

If either is down: automatic two-phase restore (stop/start vLLM → verify proxy → force-restart LiteLLM).

## Upgrade Path

```
L1 (now): Cloud collects → Local spawns Agent → triage + comments
   ↓ after 1-2 weeks stable
L2: Agent auto-implements simple fixes (config, docs)
   ↓ after 30 days, escalation rate < 10%
L3: Unattended with safety gates + Maker/Checker split
```

## Files

| File | Purpose |
|------|---------|
| `.github/workflows/daily-triage.yml` | Cloud scheduler — self-hosted runner |
| `scripts/loop-agent-run.sh` | Agent wrapper — model check + prompt + spawn |
| `scripts/loop-harness.py` | Local executor — concurrency + spawn |
| `scripts/model-ready-check.sh` | Model readiness check + auto-restore |
| `.loop/STATE.md` | Persistent state |
| `.loop/loop-budget.md` | Budget constraints |
| `.loop/loop-run-log.md` | Run history (append-only) |
| `.loop/escalations.md` | Escalation log (append-only) |
| `.loop/skills/triage.mds` | Triage skill definition |
| `task_list.md` | Task queue (generated by Actions) |

## Links

- Pattern: [daily-triage](../../projects/loop-agentic/loop-engineering/patterns/daily-triage.md)
- Blueprint: [loop-engineering/blueprint.md](../../projects/loop-agentic/loop-engineering/blueprint.md)
- Primitives: [loop-engineering/docs/primitives.md](../../projects/loop-agentic/loop-engineering/docs/primitives.md)
