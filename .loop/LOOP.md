# Loop Configuration — Deploy Project

## Active Loops

| Pattern | Cadence | Status | Command |
|---------|---------|--------|---------|
| Daily Triage | 1d | L1 report-only | See below |

## Loop Prompt

```
/loop 1d Read GitHub Issues for Xuefei-Zhang/deploy, triage by priority, update .loop/STATE.md with findings, and comment on each open Issue with suggested next action. Do not implement — report only (L1).
```

## What This Loop Does

1. **Read** — `gh issue list` + `gh pr list` for Xuefei-Zhang/deploy
2. **Triage** — Classify each Issue by:
   - Priority: High / Medium / Low
   - Category: Bug / Feature / Refactor / Docs
   - Readiness: Ready to implement / Needs discussion / Blocked
3. **Write** — Update `.loop/STATE.md` with current state
4. **Comment** — Post a comment on each Issue with:
   - Triage classification
   - Suggested next action
   - Estimated effort

## What This Loop Does NOT Do

- No code changes (L1 report-only)
- No auto-close or auto-assign
- No architectural decisions

## Human Gates

- All implementations require human approval
- High-risk changes (proxy config, systemd services) always need review
- Loop can suggest, never execute

## Budget

- Max sub-agent spawns per run: 0 (L1)
- Max tokens/day: 100k
- Append each run to `loop-run-log.md`
- Kill switch: `loop-pause-all` label on any Issue

## Tool

- **Agent**: Grok (local, no network dependency for file operations)
- **Connectors**: `gh` CLI for GitHub Issues/PRs
- **State**: `.loop/STATE.md` (markdown, human-readable)

## Upgrade Path

```
L1 (now): Read Issues → Triage → STATE.md + comments
   ↓ after 1-2 weeks stable
L2: Auto-implement simple fixes (typos, config changes)
   ↓ after 30 days, escalation rate < 10%
L3: Unattended with safety gates
```

## Links

- Pattern: [daily-triage](../loop-engineering/patterns/daily-triage.md)
- Blueprint: [loop-engineering/blueprint.md](../loop-engineering/blueprint.md)
- Primitives: [loop-engineering/docs/primitives.md](../loop-engineering/docs/primitives.md)
