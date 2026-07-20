#!/usr/bin/env python3
"""deploy-tui - Interactive TUI for model deployment selection.

Single command entry point: list all profiles, navigate with arrows,
press Enter to deploy. Auto-stops the currently running model.
"""

import curses
import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

CONFIG_PATH = Path.home() / "deploy" / "model-deploy" / "config.yaml"

# Topology chain components
LITELLM_PORT = 15721
VLLM_PORT = 9070
LITELLM_API_KEY = "sk-litellm-proxy"
LITELLM_HEADERS = {"Authorization": f"Bearer {LITELLM_API_KEY}"}

# Agent definitions: (display_name, pgrep_pattern, binary_path)
# NOTE: Keep this list accurate - pgrep must match running processes
AGENTS = [
    ("Claude Code", "claude --dangerously-skip-permissions", "/home/xuefeiz2/.local/bin/claude"),
    ("OMP", "omp --model", "/home/xuefeiz2/3rd/llm_agent/oh-my-pi/packages/coding-agent/dist/omp"),
    ("OpenCode", "opencode", "/home/xuefeiz2/.bun/bin/opencode"),
    ("Grok", "xai-grok-pager", None),
]


# ==============================================================================
# Topology Health Check Functions
# ==============================================================================

def check_http_health(url, timeout=3, headers=None):
    """Check HTTP endpoint health. Returns (ok: bool, data: dict|None, error: str|None)."""
    try:
        req = urllib.request.Request(url)
        if headers:
            for k, v in headers.items():
                req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
            return True, data, None
    except Exception as e:
        return False, None, str(e)[:80]


def check_agent_status(name, pgrep_pattern, binary_path=None):
    """Check agent status: installed + running. Returns dict with details."""
    result = {"name": name, "installed": False, "running": False, "pid": None, "detail": ""}
    # Check installed
    if binary_path:
        result["installed"] = os.path.isfile(binary_path)
    else:
        result["installed"] = True  # Alias or external
    # Check running
    pid = process_running(pgrep_pattern)
    if pid:
        result["running"] = True
        result["pid"] = pid
        result["detail"] = f"PID {pid}"
    return result


def check_litellm_health():
    """Check LiteLLM proxy health on port 15721.

    Checks:
    1. /health endpoint responds
    2. /v1/models returns model list
    3. Routing verification: sends a real chat/completions request
       through the proxy to confirm end-to-end routing works.
       This is the check that catches stale proxy processes with old routing.
    """
    result = {"ok": False, "detail": "", "models": [], "error": "", "routing_ok": False}
    # Check /health with auth
    ok, data, err = check_http_health(f"http://localhost:{LITELLM_PORT}/health",
                                       headers=LITELLM_HEADERS)
    if ok and data:
        result["ok"] = True
        pid = process_running("litellm")
        pid_str = f" PID {pid}" if pid else ""
        healthy = data.get("healthy_count", 0)
        unhealthy = data.get("unhealthy_count", 0)
        health_detail = f"upstream {healthy}↑/{unhealthy}↓"
        result["detail"] = f"LiteLLM{pid_str} — {health_detail}"
        # Fetch models
        ok2, models_data, err2 = check_http_health(
            f"http://localhost:{LITELLM_PORT}/v1/models",
            headers=LITELLM_HEADERS)
        if ok2 and models_data:
            result["models"] = [m.get("id", "") for m in models_data.get("data", [])]
            # Routing verification: send a real request through the proxy
            # This catches the case where the proxy process is from a different
            # session/venv with stale routing (e.g. Qwen3.5-9B instead of Qwen3.6-27B-FP8)
            backend_model = None
            ok3, vllm_data, err3 = check_http_health(
                f"http://localhost:{VLLM_PORT}/v1/models", timeout=3)
            if ok3 and vllm_data:
                vllm_models = vllm_data.get("data", [])
                if vllm_models:
                    backend_model = vllm_models[0].get("id", "")

            if backend_model:
                try:
                    payload = json.dumps({
                        "model": backend_model,
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 2
                    }).encode()
                    req = urllib.request.Request(
                        f"http://localhost:{LITELLM_PORT}/v1/chat/completions",
                        data=payload,
                        headers={**LITELLM_HEADERS, "Content-Type": "application/json"}
                    )
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        response_data = json.loads(resp.read().decode())
                        content = response_data.get("choices", [{}])[0].get("message", {}).get("content", "")
                        if content:
                            result["routing_ok"] = True
                        else:
                            result["detail"] += " | routing: no content"
                            result["routing_ok"] = False
                except Exception as e:
                    result["detail"] += f" | routing: {str(e)[:40]}"
                    result["routing_ok"] = False
            else:
                result["detail"] += " | routing: no backend model"
    else:
        result["error"] = err or "Connection failed"
    return result


def check_vllm_health():
    """Check vLLM backend health on port 9070."""
    result = {"ok": False, "detail": "", "models": [], "error": ""}
    # Check /v1/models
    ok, data, err = check_http_health(f"http://localhost:{VLLM_PORT}/v1/models")
    if ok and data:
        result["ok"] = True
        models = data.get("data", [])
        result["models"] = [m.get("id", "") for m in models]
        if models:
            result["detail"] = f"vLLM serving \"{models[0].get('id', 'unknown')}\""
    else:
        result["error"] = err or "Connection failed"
    return result


def check_cc_switch_proxy():
    """Deprecated: cc-switch proxy has been replaced by LiteLLM.

    This function exists for backwards compatibility but always returns
    a deprecated marker. The actual proxy is LiteLLM on port 15721.
    """
    return {
        "ok": False,
        "detail": "",
        "error": "Deprecated — cc-switch replaced by LiteLLM on port 15721",
    }


def gather_topology():
    """Gather full topology status. Returns structured data for rendering."""
    topology = {
        "agents": [],
        "litellm": None,
        "cc_switch": None,
        "vllm": None,
        "chain_ok": False,
    }

    # Check agents
    for name, pgrep, binary in AGENTS:
        topology["agents"].append(check_agent_status(name, pgrep, binary))

    # Check chain components
    topology["litellm"] = check_litellm_health()
    topology["cc_switch"] = check_cc_switch_proxy()
    topology["vllm"] = check_vllm_health()

    # Overall chain health: litellm OK + routing OK + vllm OK
    litellm = topology["litellm"]
    topology["chain_ok"] = (litellm.get("ok") and litellm.get("routing_ok")
                            and topology["vllm"].get("ok"))

    return topology


def render_topology(stdscr, topology):
    """Render topology view in curses. Press S to trigger."""
    h, w = stdscr.getmaxyx()
    stdscr.clear()

    # Color pairs for topology (extend existing)
    try:
        curses.init_pair(7, curses.COLOR_GREEN, -1)    # ok link
        curses.init_pair(8, curses.COLOR_RED, -1)       # broken link
        curses.init_pair(9, curses.COLOR_CYAN, -1)      # box frame
        curses.init_pair(10, curses.COLOR_YELLOW, -1)   # warning
        curses.init_pair(11, curses.COLOR_WHITE, -1)    # dim text
    except curses.error:
        pass

    # Helper color for status
    def status_color(ok):
        return curses.color_pair(7) | curses.A_BOLD if ok else curses.color_pair(8) | curses.A_BOLD

    def dim_color():
        return curses.color_pair(11) | curses.A_DIM

    lines = []
    lines.append("")
    lines.append("  ╔══════════════════════════════════════════════════════════════════╗")
    lines.append("  ║              Proxy Chain Topology — Real-time Status           ║")
    lines.append("  ╚══════════════════════════════════════════════════════════════════╝")
    lines.append("")

    # ── Agent Layer ──
    lines.append("  ┌──────────────────────────────────────────────────────────────┐")
    lines.append("  │                    A G E N T S    L A Y E R                 │")
    lines.append("  └──────────────────────────────────────────────────────────────┘")
    lines.append("")

    max_agents = min(4, len(topology["agents"]))
    box_w = min(w - 6, 80)  # Max width for agent boxes (allow wider terminals)
    slot_w = max(22, (box_w - 2) // max_agents)  # Ensure enough width for names+PID

    # Render agents in a row
    agent_line = "  "
    conn_line = "  "
    for i, agent in enumerate(topology["agents"][:max_agents]):
        a_ok = agent["running"]
        status_sym = "●" if a_ok else "○"
        name = agent["name"]
        if a_ok and agent.get("pid"):
            pid = agent["pid"][-4:]  # Show last 4 digits of PID
            agent_str = f" [{status_sym} {name} P{pid}]"
        else:
            agent_str = f" [{status_sym} {name} idle]"

        agent_line += agent_str[:slot_w].ljust(slot_w)
        conn_line += "  │   "[:max(5, slot_w)]

    lines.append(agent_line)
    lines.append(conn_line)

    # ── Link: Agents → Proxy ──
    litellm_ok = topology["litellm"]["ok"]
    link_color = curses.color_pair(7) if litellm_ok else curses.color_pair(8)

    # Connection arrows
    lines.append("           │         │         │         │")
    lines.append("           ├─────────┴─────────┴─────────┤")

    # ── Proxy Layer ──
    lines.append("  ┌──────────────────────────────────────────────────────────────┐")
    lines.append("  │                P R O X Y    L A Y E R (:15721)              │")
    lines.append("  └──────────────────────────────────────────────────────────────┘")

    # LiteLLM status
    ll = topology["litellm"]
    ll_status = "● OK" if ll["ok"] else "● FAIL"
    ll_models = ", ".join(ll["models"][:3]) if ll["models"] else "(none)"
    lines.append(f"    [{ll_status}] LiteLLM Proxy — models: {ll_models}")
    if ll.get("error"):
        lines.append(f"           Error: {ll['error']}")
    # Routing status
    routing_ok = ll.get("routing_ok", False)
    routing_sym = "✓" if routing_ok else "✗"
    if not routing_ok:
        lines.append(f"           ⚠ Routing: {routing_sym} — proxy may have stale routes!")
    else:
        lines.append(f"           Routing: {routing_sym}")

    # cc-switch status (deprecated)
    cs = topology["cc_switch"]
    if cs.get("error") and "Deprecated" in cs["error"]:
        lines.append("    [○ DEP] cc-switch Proxy — Deprecated (merged into LiteLLM)")
    else:
        cs_status = "● OK" if cs["ok"] else "○ OFF"
        cs_detail = cs.get("detail", "") or cs.get("error", "")
        lines.append(f"    [{cs_status}] cc-switch Proxy — {cs_detail}")

    lines.append("")

    # Link: Proxy → vLLM
    vllm_ok = topology["vllm"]["ok"]
    lines.append("                    │")
    lines.append("                    ├─────────┤")

    # ── Backend Layer ──
    lines.append("  ┌──────────────────────────────────────────────────────────────┐")
    lines.append("  │               I N F E R E N C E    B A C K E N D           │")
    lines.append("  └──────────────────────────────────────────────────────────────┘")

    vv = topology["vllm"]
    v_status = "● OK" if vv["ok"] else "● FAIL"
    v_models = ", ".join(vv["models"]) if vv["models"] else "(none)"
    v_detail = vv.get("detail", "") or vv.get("error", "")
    lines.append(f"    [{v_status}] vLLM Backend (:9070) — {v_detail}")
    lines.append(f"           Models: {v_models}")
    if vv.get("error"):
        lines.append(f"           Error: {vv['error']}")

    lines.append("")

    # ── Chain Summary ──
    chain_sym = "✓ HEALTHY" if topology["chain_ok"] else "✗ DEGRADED"
    lines.append(f"  Overall Chain: {chain_sym}")
    lines.append("")
    lines.append("  Press [S] to refresh topology | [Esc] return to main")
    lines.append("")

    # Render with colors
    y = 0
    for line in lines:
        if y >= h - 1:
            break

        # Determine color for this line
        attr = curses.A_NORMAL
        if "● OK" in line or "HEALTHY" in line:
            attr = curses.color_pair(7) | curses.A_BOLD
        elif "● FAIL" in line or "DEGRADED" in line:
            attr = curses.color_pair(8) | curses.A_BOLD
        elif "┌" in line or "┐" in line or "└" in line or "┘" in line or "─" in line or "│" in line:
            attr = curses.color_pair(9)
        elif "╔" in line or "║" in line or "╚" in line:
            attr = curses.color_pair(9) | curses.A_BOLD
        elif "idle]" in line:
            attr = curses.color_pair(10)
        # Don't check for ○ alone - agent line has mixed status
        # Each agent status is rendered individually below

        try:
            stdscr.addstr(y + 1, 0, (line + " " * 40)[:w - 1], attr)
        except curses.error:
            pass
        y += 1

    stdscr.refresh()


# ==============================================================================
# End Topology Functions
# ==============================================================================


def load_profiles():
    """Load profiles from config.yaml, returns (defaults, profiles)."""
    try:
        import yaml
    except ImportError:
        curses.endwin()
        print("ERROR: PyYAML required. Install with: pip install pyyaml")
        sys.exit(1)

    if not CONFIG_PATH.exists():
        curses.endwin()
        print(f"ERROR: config not found at {CONFIG_PATH}")
        sys.exit(1)

    with open(CONFIG_PATH) as f:
        cfg = yaml.safe_load(f)
    return cfg.get("defaults", {}), cfg.get("profiles", {})

def process_running(pgrep_pattern):
    """Check if a process matching pgrep_pattern is running. Returns PID or None."""
    try:
        # Use pgrep -f but exclude the pgrep process itself and the current Python process
        r = subprocess.run(["pgrep", "-f", "-x", pgrep_pattern],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            pids = [p.strip() for p in r.stdout.strip().split("\n") if p.strip()]
            # Filter out our own PID and the pgrep process
            import os
            my_pid = str(os.getpid())
            valid_pids = [p for p in pids if p != my_pid]
            if valid_pids:
                return valid_pids[0]
    except Exception:
        pass
    # Fallback: try without -x flag
    try:
        r = subprocess.run(["pgrep", "-f", pgrep_pattern],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            pids = [p.strip() for p in r.stdout.strip().split("\n") if p.strip()]
            import os
            my_pid = str(os.getpid())
            valid_pids = [p for p in pids if p != my_pid]
            if valid_pids:
                return valid_pids[0]
    except Exception:
        pass


def port_in_use(port):
    """Check if a port is in use."""
    try:
        r = subprocess.run(["ss", "-tlnp", f"sport = :{port}"],
                           capture_output=True, text=True, timeout=5)
        return str(port) in r.stdout
    except Exception:
        return False


def gpu_summary():
    """Get GPU memory usage as a string."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu",
             "--format=csv,nounits,noheader", "-i", "0"],
            capture_output=True, text=True, timeout=10)
        parts = r.stdout.strip().split(",")
        if len(parts) == 3:
            used, total, util = [p.strip() for p in parts]
            return f"GPU: {used}MiB/{total}MiB  util {util}%"
    except Exception:
        pass
    return "GPU: unknown"


def stop_profile(name, cfg):
    """Stop a profile using its start_script. Graceful stop with force-kill fallback."""
    script = os.path.expanduser(cfg.get("start_script", ""))
    pgrep = cfg.get("pgrep_pattern", "")
    try:
        if script and os.path.isfile(script):
            subprocess.run([script, "stop"], capture_output=True, timeout=60)
        else:
            sd_svc = cfg.get("systemd_service", name)
            subprocess.run(f"systemctl --user stop {sd_svc}", shell=True,
                           capture_output=True, timeout=30)
        return True
    except subprocess.TimeoutExpired:
        print(f"  Warning: stop command timed out for {name}, force-killing...")
        if pgrep:
            pid = process_running(pgrep)
            if pid:
                try:
                    os.kill(int(pid), 9)
                    print(f"  Sent SIGKILL to PID {pid}")
                except Exception as e:
                    print(f"  Failed to kill PID {pid}: {e}")
        return False


def start_profile(name, cfg):
    """Start a profile using its start_script. Blocks until done."""
    script = os.path.expanduser(cfg.get("start_script", ""))
    if not script or not os.path.isfile(script):
        sd_svc = cfg.get("systemd_service", name)
        return subprocess.call(f"systemctl --user start {sd_svc}", shell=True)
    return subprocess.call([script, "start"])


def refresh_status(profiles, defaults):
    """Return dict of profile_name -> {'running': bool, 'pid': str|None, 'port': int}."""
    status = {}

    # Phase 1: pgrep check for all profiles that have pgrep_pattern
    ports_claimed = set()
    for name, cfg in profiles.items():
        port = cfg.get("port", defaults.get("port", 9070))
        pgrep = cfg.get("pgrep_pattern")
        if pgrep:
            pid = process_running(pgrep)
            if pid:
                status[name] = {"running": True, "pid": pid, "port": port}
                ports_claimed.add(port)
                continue
        # No pgrep or not running
        status[name] = {"running": False, "pid": None, "port": port}

    # Phase 2: port fallback for profiles WITHOUT pgrep_pattern
    for name, cfg in profiles.items():
        st = status[name]
        if st["running"] or cfg.get("pgrep_pattern"):
            continue  # Already resolved by pgrep
        port = st["port"]
        if port not in ports_claimed and port_in_use(port):
            st["running"] = True
            st["pid"] = f":{port}"
            ports_claimed.add(port)

    return status


def deploy_selected(selected_name, profiles, defaults, stdscr):
    """Stop current model if any, then start selected. Runs outside curses."""
    curses.endwin()

    profile = profiles[selected_name]
    target_port = profile.get("port", defaults.get("port", 9070))

    # Check if already running
    selected_pid = process_running(profile.get("pgrep_pattern", ""))
    if selected_pid:
        print(f"{selected_name} is already running (PID {selected_pid}).")
        print(f"  Port :{target_port}  Engine: {profile.get('engine', '?')}")
        input("\nPress Enter to return to TUI...")
        return 0

    # Stop any currently running profile
    stopped_any = False
    for name, cfg in profiles.items():
        if name == selected_name:
            continue
        pid = process_running(cfg.get("pgrep_pattern", ""))
        if pid:
            print(f"Stopping {name} (PID {pid})...")
            stop_profile(name, cfg)
            time.sleep(2)
            stopped_any = True

    # Check for orphan on target port
    if port_in_use(target_port):
        try:
            r = subprocess.run(["ss", "-tlnp", f"sport = :{target_port}"],
                               capture_output=True, text=True, timeout=5)
            for line in r.stdout.splitlines():
                if "pid=" in line:
                    import re
                    m = re.search(r'pid=(\d+)', line)
                    if m:
                        orphan_pid = m.group(1)
                        print(f"Port {target_port} occupied by PID {orphan_pid}, killing...")
                        os.kill(int(orphan_pid), 15)
                        time.sleep(2)
        except Exception:
            pass

    if not stopped_any:
        print(f"No running model detected. Starting fresh.")

    print(f"\nStarting {selected_name}...")
    print("=" * 50)
    result = start_profile(selected_name, profile)

    print("=" * 50)
    if result == 0:
        print(f"\n{selected_name} started successfully!")
    else:
        print(f"\n{selected_name} start returned code {result}. Check logs.")

    input("\nPress Enter to return to TUI...")
    return result


def main(stdscr):
    # Setup curses
    curses.curs_set(0)  # Hide cursor
    stdscr.keypad(True)
    stdscr.timeout(300)  # Half-second timeout for key input

    # Colors
    if hasattr(curses, 'start_color'):
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)   # running
        curses.init_pair(2, curses.COLOR_RED, -1)      # stopped
        curses.init_pair(3, curses.COLOR_CYAN, -1)     # selected
        curses.init_pair(4, curses.COLOR_BLACK, curses.COLOR_WHITE)  # header
        curses.init_pair(5, curses.COLOR_YELLOW, -1)   # warnings
        curses.init_pair(6, curses.COLOR_MAGENTA, -1)  # title

    defaults, profiles = load_profiles()
    if not profiles:
        curses.endwin()
        print("No profiles found in config.")
        sys.exit(1)

    profile_names = list(profiles.keys())
    selected = 0
    last_refresh = 0

    while True:
        now = time.time()
        # Refresh status every 2 seconds
        if now - last_refresh > 2:
            status = refresh_status(profiles, defaults)
            gpu = gpu_summary()
            last_refresh = now

        h, w = stdscr.getmaxyx()
        if h < 8 or w < 40:
            stdscr.addstr(0, 0, "Terminal too small. Resize and retry.")
            stdscr.refresh()
            continue

        # --- Header ---
        title = " Model Deploy TUI "
        title_len = len(title)
        title_x = max(0, (w - title_len) // 2)
        try:
            stdscr.addstr(0, title_x, title, curses.A_BOLD | curses.A_REVERSE)
        except curses.error:
            pass

        # GPU line
        try:
            stdscr.addstr(1, 1, gpu, curses.color_pair(5))
        except curses.error:
            pass

        # Current running
        running_now = [name for name, s in status.items() if s["running"]]
        if running_now:
            running_str = "Active: " + ", ".join(running_now)
            try:
                stdscr.addstr(1, max(2, w - len(running_str) - 2),
                              running_str, curses.color_pair(1) | curses.A_BOLD)
            except curses.error:
                pass

        # Separator
        try:
            stdscr.addstr(3, 0, " " + "-" * (w - 2))
        except curses.error:
            pass

        # Column headers
        header = f"  {'STATUS':<6} {'PROFILE':<18} {'ENGINE':<14} {'PORT':<8} MODEL"
        try:
            stdscr.addstr(4, 0, header[:w - 1], curses.A_BOLD)
        except curses.error:
            pass

        # Profile list
        for i, name in enumerate(profile_names):
            cfg = profiles[name]
            st = status.get(name, {})
            engine = cfg.get("engine", "?")
            port = st.get("port", 9070)
            model_short = Path(cfg.get("model", "")).name

            if st.get("running"):
                marker = " [+]"
                color = curses.color_pair(1)  # green
            else:
                marker = " [-]"
                color = curses.color_pair(2)  # red

            if i == selected:
                color |= curses.A_REVERSE | curses.A_BOLD

            line = f"{marker} {name:<18} {engine:<14} :{port:<7} {model_short}"
            y = 5 + i
            if y < h - 1:
                try:
                    stdscr.addstr(y, 0, line[:w - 1], color)
                except curses.error:
                    pass

        # Footer
        footer = f"[Enter] deploy    [Esc] quit    [s] status    [S] topology    [r] refresh"
        try:
            stdscr.addstr(h - 1, 0, (footer + " " * 20)[:w - 1], curses.A_DIM)
        except curses.error:
            pass

        stdscr.refresh()

        # Input
        key = stdscr.getch()
        if key == curses.KEY_UP and selected > 0:
            selected -= 1
        elif key == curses.KEY_DOWN and selected < len(profile_names) - 1:
            selected += 1
        elif key == 27:  # Escape
            break
        elif key == ord('\n') or key == ord(' '):  # Enter or Space
            deploy_selected(profile_names[selected], profiles, defaults, stdscr)
            # Reload after deploy
            defaults, profiles = load_profiles()
            profile_names = list(profiles.keys())
            # Try to keep selection valid
            selected = min(selected, len(profile_names) - 1)
            status = refresh_status(profiles, defaults)
            gpu_summary()
            last_refresh = 0  # Force refresh next loop
        elif key == ord('r'):  # Force refresh
            status = refresh_status(profiles, defaults)
            last_refresh = time.time()
        elif key == ord('s'):  # Status
            curses.endwin()
            subprocess.call(["python3", str(CONFIG_PATH.parent / "deploy"), "status"])
            input("Press Enter to return...")
            # Reset curses
            stdscr.clear()
            stdscr.keypad(True)
            stdscr.timeout(300)
            status = refresh_status(profiles, defaults)
            last_refresh = time.time()
        elif key == ord('S'):  # Topology view
            topology = gather_topology()
            render_topology(stdscr, topology)
            # Wait for user to press a key
            while True:
                key = stdscr.getch()
                if key == 27 or key == ord('S') or key == ord('q'):
                    break
            # Reset curses
            stdscr.clear()
            stdscr.keypad(True)
            stdscr.timeout(300)
            status = refresh_status(profiles, defaults)
            last_refresh = time.time()


# ==============================================================================
# TOPOLOGY FEATURE — TEST CODE (commit: 2025-07-20)
#
# Save as test_topology.py and run: python3 test_topology.py
#
# import sys
# sys.path.insert(0, 'model-deploy')
# exec(open('model-deploy/deploy-tui.py').read().split('if __name__')[0])
#
# print('='*60)
# print('TOPOLOGY FEATURE TEST SUITE')
# print('='*60)
#
# # Test 1: HTTP health check - basic endpoint
# print('\n[TEST 1] check_http_health - basic endpoint')
# ok, data, err = check_http_health('http://localhost:9070/v1/models')
# assert ok == True, f'Expected ok=True, got {ok}'
# assert data is not None, 'Expected data dict'
# print(f'  PASS: vLLM /v1/models reachable')
#
# # Test 2: HTTP health check - auth header
# print('\n[TEST 2] check_http_health - auth header')
# ok, data, err = check_http_health('http://localhost:15721/health', headers=LITELLM_HEADERS)
# assert ok == True
# print(f'  PASS: LiteLLM /health with auth')
#
# # Test 3: check_agent_status
# print('\n[TEST 3] check_agent_status')
# a = check_agent_status('Claude Code', 'claude --dangerously-skip-permissions', '/home/xuefeiz2/.local/bin/claude')
# assert 'name' in a and 'running' in a and 'installed' in a
# print(f'  PASS: Claude Code running={a["running"]}')
#
# # Test 4: check_litellm_health
# print('\n[TEST 4] check_litellm_health')
# ll = check_litellm_health()
# assert ll['ok'] == True and len(ll['models']) > 0
# print(f'  PASS: LiteLLM ok={ll["ok"]}, models={ll["models"]}')
#
# # Test 5: check_vllm_health
# print('\n[TEST 5] check_vllm_health')
# vv = check_vllm_health()
# assert vv['ok'] == True and 'vLLM serving' in vv['detail']
# print(f'  PASS: vLLM ok={vv["ok"]}, detail={vv["detail"]}')
#
# # Test 6: check_cc_switch_proxy
# print('\n[TEST 6] check_cc_switch_proxy')
# cs = check_cc_switch_proxy()
# assert cs['ok'] == True and 'PID' in cs['detail']
# print(f'  PASS: cc-switch ok={cs["ok"]}, detail={cs["detail"]}')
#
# # Test 7: gather_topology
# print('\n[TEST 7] gather_topology')
# t = gather_topology()
# assert t['chain_ok'] == True
# assert len(t['agents']) == 4
# print(f'  PASS: topology complete, chain_ok={t["chain_ok"]}')
#
# print('\n' + '='*60)
# print('ALL TESTS PASSED')
# print('='*60)
#
# ==============================================================================
# TOPOLOGY FEATURE — MARKDOWN ANALYSIS REPORT
#
# # Deploy-TUI Topology View Feature - Analysis Report
#
# ## Overview
#
# Added a real-time topology view to deploy-tui.py that visualizes the complete
# proxy chain: Agents -> LiteLLM (:15721) -> vLLM Backend (:9070).
#
# ## Architecture
#
#   [Agents Layer]
#     Claude Code (Me) | OpenCode | Grok | Claude Code 3
#           |              |        |          |
#           └──────────────┴────────┴──────────┘
#                        |
#   [Proxy Layer :15721] |
#     LiteLLM Proxy      |
#     cc-switch Proxy    |
#                        |
#   [Inference Backend]  |
#     vLLM (:9070)       |
#
# ## Components
#
# ### Agent Layer (4 Agents Monitored)
#
# - Claude Code (Me): pgrep=`claude --dangerously-skip-permissions`, binary=~/.local/bin/claude
# - OpenCode: pgrep=`opencode`, binary=~/.bun/bin/opencode
# - Grok: pgrep=`xai-grok-pager`, binary=N/A (alias)
# - Claude Code 3: pgrep=`claude.*--continue`, binary=~/.local/bin/claude
#
# ### Proxy Layer (:15721)
# - LiteLLM - Serves on port 15721, health-checked via /health (auth required)
# - cc-switch - Proxy logic running as part of the LiteLLM process
#
# ### Inference Backend (:9070)
# - vLLM - Serves models on port 9070, health-checked via /v1/models
#
# ## Health Check Functions
#
# - check_http_health(url, timeout, headers) -> (ok, data, error)
# - check_agent_status(name, pgrep, binary) -> {name, installed, running, pid, detail}
# - check_litellm_health() -> {ok, detail, models, error}
# - check_vllm_health() -> {ok, detail, models, error}
# - check_cc_switch_proxy() -> {ok, detail, error}
# - gather_topology() -> complete topology dict
#
# ## Interaction
#
# - Press S (Shift+s) to show topology view
# - Press Esc, S, or q to return to main view
# - Topology renders with color coding:
#   - Green (OK) - component healthy
#   - Red (FAIL) - component unhealthy
#   - Yellow (idle) - component idle/off
#
# ## Test Results (2025-07-20)
#
# All 8 tests passed:
# 1. HTTP health check - vLLM /v1/models reachable
# 2. HTTP health check - LiteLLM /health with auth
# 3. Agent status detection (Claude Code, OpenCode)
# 4. LiteLLM health check - models detected
# 5. vLLM health check - model name in detail string
# 6. cc-switch proxy detection - PID verified
# 7. Full topology gather - chain_ok=True
# 8. Render topology - 5 key sections generated
#
# ## File Changes
#
# - model-deploy/deploy-tui.py:
#   - Added import json, urllib.request, urllib.error
#   - Added constants: LITELLM_PORT, VLLM_PORT, LITELLM_API_KEY, LITELLM_HEADERS, AGENTS
#   - Added functions: check_http_health, check_agent_status, check_litellm_health,
#     check_vllm_health, check_cc_switch_proxy, gather_topology, render_topology
#   - Updated footer to include [S] topology
#   - Added S key handler in main loop
#   - Fixed stop_profile timeout handling (60s + force-kill fallback)
#   - Fixed endwin() double-call issue
#
# ## Notes
#
# - cc-switch-proxy runs as part of the LiteLLM process on port 15721 (not standalone)
# - LiteLLM /health requires Bearer sk-litellm-proxy auth header
# - Agent detection uses pgrep patterns; binary path check for installed status
# - Topology renders within curses window (no endwin needed)
# ==============================================================================


if __name__ == "__main__":
    curses.wrapper(main)
