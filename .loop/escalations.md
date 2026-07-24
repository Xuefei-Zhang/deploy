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
