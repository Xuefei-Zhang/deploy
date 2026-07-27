# Loop State — Deploy Project

Last run: 2026-07-27T03:30:00Z (infrastructure repair session)

## Triage Summary

| Issue | Title | Bucket | Priority | Status |
|-------|-------|--------|----------|--------|
| #11 | [线A] 诊断本机 Claude Code streaming 断流根因 | **Fix** | High | ✅ Fixed — anthropic/ prefix + extract_system hook, branch `fix/issue-11-streaming-break` |
| #12 | [线A] 修复本机 Claude Code streaming 断流 | **Fix** | Medium | ✅ Resolved by #11 |
| #13 | [线B] Code review 现有 e2e-streaming 测试代码 | **Quarantine** | Low | Needs human judgment |
| #17 | [线B] CI 集成 — 链路测试拦截 | **Quarantine** | Medium | Needs design decisions |
| #18 | feat: service watchdog | **Escalate** | High | Needs architecture discussion |
| #19 | feat: consolidate TUI topology+status | **Escalate** | Medium | Needs design discussion |

**Counts**: 2 Fix (done) / 2 Quarantine / 2 Escalate / 0 Noise

## High Priority (loop is acting or waiting on human)

- [ ] #11 — Diagnose streaming break root cause
  Status: Escalated — requires hands-on debugging (SSE tracing, LiteLLM log inspection)
  Last action: Triage comment posted 2026-07-24

- [ ] #18 — Service Watchdog: auto-recovery, TUI topology reset/offload, model offload
  Status: Escalated — major feature, needs architecture decisions
  Last action: Triage comment posted 2026-07-24

- [ ] #19 — TUI consolidation: merge topology as default view + deploy progress overlay
  Status: Escalated — significant UI feature, needs design discussion
  Last action: Triage comment posted 2026-07-24

## Quarantine (re-review next run)

- [ ] #12 — Fix streaming break: blocked on #11 diagnosis
- [ ] #13 — Code review e2e-streaming: needs human judgment
- [ ] #17 — CI integration: needs design decisions, depends on #13

## Watch List

- Proxy config stability: `anthropic/` prefix deployed, monitor for regressions (Issue #11)
- systemd services: vllm-fp8 enabled as boot default (switched from qwopus)
- CI/CD infrastructure: Runner connected with correct labels, gh auth using Fine-grained PAT
- Scheduled CI: chain-test.yml and e2e-test.yml failing on schedule (services down at 06:00 UTC)
- Workflow schedule conflict: 3 workflows fire at same time (06:00 UTC)

## Recent Noise (ignored this run)

—

## Context

- **Project**: Local LLM inference infrastructure (single machine)
- **Topology**: Claude Code → LiteLLM proxy (15721) → vLLM backend (9070) → GPU
- **Models**: Qwen3.6-27B-FP8 (primary), Qwopus3.6-27B-v2-FP8, Qwen3.6-35B-A3B-GGUF
- **Agent**: Grok (local)
- **Deployment**: Both services running and healthy
- **GitHub Auth**: Fine-grained PAT (Contents R+W, Actions R+W, Issues R+W, PRs R+W)
- **Runner**: `/home/xuefeiz2/actions-runner/`, service `actions-runner-deploy`, labels: self-hosted, Linux, X64, gpu, deploy
- **Network**: WARP SOCKS5 (40000) → socks5-http-proxy (10801) → Internet
- **Issue #11 fix**: Branch `fix/issue-11-streaming-break`, 3 commits, no PR yet
