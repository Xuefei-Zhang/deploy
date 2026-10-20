# Loop Escalations

> Append-only log of escalations from the Deploy Loop.
> Each entry records an issue the Agent could not handle automatically.

---

## 2026-07-24

### #11 — [线A] 诊断本机 Claude Code streaming 断流根因
**Priority**: High | **Status**: Blocked
**Reason**: Requires hands-on interactive debugging — SSE stream tracing, LiteLLM log inspection, loopback vs Tailscale path comparison. Cannot be automated.
**Next step**: Human runs `test-cloudcode-simulation.py` tool_use scenario, inspects SSE event sequence for `message_stop` completeness.

### #18 — feat: service watchdog
**Priority**: High | **Status**: Needs Discussion
**Reason**: Major feature with 3 parts (watchdog daemon, TUI interactive topology, model offload). Requires architectural decisions: standalone daemon vs TUI-integrated, notification channels, restart aggressiveness.
**Next step**: Architecture discussion, then split into smaller tickets.

### #19 — feat: consolidate TUI topology+status
**Priority**: Medium | **Status**: Needs Discussion
**Reason**: Significant UI feature with 2 parts (default view consolidation, deploy progress overlay). Requires design decision: full overlay vs simpler spinner approach.
**Next step**: UI mockup/design discussion before implementation.

## 2026-07-24T13:00:01Z
- **类型**: vLLM 自动恢复失败
- **详情**: 连续 3 次重启失败
- **处理**: 需要人工介入
- **GPU 内存**: 31772MB

## 2026-07-27T02:55:39Z
- **类型**: vLLM 自动恢复失败
- **详情**: 连续 3 次重启失败
- **处理**: 需要人工介入
- **GPU 内存**: 30660MB

## 2026-07-27T08:58:39Z
- **类型**: vLLM 自动恢复失败
- **详情**: 连续 3 次重启失败
- **处理**: 需要人工介入
- **GPU 内存**: 6MB

## 2026-07-27T09:05:55Z
- **类型**: vLLM 自动恢复失败
- **详情**: 连续 3 次重启失败
- **处理**: 需要人工介入
- **GPU 内存**: 6MB

---

## 2026-07-27T16:00:00Z — PAT Permissions Insufficient for Issue Operations

**Severity**: High
**Category**: Infrastructure / CI-CD
**Auto-detected**: Yes

### Problem
Fine-grained PAT `github_pat_11AF36NTI...` cannot perform write operations on GitHub Issues. All issue write operations return 403:
- `gh issue comment` → "Resource not accessible by personal access token (addComment)"
- `gh issue close` → "Resource not accessible by personal access token (closeIssue)"
- REST API `PATCH /repos/{owner}/{repo}/issues/{number}` → 403

Read operations work fine (view issues, list issues, repo API).

### Impact
- Loop triage cannot comment on or close issues
- CI failure issues (#27-#35) cannot be auto-closed
- Any future auto-generated issues will accumulate without cleanup

### Fix Required
1. Go to GitHub Web UI → Settings → Developer settings → Personal access tokens → Fine-grained tokens
2. Find the token `github_pat_11AF36NTI...` (named in hosts.yml)
3. Check "Issues" permission scope — ensure it includes **Read and Write** (not just Read)
4. Check repository access — ensure it covers "All repositories" or specifically includes "Xuefei-Zhang/deploy"
5. Save changes (no token regeneration needed if permissions are updated)

### Verification
After fix: `gh issue comment 27 --body "test" && gh issue close 27` should succeed.

### Related
- AGENTS.md documents PAT requirements: "Contents (R+W), Actions (R+W), Issues (R+W), Pull requests (R+W)"
- Previous regression: "GH Auth Silent Expiry" (2026-07-27) — switched from OAuth to Fine-grained PAT, but PAT permissions may not have been fully configured

## 2026-07-27T16:21:55Z
- **类型**: Agent 执行失败
- **详情**: Grok 和 OMP 均不可用或超时
- **处理**: 跳过本轮 triage
- **重试**: 下一轮自动重试

## 2026-07-28T02:13:31Z
- **类型**: vLLM 自动恢复失败
- **详情**: 连续 3 次重启失败
- **处理**: 需要人工介入
- **GPU 内存**: 8MB

## 2026-07-28T06:01:36Z
- **类型**: vLLM 自动恢复失败
- **详情**: 连续 3 次重启失败
- **处理**: 需要人工介入
- **GPU 内存**: 6MB

## 2026-08-08T07:39:03Z
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 记录 escalation，跳过
- **重试**: 下一轮自动重试

## 2026-08-13T02:39:08Z
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 记录 escalation，跳过
- **重试**: 下一轮自动重试

## 2026-08-27T02:24:38Z
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 记录 escalation，跳过
- **重试**: 下一轮自动重试

## 2026-08-31T12:05:50Z
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 记录 escalation，跳过
- **重试**: 下一轮自动重试

## 2026-09-04T12:52:35Z
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 记录 escalation，跳过
- **重试**: 下一轮自动重试

## 2026-09-24T14:58:51Z
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 记录 escalation，跳过
- **重试**: 下一轮自动重试

## 2026-10-10T08:03:12Z
- **类型**: vLLM 自动恢复失败
- **详情**: 连续 3 次重启失败
- **处理**: 需要人工介入
- **GPU 内存**: Failed to initialize NVML: Driver/library version mismatch
unknownMB

## 2026-10-12T01:43:42Z
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 记录 escalation，跳过
- **重试**: 下一轮自动重试

## 2026-10-13T23:45:29Z
- **类型**: vLLM 自动恢复失败
- **详情**: 连续 3 次重启失败
- **处理**: 需要人工介入
- **GPU 内存**: 34464MB

## 2026-10-15T02:24:25Z
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 记录 escalation，跳过
- **重试**: 下一轮自动重试

## 2026-10-15T02:34:49Z
- **类型**: vLLM 自动恢复失败
- **详情**: 连续 3 次重启失败
- **处理**: 需要人工介入
- **GPU 内存**: 23348MB

## 2026-10-16T01:50:46Z
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 记录 escalation，跳过
- **重试**: 下一轮自动重试

## 2026-10-19T01:42:11Z
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 记录 escalation，跳过
- **重试**: 下一轮自动重试
