#!/usr/bin/env python3
"""deploy-tui - Interactive TUI for model deployment selection.

Single command entry point: list all profiles, navigate with arrows,
press Enter to deploy. Auto-stops the currently running model.
"""

import curses
import os
import subprocess
import sys
import time
from pathlib import Path

CONFIG_PATH = Path.home() / "deploy" / "model-deploy" / "config.yaml"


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
        r = subprocess.run(["pgrep", "-f", pgrep_pattern],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            return r.stdout.strip().split("\n")[0]
    except Exception:
        pass
    return None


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
    """Stop a profile using its start_script."""
    script = os.path.expanduser(cfg.get("start_script", ""))
    if not script or not os.path.isfile(script):
        sd_svc = cfg.get("systemd_service", name)
        subprocess.run(f"systemctl --user stop {sd_svc}", shell=True,
                       capture_output=True, timeout=10)
        return
    subprocess.run([script, "stop"], capture_output=True, timeout=30)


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
        footer = f" {'Enter':<10} deploy  {'Esc':<10} quit  {'s':<10} status  {'r':<10} refresh"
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


if __name__ == "__main__":
    curses.wrapper(main)
