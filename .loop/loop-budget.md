# Deploy · Loop Budget

## Limits

- daily:     $2.00
- per_run:   $0.50
- monthly:   $50.00

## Kill Switch

- 达到 daily cap → 暂停调度，人工审批
- 连续 3 次超 per_run → 暂停 24h
- 月终 cap → 审计 → 可续或停

## Tracking

- 运行起止处检查预算
- 追加到 loop-run-log.md cost 字段

## Cost Profile

| Scenario | Tokens/run | Notes |
|----------|-----------|-------|
| No-op (no new issues) | ~5k | Just read state, nothing to report |
| Full triage (L1) | ~50k | Read Issues + PRs + write STATE.md + comments |
| Assisted fix (L2) | ~200k | Worktree + implementer + verifier |

## Notes

- L1 阶段每 50k tokens/天，月度约 1.5M tokens
- GitHub API 调用（gh CLI）不计入 token 预算
- 实际成本取决于 Issue 数量和复杂度
