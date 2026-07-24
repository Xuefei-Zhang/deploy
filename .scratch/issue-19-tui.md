# Issue #19: Consolidate TUI Topology+Status View and Add In-TUI Deploy Progress Overlay

**Created**: 2026-07-21
**Source**: https://github.com/Xuefei-Zhang/deploy/issues/19

---

## Problem

Two related TUI/display issues discovered after the topology view was added.

### Issue 1: Redundant status views — merge profile list into topology view

Currently the TUI has two views:
- **Main view** (always visible): profile list with `[+]`/`[-]` markers, engine, port, model
- **Topology view** (press S): shows the chain Agents → LiteLLM → vLLM with health indicators

The main view is redundant because the topology view already shows which services are running and their health. The user only cares about the topology status.

**Proposed change**: Replace the main profile list with the topology view as the default screen. Keep profile selection accessible (e.g., press `P` for profile list, or Enter to deploy with a mini-selector).

### Issue 2: Deploy output clutters the terminal — need an in-TUI progress overlay

When deploying a model via the TUI (press Enter), `curses.endwin()` is called and the deploy scripts run in the raw terminal. The output from `start-litellm.sh` and `litellm-register.sh` floods the screen with ~30+ lines of colored output, curl test results, endpoint lists, and LiteLLM logs. This leaves the terminal in a messy state and breaks the TUI experience.

**Key constraint: Do NOT add `--quiet` flags to scripts.** Those scripts are used independently and their output is useful. Instead, solve this at the TUI layer.

**Proposed approach**: Instead of `curses.endwin()`, keep the TUI alive and show a deploy progress overlay:

```
┌────────────────────────────────────────────────────────┐
│  Deploying: vllm-prod                                  │
│  [=================>            ]  60%                  │
│                                                          │
│  Status: Starting vLLM backend...                       │
│                                                          │
│  [1/4] ✓ Stopped qwopus-prod                            │
│  [2/4] ✓ Port 9070 cleared                              │
│  [3/4] ▶ Starting vLLM...                               │
│  [4/4] ○ Registering LiteLLM proxy                      │
└────────────────────────────────────────────────────────┘

  Press [Esc] to cancel
```

The deploy steps run in the background (subprocess with capture_output), and the TUI polls/updates the overlay as each step completes. On success, show a brief "Deploy complete" screen. On failure, show the error and relevant log lines.

**Alternative (simpler)**: If a full overlay is too much, at minimum:
1. Run deploy scripts with `capture_output=True` (suppress stdout/stderr)
2. Show a simple curses overlay with a spinner and step name
3. After deploy completes, show a result summary screen (success/failure + key output lines)
4. Only on failure, print the full output for debugging

---

## Current Code

| File | Relevant Section |
|------|-----------------|
| `model-deploy/deploy-tui.py` | `main()` loop, `deploy_selected()`, `render_topology()` |
| `proxy-switch/start-litellm.sh` | Colored output + endpoint listing |
| `deploy-lib/litellm-register.sh` | `register_litellm()`, `verify_routing()`, `start_litellm()` |

## Acceptance Criteria

- [ ] Main TUI screen shows topology view by default (no separate profile list)
- [ ] Profile selection/deploy is still accessible (key binding or sub-view)
- [ ] Deploy from TUI shows a clean progress overlay (no terminal flooding)
- [ ] Deploy scripts run with captured output; TUI decides what to display
- [ ] Success: brief confirmation; Failure: error + relevant log lines
- [ ] No terminal screen clutter after deploy completes
- [ ] Scripts are NOT modified with `--quiet` flags
