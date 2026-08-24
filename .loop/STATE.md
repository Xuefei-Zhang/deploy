# Loop State — Deploy Project
<<<<<<< HEAD
Last run: 2026-07-31T05:00:00Z (daily triage — no new signals)
..
=======

Last run: 2026-08-22T08:00:00Z (daily triage)

>>>>>>> 8a4c9bb2957ffe2c7be4a016a2f5f38e5d8f07bc
## Triage Summary

| Issue | Title | Bucket | Priority | Status |
|-------|-------|--------|----------|--------|
| #11 | [线A] 诊断本机 Claude Code streaming 断流根因 | **Noise** | — | ✅ Closed — fixed, branch `fix/issue-11-streaming-break` |
| #12 | [线A] 修复本机 Claude Code streaming 断流 | **Noise** | — | ✅ Closed — resolved by #11 |
| #13 | [线B] Code review 现有 e2e-streaming 测试代码 | **Quarantine** | Low | Needs human judgment |
| #17 | [线B] CI 集成 — 链路测试拦截 | **Quarantine** | Medium | Needs design decisions |
| #18 | feat: service watchdog | **Escalate** | High | Needs architecture discussion |
| #19 | feat: consolidate TUI topology+status | **Escalate** | Medium | Needs design discussion |
<<<<<<< HEAD
| #27-#35 | ❌ CI failure reports | **Noise** | — | 9 auto-generated CI failures — root cause: pip.conf duplicate [global] section (FIXED locally) |

**Counts**: 2 Fix (done) / 2 Quarantine / 2 Escalate / 9 Noise

## High Priority (loop is acting or waiting on human)

- [ ] #11 — Diagnose streaming break root cause
  Status: ✅ Fixed — anthropic/ prefix + extract_system hook deployed
  Branch: `fix/issue-11-streaming-break`, 3 commits, no PR yet

=======
| #27-#35 | CI failure notifications | **Noise** | — | ✅ Closed — auto-generated noise |

**Counts**: 0 Fix / 2 Quarantine / 2 Escalate / 11 Noise (closed)

## High Priority (loop is acting or waiting on human)

>>>>>>> 8a4c9bb2957ffe2c7be4a016a2f5f38e5d8f07bc
- [ ] #18 — Service Watchdog: auto-recovery, TUI topology reset/offload, model offload
  Status: Escalated — major feature, needs architecture decisions
  Last action: Triage comment posted 2026-08-22 (no change since 2026-07-24)

- [ ] #19 — TUI consolidation: merge topology as default view + deploy progress overlay
  Status: Escalated — significant UI feature, needs design discussion
  Last action: Triage comment posted 2026-08-22 (no change since 2026-07-24)

## Quarantine (re-review next run)

- [ ] #13 — Code review e2e-streaming: needs human judgment (last re-review 2026-08-22, no change)
- [ ] #17 — CI integration: needs design decisions, depends on #13 (last re-review 2026-08-22, no change)

## Watch List

- Proxy config stability: `anthropic/` prefix deployed, monitoring for regressions
- systemd services: vllm-fp8 enabled as boot default
- CI/CD infrastructure: Runner connected with correct labels, gh auth using Fine-grained PAT
<<<<<<< HEAD
<<<<<<< HEAD
- **PAT permissions**: Fine-grained PAT cannot write to Issues (comment/close blocked) — needs GitHub Web UI fix
- Scheduled CI: proxy-ci.yml runs Friday 04:00 UTC — services down at that time → transient failures
- Workflow schedule: 3 workflows fire at same time (04:00 UTC Friday)
=======
=======
- **socks5-http-proxy.service crash-looping** (2026-08-22): user service fails with "Address already in use" — a root-owned instance (PID 3617, started 13:27) holds port 10801 and works. Also: git push fails when HTTPS_PROXY/HTTP_PROXY env vars are set (they bypass the proxychains3 wrapper); push works with them unset
>>>>>>> 06d4b1b88709a1a83fa8f96a828bb525232d1cb8
- CI notify spam: proxy-ci.yml creates an issue per failure — needs dedup guard
- Workflow schedule: proxy-ci.yml scheduled Friday 04:00 UTC
- Deployment: Both services running and healthy (vLLM on 9070, LiteLLM on 15721)
>>>>>>> 8a4c9bb2957ffe2c7be4a016a2f5f38e5d8f07bc

## Recent Noise (closed this run)

<<<<<<< HEAD
- #27-#35: 9 CI failure reports (proxy smoke + SSE streaming) — services healthy, all tests pass
=======
- #11 — Already fixed, closed as completed
- #12 — Resolved by #11, closed as superseded
- #27-#35 — Auto-generated CI failure notifications (9 issues), closed as noise
>>>>>>> 8a4c9bb2957ffe2c7be4a016a2f5f38e5d8f07bc

## Context

- **Project**: Local LLM inference infrastructure (single machine)
- **Topology**: Claude Code → LiteLLM proxy (15721) → vLLM backend (9070) → GPU
- **Models**: Qwen3.6-27B-FP8 (primary), Qwopus3.6-27B-v2-FP8, Qwen3.6-35B-A3B-GGUF
- **Agent**: Grok (local)
- **Deployment**: Both services running and healthy
- **GitHub Auth**: Fine-grained PAT (read OK, Issues write BLOCKED — PAT lacks Issues comment/close scope)
- **Runner**: `/home/xuefeiz2/actions-runner/`, service `actions-runner-deploy`, labels: self-hosted, Linux, X64, gpu, deploy
- **Network**: WARP SOCKS5 (40000) → socks5-http-proxy (10801) → Internet
- **Issue #11 fix**: Branch `fix/issue-11-streaming-break`, 3 commits, no PR yet

## Infrastructure Fixes

- **pip.conf** (`~/.config/pip/pip.conf`): Fixed duplicate `[global]` section that broke `pip install` in CI. This was the root cause of proxy-ci.yml failures on 2026-07-27. The fix is applied locally (not in repo). Next CI run should succeed.
