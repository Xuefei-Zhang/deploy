# Loop State — Deploy Project

Last run: never

## High Priority (loop is acting or waiting on human)

- [ ] #18 — Service Watchdog: auto-recovery, TUI topology reset/offload, model offload
  Status: Open, ready for implementation
  Last action: Issue created with full spec
  Human decision: Awaiting first triage run

- [ ] #19 — TUI consolidation: merge topology as default view + deploy progress overlay
  Status: Open, needs design discussion
  Last action: Issue created
  Human decision: Awaiting first triage run

## Watch List

- Proxy config stability: `openai/` prefix restored, monitor for regressions
- systemd services: vllm-fp8 enabled as boot default (switched from qwopus)

## Recent Noise (ignored this run)

—

## Context

- **Project**: Local LLM inference infrastructure (single machine)
- **Topology**: Claude Code → LiteLLM proxy (15721) → vLLM backend (9070) → GPU
- **Models**: Qwen3.6-27B-FP8 (primary), Qwopus3.6-27B-v2-FP8, Qwen3.6-35B-A3B-GGUF
- **Agent**: Grok (local)

---
Run log: —
