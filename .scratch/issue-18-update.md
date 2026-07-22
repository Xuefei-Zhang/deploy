# Issue 18 — Updated Body (pending gh push)

> **Title**: feat: service watchdog — auto-recovery, TUI topology reset/offload, and model offload

---

## Problem

Two related incidents exposed the same gap: **no watchdog or recovery mechanism** for the deploy topology.

### Incident 1: OOM kills vLLM
An Agent was running a Rust-based analysis that consumed too much system memory. The OOM killer terminated the vLLM process on port 9070. No one noticed until Claude Code started failing with connection errors.

### Incident 2: Proxy dies during config changes
During a proxy config update (the `anthropic/` → `openai/` prefix revert), the proxy was killed on port 15721 and never restarted. All subsequent API calls failed with `reqwest error stream: error sending request`. The TUI showed nothing because there was no monitoring loop.

---

## Proposed Solution

### Part 1: Watchdog — Auto-detect and Auto-recover

**Monitoring Scope:**
```
Claude Code → LiteLLM proxy (15721) → vLLM backend (9070) → GPU
```

- **vLLM backend** (port 9070): process alive, /metrics responding, GPU memory normal
- **LiteLLM proxy** (port 15721): process alive, /health responding, routing verified
- **Optional: GPU health**: nvidia-smi accessible, no Xid errors

**Detection:**
- Periodic health checks (configurable interval, default ~30s)
- Check methods: `fuser PORT/tcp` + HTTP probe to health endpoint
- Routing verification: send a real chat/completions request (not just /health)

**Recovery Actions:**
1. **Determine cause**: Was it user-initiated (via TUI or CLI) or unexpected?
   - Track a "desired state" flag (e.g., `/tmp/.deploy-desired-state` with "running"/"stopped")
   - If user stopped it via TUI → set flag to "stopped" → watchdog skips restart
   - If process is gone AND flag says "running" → unexpected outage → trigger recovery
2. **Attempt auto-restart** with backoff (max 3 attempts, 30s delay)
3. **Notify on failure**: TUI alert + optional webhook, log to persistent file

---

### Part 2: TUI Interactive Topology — Reset / Offload per Node

When the user sees a degraded node in the topology view, they should be able to interact with it directly:

**Interaction flow:**
1. User navigates to a topology node (e.g., LiteLLM, vLLM, GPU)
2. Press Enter → popup menu with available actions
3. Actions depend on the node type:

| Node | Actions |
|------|---------|
| **LiteLLM proxy** | Reset (restart with current config), Close (stop process), Disable (mark as inactive) |
| **vLLM backend** | Reset (restart), Offload (unload model from GPU), Close (stop process) |
| **GPU** | Reset (nvidia-smi reset), Info (show memory/utilization) |
| **Agent** | Info (show PID/status), Disable (mark as inactive) |

**Key actions:**
- **Reset**: Stop the service, clear the port, restart with current config, verify health
- **Offload**: Gracefully unload the model from GPU memory (vLLM-specific — free GPU VRAM)
- **Close/Disable**: Stop the process without restarting

This works for both manual intervention and post-watchdog scenarios (e.g., watchdog tried to restart 3 times and failed → user opens TUI and manually resets).

---

### Part 3: Model Offload Mechanism

The model loading/unloading process should support a proper offload mechanism:

- When a model is offloaded, GPU memory should be freed (not just process killed)
- Offload should be tracked in the desired-state system (so watchdog knows not to restart)
- TUI should show "offloaded" as a distinct state from "stopped" or "crashed"
- After offload, the user can load a different model without manual port cleanup

**Offload flow:**
1. Graceful stop (send stop signal to vLLM)
2. Wait for GPU memory to release
3. Clear port 9070
4. Update desired-state flag to "offloaded"
5. TUI reflects the offloaded state

---

## Integration Points

- **TUI**: Topology view shows node health + available actions per node
- **TUI Reset button**: Manual "Restart all" that resets the full stack
- **systemd**: Consider `Restart=on-failure` for vLLM service as a baseline
- **Watchdog daemon**: Independent of TUI (runs even when TUI is not open)

## Design Options (TBD)

- Standalone daemon vs. TUI-integrated loop
- Notification channels: TUI-only vs. Telegram/Discord webhook
- How aggressive should auto-restart be? (max restarts per hour to avoid loops)

## Acceptance Criteria

- [ ] Watchdog detects vLLM down within 60s of OOM kill and auto-restarts
- [ ] Watchdog detects proxy down and auto-restarts
- [ ] User-initiated stops are respected (no unwanted restarts)
- [ ] TUI topology view allows selecting a node and performing reset/offload/close
- [ ] Model offload frees GPU memory and updates desired-state
- [ ] Failed restarts produce a clear error log
- [ ] "Restart all" button resets the full stack (vLLM → proxy → verify routing)
