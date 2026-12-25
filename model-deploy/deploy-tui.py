#!/usr/bin/env python3
"""deploy-tui - Interactive TUI for model deployment selection.

Single command entry point: list all profiles, navigate with arrows,
press Enter to deploy. Auto-stops the currently running model.
"""

import curses
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.request
import urllib.error
from pathlib import Path

CONFIG_PATH = Path.home() / "deploy" / "model-deploy" / "config.yaml"

# Shared runtime helpers (deploy-lib/deploylib). Reuse the shared /proc
# matching (find_pid) against the TUI's own TTL-cached snapshot; fall back to
# the inline scan if the lib is absent (e.g. pre-merge checkout).
try:
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy-lib"))
    from deploylib.process import find_pid as _shared_find_pid
except Exception:
    _shared_find_pid = None

# Topology / health-check layer lives in tui_topology.py (same dir). Kept out
# of this file so it is curses-free and unit-testable; re-exported here so the
# TUI body is unchanged.
try:
    from tui_topology import (LITELLM_PORT, VLLM_PORT, LITELLM_HEADERS,
                              check_http_health, wait_for_health,
                              gather_topology, AGENTS,
                              # 单项检查也再导出：TUI 的测试直接调它们
                              check_litellm_health, check_vllm_health,
                              check_cc_switch_proxy, check_agent_status)
except ImportError:
    # Fallback: same directory (covers unusual import modes).
    _sys.path.insert(0, str(Path(__file__).resolve().parent))
    from tui_topology import (LITELLM_PORT, VLLM_PORT, LITELLM_HEADERS,
                              check_http_health, wait_for_health,
                              gather_topology, AGENTS)

def render_profile_selector(stdscr, profile_names, profiles, defaults, status, selected, stdscr_ref):
    """Render a profile selection overlay. Returns (chosen_index, action) or None if cancelled.

    action is one of: 'deploy', 'stop', 'offload'
    """
    h, w = stdscr.getmaxyx()
    overlay_h = min(len(profile_names) + 6, h - 2)
    overlay_w = min(w - 4, 70)
    start_y = max(0, (h - overlay_h) // 2)
    start_x = max(0, (w - overlay_w) // 2)

    local_selected = selected

    while True:
        stdscr.clear()

        # Title
        title = " Select Profile ".center(overlay_w - 2)
        try:
            stdscr.addstr(start_y, start_x, "┌" + "─" * (overlay_w - 2) + "┐",
                          curses.color_pair(9) | curses.A_BOLD)
            stdscr.addstr(start_y + 1, start_x, "│" + title + "│",
                          curses.color_pair(6) | curses.A_BOLD)
            stdscr.addstr(start_y + 2, start_x, "└" + "─" * (overlay_w - 2) + "┘",
                          curses.color_pair(9))
        except curses.error:
            pass

        # Profile list
        for i, name in enumerate(profile_names):
            cfg = profiles[name]
            st = status.get(name, {})
            engine = cfg.get("engine", "?")
            port = st.get("port", 9070)
            model_short = Path(cfg.get("model", "")).name

            if not st:
                # 还没采到（第一轮在飞）：中性标记，别把「未知」画成红色的「停止」
                marker = " […]"
                color = curses.color_pair(6)
            elif st.get("running"):
                if st.get("healthy", True):
                    marker = " [+]"
                    color = curses.color_pair(1)
                elif st.get("loading"):
                    marker = " […]"
                    color = curses.color_pair(6)  # 加载中：中性色，不是告警
                else:
                    marker = " [!]"
                    color = curses.color_pair(5)  # Yellow = degraded
            else:
                marker = " [-]"
                color = curses.color_pair(2)

            if i == local_selected:
                color |= curses.A_REVERSE | curses.A_BOLD

            line = f" {marker} {name:<18} {engine:<14} :{port:<7} {model_short}"
            y = start_y + 4 + i
            if y < h - 1:
                try:
                    stdscr.addstr(y, start_x, line[:overlay_w - 1], color)
                except curses.error:
                    pass

        # Footer
        footer = "[↑↓] navigate  [Enter] action  [Esc] cancel"
        try:
            stdscr.addstr(h - 1, max(0, (w - len(footer)) // 2),
                          footer, curses.A_DIM)
        except curses.error:
            pass

        stdscr.refresh()

        key = stdscr.getch()
        if key == curses.KEY_UP and local_selected > 0:
            local_selected -= 1
        elif key == curses.KEY_DOWN and local_selected < len(profile_names) - 1:
            local_selected += 1
        elif key == ord('\n') or key == ord(' '):
            # Show action submenu
            action = render_profile_action_menu(stdscr, profile_names[local_selected], status)
            if action:
                return local_selected, action
            # If cancelled, stay in selector
        elif key == 27:
            return None


def render_profile_action_menu(stdscr, profile_name, status):
    """Render action menu for a selected profile. Returns action string or None."""
    h, w = stdscr.getmaxyx()
    is_running = status.get(profile_name, {}).get("running", False)

    # Build action list based on running state
    actions = []
    if is_running:
        actions.append(("Deploy", "d", "Switch to this profile (stop current first)"))
        actions.append(("Stop", "s", "Stop this profile"))
        actions.append(("Offload", "o", "Offload model from GPU, free VRAM"))
    else:
        actions.append(("Deploy", "d", "Start this profile"))

    overlay_h = len(actions) + 6
    overlay_w = min(w - 4, 60)
    start_y = max(0, (h - overlay_h) // 2)
    start_x = max(0, (w - overlay_w) // 2)

    selected = 0
    while True:
        stdscr.clear()

        # Title
        title = f" {profile_name} "
        try:
            stdscr.addstr(start_y, start_x, "┌" + "─" * (overlay_w - 2) + "┐",
                          curses.color_pair(9) | curses.A_BOLD)
            title_padded = title.center(overlay_w - 2)
            stdscr.addstr(start_y + 1, start_x, "│" + title_padded + "│",
                          curses.color_pair(6) | curses.A_BOLD)
            stdscr.addstr(start_y + 2, start_x, "└" + "─" * (overlay_w - 2) + "┘",
                          curses.color_pair(9))
        except curses.error:
            pass

        # Status
        profile_st = status.get(profile_name, {})
        is_loading = is_running and profile_st.get("loading")
        is_degraded = is_running and not profile_st.get("healthy", True) and not is_loading
        if is_loading:
            status_sym = f"◌ {profile_st.get('error', 'loading')}"
            status_color = curses.color_pair(6)
        elif is_degraded:
            status_sym = f"● degraded — {profile_st.get('error', 'health check failed')}"
            status_color = curses.color_pair(5) | curses.A_BOLD
        elif is_running:
            status_sym = "● running"
            status_color = curses.color_pair(1)
        else:
            status_sym = "○ stopped"
            status_color = curses.color_pair(2)
        try:
            stdscr.addstr(start_y + 3, start_x + 2,
                          f"Status: {status_sym}", status_color | curses.A_BOLD)
        except curses.error:
            pass

        # Action list
        for i, (label, key_hint, desc) in enumerate(actions):
            line = f"  [{key_hint}] {label}"
            if desc:
                line += f"  — {desc}"
            if i == selected:
                attr = curses.A_REVERSE | curses.A_BOLD
            else:
                attr = curses.A_NORMAL
            try:
                stdscr.addstr(start_y + 5 + i, start_x + 1,
                              line[:overlay_w - 2], attr)
            except curses.error:
                pass

        # Footer
        footer = " ↑↓ navigate  Enter: execute  Esc: cancel"
        try:
            stdscr.addstr(h - 1, max(0, (w - len(footer)) // 2),
                          footer, curses.A_DIM)
        except curses.error:
            pass

        stdscr.refresh()

        key = stdscr.getch()
        if key == curses.KEY_UP and selected > 0:
            selected -= 1
        elif key == curses.KEY_DOWN and selected < len(actions) - 1:
            selected += 1
        elif key == ord('\n') or key == ord(' '):
            return actions[selected][0].lower()
        elif key == 27:
            return None
        # Quick keys
        elif key in [ord(a[1]) for a in actions]:
            idx = [a[1] for a in actions].index(chr(key))
            return actions[idx][0].lower()


def _pending(view):
    """'还没采到' 不等于 '坏了'。

    StatusHub 的占位快照带 pending=True：第一轮探测（并行，约 0.4 s）还在飞时，
    界面必须先画出来，但不能把未知状态画成红色的 FAIL —— 那是假警报，观感也差。
    渲染层据此走中性色，只有真正探测过并且失败才用红色。
    """
    return bool((view or {}).get("pending"))


def render_topology(stdscr, topology, gpu=None, status=None, profiles=None, defaults=None, profile_names=None, gpu_data=None):
    """Render topology view in curses. Accepts optional GPU/status info for header."""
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

    # Unified printer: absolute screen coordinates (row, col)
    def pr(y, text, attr=curses.A_NORMAL):
        """Print a line at absolute screen row y."""
        if y < 0 or y >= h - 1:
            return
        try:
            stdscr.addstr(y, 0, (text + " " * 40)[:w - 1], attr)
        except curses.error:
            pass

    y = 0

    # ── Title bar (row 0) ──
    title_text = "  Proxy Chain Topology — Real-time Status"
    if status and profiles:
        active = [n for n, s in status.items() if s.get("running") and s.get("healthy", True)]
        loading = [f"{n}…" for n, s in status.items() if s.get("running") and s.get("loading")]
        degraded = [f"{n}!" for n, s in status.items()
                    if s.get("running") and not s.get("healthy", True) and not s.get("loading")]
        parts = []
        if active:
            parts.append(f"Active: {', '.join(active)}")
        if loading:
            parts.append(f"Loading: {', '.join(loading)}")
        if degraded:
            parts.append(f"Degraded: {', '.join(degraded)}")
        if parts:
            title_text = "  |  ".join(parts) + "  |  Proxy Chain Topology"
    pr(y, title_text, curses.color_pair(6) | curses.A_BOLD)
    y += 1

    # ── GPU Box (rows 1-5) ──
    # 无论有没有数据都占同样 5 行：第一帧画占位框，数据到了只是填数，
    # 版面不跳动（跳一下比慢半秒更扎眼）。
    box_w = min(w - 4, 80)
    if not gpu_data:
        first_round_in_flight = _pending(topology.get("vllm")) or _pending(topology.get("litellm"))
        gpu_data = {"pending": True} if first_round_in_flight else {"unavailable": True}
    render_gpu_box(stdscr, gpu_data, y, 2, box_w)
    y += 5
    pr(y, "")
    y += 1

    # ── Agent Layer ──
    pr(y, "  ┌──────────────────────────────────────────────────────────────┐", curses.color_pair(9))
    y += 1
    pr(y, "  │                    A G E N T S    L A Y E R                 │", curses.color_pair(9))
    y += 1
    pr(y, "  └──────────────────────────────────────────────────────────────┘", curses.color_pair(9))
    y += 1
    pr(y, "")
    y += 1

    _agents = topology.get("agents") or []
    # 占位帧里 agents 为空：除零会让整个 TUI 在第一帧就崩掉（已踩过）
    max_agents = max(1, len(_agents))
    box_w = min(w - 6, 80)
    slot_w = max(22, (box_w - 2) // max_agents)

    agent_line = "  "
    conn_line = "  "
    for i, agent in enumerate(_agents[:max_agents]):
        a_ok = agent["running"]
        status_sym = "●" if a_ok else "○"
        name = agent["name"]
        if a_ok and agent.get("pid"):
            pid = agent["pid"][-4:]
            agent_str = f" [{status_sym} {name} P{pid}]"
        else:
            agent_str = f" [{status_sym} {name} idle]"
        agent_line += agent_str[:slot_w].ljust(slot_w)
        conn_line += "  │   "[:max(5, slot_w)]

    if not _agents:
        agent_line = "  (采集中…)   "

    pr(y, agent_line)
    y += 1
    pr(y, conn_line, curses.color_pair(9))
    y += 1

    # ── Link: Agents → Proxy ──
    pr(y, "           │         │         │         │         │", curses.color_pair(9))
    y += 1
    pr(y, "           ├─────────┴─────────┴─────────┤", curses.color_pair(9))
    y += 1

    # ── Proxy Layer ──
    pr(y, "  ┌──────────────────────────────────────────────────────────────┐", curses.color_pair(9))
    y += 1
    pr(y, "  │                P R O X Y    L A Y E R (:15721)              │", curses.color_pair(9))
    y += 1
    pr(y, "  └──────────────────────────────────────────────────────────────┘", curses.color_pair(9))
    y += 1

    ll = topology.get("litellm") or {}
    if _pending(ll):
        # 第一轮还没回来：中性灰，明确写「采集中」，不要用红色 FAIL 假报故障。
        # 行数要和「已采集且正常」一致（2 行），否则第一帧到第二帧会整屏跳。
        pr(y, "    [… ] LiteLLM Proxy (:15721) — 采集中…", curses.A_DIM)
        y += 1
        pr(y, "           Routing: —", curses.A_DIM)
        y += 1
    else:
        ll_status = "● OK" if ll.get("ok") else "● FAIL"
        ll_models = ", ".join((ll.get("models") or [])[:3]) or "(none)"
        ll_attr = curses.color_pair(7) | curses.A_BOLD if ll.get("ok") else curses.color_pair(8) | curses.A_BOLD
        pr(y, f"    [{ll_status}] LiteLLM Proxy — models: {ll_models}", ll_attr)
        y += 1
        if ll.get("error"):
            pr(y, f"           Error: {ll['error']}", curses.color_pair(8))
            y += 1
        if ll.get("ok"):
            if ll.get("routing_ok"):
                pr(y, f"           Routing: ✓ OK", curses.color_pair(7) | curses.A_BOLD)
            else:
                pr(y, f"           Routing: ✗ BROKEN — model mismatch", curses.color_pair(8) | curses.A_BOLD)
        else:
            pr(y, f"           Routing: ✗ N/A (proxy down)", curses.color_pair(8))
        y += 1

    cs = topology.get("cc_switch") or {}
    if _pending(cs):
        pr(y, "    [… ] cc-switch Proxy — 采集中…", curses.A_DIM)
    elif cs.get("error") and "Deprecated" in (cs.get("error") or ""):
        pr(y, "    [○ DEP] cc-switch Proxy — Deprecated (merged into LiteLLM)", curses.color_pair(11))
    else:
        cs_status = "● OK" if cs["ok"] else "○ OFF"
        cs_detail = cs.get("detail", "") or cs.get("error", "")
        pr(y, f"    [{cs_status}] cc-switch Proxy — {cs_detail}")
    y += 1
    pr(y, "")
    y += 1

    # ── Link: Proxy → vLLM ──
    pr(y, "                    │", curses.color_pair(9))
    y += 1
    pr(y, "                    ├─────────┤", curses.color_pair(9))
    y += 1

    # ── Backend Layer ──
    pr(y, "  ┌──────────────────────────────────────────────────────────────┐", curses.color_pair(9))
    y += 1
    pr(y, "  │               I N F E R E N C E    B A C K E N D           │", curses.color_pair(9))
    y += 1
    pr(y, "  └──────────────────────────────────────────────────────────────┘", curses.color_pair(9))
    y += 1

    vv = topology.get("vllm") or {}
    if _pending(vv):
        pr(y, "    [… ] vLLM Backend (:9070) — 采集中…", curses.A_DIM)
        y += 1
        pr(y, "           Models: —", curses.A_DIM)
        y += 1
    else:
        v_status = "● OK" if vv.get("ok") else "● FAIL"
        v_models = ", ".join(vv.get("models") or []) or "(none)"
        v_detail = vv.get("detail", "") or vv.get("error", "")
        v_attr = curses.color_pair(7) | curses.A_BOLD if vv.get("ok") else curses.color_pair(8) | curses.A_BOLD
        pr(y, f"    [{v_status}] Inference Backend (:9070) — {v_detail}", v_attr)
        y += 1
        pr(y, f"           Models: {v_models}")
        y += 1
        if vv.get("error"):
            pr(y, f"           Error: {vv['error']}", curses.color_pair(8))
            y += 1

    pr(y, "")
    y += 1

    # ── Chain Summary ──
    chain_ok = bool(topology.get("chain_ok"))
    if _pending(topology.get("litellm")) or _pending(topology.get("vllm")):
        chain_sym, chain_attr = "… 采集中", curses.A_DIM
    elif chain_ok:
        chain_sym, chain_attr = "✓ HEALTHY", curses.color_pair(7) | curses.A_BOLD
    else:
        chain_sym, chain_attr = "✗ DEGRADED", curses.color_pair(8) | curses.A_BOLD
    pr(y, f"  Overall Chain: {chain_sym}", chain_attr)
    y += 1
    pr(y, "")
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

# Brief cache of the process table so the several process_running() calls in one
# TUI refresh cycle share a single /proc scan instead of each re-reading ~500
# /proc/<pid>/cmdline files. The TUI refreshes every 2s; a 1s TTL means all
# calls within a refresh reuse one snapshot, and the next refresh gets a fresh one.
_PROC_SNAPSHOT = {"ts": 0.0, "procs": None}
_PROC_SNAPSHOT_TTL = 1.0  # seconds


def _snapshot_procs():
    """Return [(pid, cmdline)] for all processes, re-scanned at most every TTL."""
    now = time.time()
    if _PROC_SNAPSHOT["procs"] is not None and now - _PROC_SNAPSHOT["ts"] < _PROC_SNAPSHOT_TTL:
        return _PROC_SNAPSHOT["procs"]
    procs = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                raw = f.read()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        if cmdline:
            procs.append((int(entry), cmdline))
    _PROC_SNAPSHOT["ts"] = now
    _PROC_SNAPSHOT["procs"] = procs
    return procs


LOADING_GRACE = 600  # 秒。与 deploy_with_progress 的就绪门同量级：
# 27B 冷启实测 3–4 min（1M 链路更长），期内 /v1/models 还没起，属于**正常加载**，
# 不该显示成 [ ! ]（degraded）。2026-10-20: 生产刚起来时 TUI 亮 [!]，
# 用户以为部署失败，实际只是还在 load_weight。


def process_age_seconds(pid):
    """PID 的存活秒数；拿不到就返回 None（pid 可能是 ':9070' 这种端口占位）。"""
    try:
        pid = int(pid)
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read().decode("utf-8", "replace")
        # comm 里可能带空格/括号，字段编号以最后一个 ')' 之后为准
        fields = stat[stat.rindex(")") + 2:].split()
        start_ticks = float(fields[19])          # 第 22 个字段（1-based）
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
        hz = os.sysconf("SC_CLK_TCK") or 100
        age = uptime - start_ticks / hz
        return age if age >= 0 else None
    except Exception:
        return None


def process_running(pgrep_pattern):
    """Check if a process matching pgrep_pattern is running. Returns PID or None.

    Scans /proc/<pid>/cmdline directly (NUL-separated argv joined with spaces)
    and matches with re.search. This is self-safe: the pattern lives in Python
    memory, so it can never appear in a process's command line the way it would
    when passed to `pgrep -f` (which embeds the pattern in its own cmdline and
    in the invoking shell's, causing false positives when run from a shell or
    an agent/tool wrapper).
    """
    if _shared_find_pid is not None:
        # Shared matcher against the TUI's TTL-cached snapshot (one /proc scan
        # per refresh cycle, not one per pattern).
        return _shared_find_pid(pgrep_pattern, _snapshot_procs(), exclude_pid=os.getpid())
    # ── fallback: identical to the previous inline implementation ──
    if not pgrep_pattern:
        return None
    try:
        rx = re.compile(pgrep_pattern)
    except re.error:
        return None
    my_pid = os.getpid()
    for pid, cmdline in _snapshot_procs():
        if pid == my_pid:
            continue
        if rx.search(cmdline):
            return str(pid)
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


def gpu_stats():
    """Get detailed GPU stats for graphical rendering. Returns dict or None."""
    try:
        r = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=utilization.gpu,utilization.memory,temperature.gpu,"
             "memory.used,memory.total,power.draw,power.limit,clocks.gr,clocks.mem",
             "--format=csv,nounits,noheader", "-i", "0"],
            capture_output=True, text=True, timeout=10)
        parts = [p.strip() for p in r.stdout.strip().split(",")]
        if len(parts) == 9:
            return {
                "gpu_util": int(parts[0]),
                "mem_util": int(parts[1]),
                "temp": int(parts[2]),
                "mem_used": int(parts[3]),
                "mem_total": int(parts[4]),
                "power_draw": float(parts[5]),
                "power_limit": float(parts[6]),
                "clk_gr": int(parts[7]),
                "clk_mem": int(parts[8]),
            }
    except Exception:
        pass
    return None


def make_bar(value, maximum, width, fill_char="█", empty_char="░"):
    """Make a simple horizontal bar of given width."""
    if maximum <= 0:
        return fill_char * width
    filled = int(value / maximum * width)
    empty = width - filled
    return fill_char * filled + empty_char * empty


def render_gpu_box(stdscr, stats, start_y, start_x, box_w):
    """Render a btop-style GPU stats box.

    Layout (inside the box):
        ┌─ NVIDIA RTX PRO 6000 (Blackwell) ─────────────────┐
        │ GPU  [██████████████████████████████████████░░] 96% │
        │ MEM  [████████████████████████████████░░░░░░] 73%  │
        │ Temp  65°C  Power  387/450W  GR 2775  MEM 13365    │
        └────────────────────────────────────────────────────┘
    """
    try:
        curses.init_pair(12, curses.COLOR_GREEN, -1)     # GPU bar
        curses.init_pair(13, curses.COLOR_BLUE, -1)       # MEM bar
        curses.init_pair(14, curses.COLOR_WHITE, -1)      # label
        curses.init_pair(15, curses.COLOR_YELLOW, -1)     # temp
        curses.init_pair(16, curses.COLOR_MAGENTA, -1)    # power
    except curses.error:
        pass

    bar_w = max(20, box_w - 10)
    temp_color = curses.color_pair(15)
    if stats.get("temp", 0) > 85:
        temp_color = curses.color_pair(8) | curses.A_BOLD  # red for hot

    def safe_add(y, x, text, attr=curses.A_NORMAL):
        try:
            stdscr.addstr(y, x, text[:box_w - 1], attr)
        except curses.error:
            pass

    # Title
    safe_add(start_y, start_x,
             "┌─ NVIDIA RTX PRO 6000 (Blackwell) " + "─" * max(1, box_w - 35) + "┐",
             curses.color_pair(9) | curses.A_BOLD)

    # 还没采到 / nvidia-smi 没输出：同样的框，数值用 —，中性色 —— 不要用 0%
    # 假装是读数，也不要用红色报警（那是第一帧唯一会「整屏红」的来源之一）。
    if stats.get("pending") or "gpu_util" not in stats:
        note = "采集中…" if stats.get("pending") else "nvidia-smi 无输出"
        empty_bar = "░" * bar_w
        safe_add(start_y + 1, start_x, f"│ GPU  [{empty_bar}]   —", curses.A_DIM)
        safe_add(start_y + 2, start_x, f"│ MEM  [{empty_bar}]   —  {note}", curses.A_DIM)
        safe_add(start_y + 3, start_x, "│ Temp   —°C  Power   —/—W  GR —  MEM —", curses.A_DIM)
        safe_add(start_y + 4, start_x,
                 "└" + "─" * max(1, box_w - 2) + "┘", curses.color_pair(9))
        return

    # GPU utilization bar
    gpu_bar = make_bar(stats["gpu_util"], 100, bar_w, "█", "░")
    gpu_line = f"│ GPU  [{gpu_bar}] {stats['gpu_util']:>3}%"
    safe_add(start_y + 1, start_x, gpu_line, curses.color_pair(12) | curses.A_BOLD)

    # Memory utilization bar
    mem_pct = int(stats["mem_used"] / stats["mem_total"] * 100) if stats["mem_total"] > 0 else 0
    mem_bar = make_bar(mem_pct, 100, bar_w, "█", "░")
    mem_line = f"│ MEM  [{mem_bar}] {mem_pct:>3}%  ({stats['mem_used']//1024}G/{stats['mem_total']//1024}G)"
    safe_add(start_y + 2, start_x, mem_line, curses.color_pair(13) | curses.A_BOLD)

    # Details line
    detail = (f"│ Temp  {stats['temp']}°C  "
              f"Power  {int(stats['power_draw'])}/{int(stats['power_limit'])}W  "
              f"GR {stats['clk_gr']}  MEM {stats['clk_mem']}")
    safe_add(start_y + 3, start_x, detail, temp_color)

    # Bottom border
    safe_add(start_y + 4, start_x,
             "└" + "─" * max(1, box_w - 2) + "┘",
             curses.color_pair(9))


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
            # Intent signal: the wrapper would normally write desired-state=
            # stopped; a bare systemctl stop does not, so the watchdog sees
            # desired=running + backend down and resurrects the model ~30s
            # later (2026-10-15 boot stop war).
            subprocess.run(
                ["bash", "-c",
                 f"source {Path.home()}/deploy/common/desired-state.sh "
                 "&& set_desired_state stopped"],
                capture_output=True, timeout=10)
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

    # Phase 3: health check for running profiles — detect failed deployments
    for name, st in status.items():
        if not st["running"]:
            continue
        port = st["port"]
        ok, _data, err = check_http_health(f"http://localhost:{port}/v1/models", timeout=2)
        if ok and profiles[name].get("engine") == "basalt":
            ok = any(m.get("owned_by") == "basalt" and (m.get("status") or {}).get("value") == "loaded"
                     for m in (_data or {}).get("data", []))
            if not ok:
                err = "Basalt model not loaded"
        if not ok:
            st["healthy"] = False
            st["error"] = err or "Health check failed"
            # 进程刚起、还没到就绪门 → 是「加载中」，不是故障。
            age = process_age_seconds(st.get("pid"))
            if age is not None and age < LOADING_GRACE:
                st["loading"] = True
                st["error"] = f"loading {int(age)}s (weights/compile), not serving yet"
        else:
            st["healthy"] = True

    return status


class StatusHub:
    """Off-thread collector for everything the TUI draws.

    Why this exists (2026-10-22): gather_topology() used to run *every frame*
    (~3x/s), and each of its probes is a blocking HTTP call with a 2–3 s
    timeout (LiteLLM /health, /v1/models, backend /v1/models) plus nvidia-smi.
    When a backend listens but does not answer — exactly the state during
    model load_weight, or a wedged proxy — one frame cost 8 s, so the TUI took
    ~30 s to become usable and every keypress waited on the network.

    The probes are necessary; blocking the *render* thread on them is not.

    Contract:
      · snapshot() never blocks — it returns whatever was last collected
        (empty placeholders before the first round finishes).
      · probes run in parallel, so a round costs max(timeout) instead of the
        sum of timeouts.
      · at most one round is in flight: a slow probe cannot pile up rounds.
      · a probe that raises only makes its own field stale, never kills the
        TUI (the failure mode that turned a hung proxy into a frozen screen).
    """

    # 形状必须和真实拓扑一致（各段都是 dict）：第一帧在探测还没回来时就画它，
    # 渲染层不该为「还没采到」写 None 判断。error 写「采集中…」而不是装作正常。
    EMPTY_TOPOLOGY = {
        "agents": [],
        # pending=True 是给渲染层的信号：还没采到，用中性色，不要报红
        "litellm": {"pending": True, "ok": False, "detail": "", "models": [],
                    "error": "", "routing_ok": False},
        "cc_switch": {"pending": True, "ok": False, "detail": "", "error": ""},
        "vllm": {"pending": True, "ok": False, "detail": "", "models": [], "error": ""},
        "chain_ok": False,
    }

    def __init__(self, profiles, defaults, interval=2.0, probes=None):
        self.profiles = profiles
        self.defaults = defaults
        self.interval = interval
        self._lock = threading.Lock()
        self._snapshot = {
            "status": {}, "gpu": "", "gpu_data": {},
            "topology": dict(self.EMPTY_TOPOLOGY),
            "gen": 0, "at": 0.0, "took": 0.0,
        }
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self._thread = None
        self._executor = None
        # Each probe is a zero-arg callable; injectable so tests need no GPU,
        # no proxy and no 3 s timeouts.
        self.probes = probes or {
            "status": lambda: refresh_status(self.profiles, self.defaults),
            "gpu": gpu_summary,
            "gpu_data": gpu_stats,
            "topology": gather_topology,
        }

    # ── lifecycle ──
    def start(self):
        if self._thread is not None:
            return self
        self._executor = ThreadPoolExecutor(max_workers=max(1, len(self.probes)),
                                            thread_name_prefix="status-hub")
        self._thread = threading.Thread(target=self._loop, name="status-hub",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self, join_timeout=0.2):
        self._stopped.set()
        self._wake.set()
        if self._executor is not None:
            self._executor.shutdown(wait=False)
        if self._thread is not None:
            self._thread.join(timeout=join_timeout)

    def rebind(self, profiles, defaults):
        """Profile list changed (config reload) — same threads, new inputs."""
        with self._lock:
            self.profiles = profiles
            self.defaults = defaults
        self.request_refresh()

    def _loop(self):
        while not self._stopped.is_set():
            try:
                self.collect_once()
            except Exception:
                pass          # stale data beats a dead TUI
            self._wake.wait(self.interval)
            self._wake.clear()

    # ── collection ──
    def collect_once(self):
        """Run one round of every probe in parallel; never raises."""
        started = time.time()
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=max(1, len(self.probes)),
                thread_name_prefix="status-hub")
        pending = {name: self._executor.submit(fn)
                   for name, fn in self.probes.items()}
        prev = self.snapshot()
        new = {}
        for name, fut in pending.items():
            try:
                new[name] = fut.result()
            except Exception:
                new[name] = prev.get(name)   # keep the last good value
        topo = dict(self.EMPTY_TOPOLOGY)
        topo.update({k: v for k, v in (new.get("topology") or {}).items()
                     if v is not None})
        with self._lock:
            self._snapshot = {
                "status": new.get("status") or {},
                "gpu": new.get("gpu") or "",
                "gpu_data": new.get("gpu_data") or {},
                "topology": topo,
                "gen": self._snapshot.get("gen", 0) + 1,
                "at": time.time(),
                "took": time.time() - started,
            }
            return self._snapshot

    # ── reads (never block) ──
    def snapshot(self):
        with self._lock:
            return self._snapshot

    def view(self):
        s = self.snapshot()
        return s["status"], s["gpu"], s["gpu_data"], s["topology"]

    def request_refresh(self):
        """Ask for a round now. Returns immediately — the UI never waits."""
        self._wake.set()

    def wait_for_next(self, timeout=1.5):
        """Bounded wait for one fresh round (only after an explicit user action,
        where showing the *old* state for a frame looks like a no-op)."""
        target = self.snapshot().get("gen", 0) + 1
        end = time.time() + timeout
        while time.time() < end:
            if self.snapshot().get("gen", 0) >= target:
                return True
            time.sleep(0.02)
        return False



def deploy_with_progress(selected_name, profiles, defaults, stdscr):
    """Deploy a profile with an in-TUI progress overlay.

    Runs deploy steps as subprocesses with captured output,
    showing a progress overlay in curses instead of flooding the terminal.
    """
    h, w = stdscr.getmaxyx()
    profile = profiles[selected_name]
    target_port = profile.get("port", defaults.get("port", 9070))
    engine = profile.get("engine", "?")

    # Define deploy steps — each is (label, callable)
    steps = []
    step_results = []  # (label, status: 'ok'|'fail'|'skip'|'running', detail)

    # Step 0: Check if already running
    def check_running():
        pid = process_running(profile.get("pgrep_pattern", ""))
        if pid:
            # 自己的进程在跑 = 幂等接管。所有 profile 的 start 都幂等
            # （已在跑则早退），「base 在跑」不是错误。
            # · mixed→combined: 组合的 embed pattern 不匹配（embed 没跑），
            #   走下面的正常分支。
            # · combined→mixed: mixed 的 27B pattern 匹配（27B 在跑），
            #   start 幂等接管，不重启。
            step_results[-1] = (step_results[-1][0], "skip",
                                f"already running (PID {pid}); start will no-op")
            return

    steps.append(("Check status", check_running))

    # Step 1: Stop other profiles
    def stop_others():
        # 共享 base 跳过：组合 profile 的 27B base 是另一条 profile 的进程，
        # 切到它时不该重启 27B（只加嵌入）。selected profile 的 shares_base
        # 列了这些「不是对手、是底座」的 profile 名。
        _sb = profile.get("shares_base")
        if isinstance(_sb, str):
            _sb = [_sb]
        _shares = set(_sb or ())
        stopped = []
        for name, cfg in profiles.items():
            if name == selected_name:
                continue
            if name in _shares:
                # 共享 base —— 不重启，留给目标 profile 自己幂等接管
                continue
            pid = process_running(cfg.get("pgrep_pattern", ""))
            if pid:
                r = subprocess.run(
                    [os.path.expanduser(cfg.get("start_script", "")), "stop"],
                    capture_output=True, text=True, timeout=60)
                if r.returncode != 0:
                    # Force kill fallback
                    pgrep = cfg.get("pgrep_pattern", "")
                    pid2 = process_running(pgrep)
                    if pid2:
                        os.kill(int(pid2), 9)
                stopped.append(name)
                time.sleep(2)
        if stopped:
            step_results[-1] = (step_results[-1][0], "ok", f"Stopped: {', '.join(stopped)}")
        else:
            step_results[-1] = (step_results[-1][0], "skip", "No other profiles running")

    steps.append(("Stop other profiles", stop_others))

    # Step 2: Clear orphan on target port
    def clear_port():
        # 共享 base / 自身进程都跳过：profile start 对这两个情况都是幂等的
        # （已在跑则早退），kill 掉的是共享 base 或自身进程，不是孤儿。
        # · mixed→combined: 目标组合 profile 有 shares_base，9070 被共享
        #   base 的 27B 占着，不该清。
        # · combined→mixed: 目标 mixed profile 自己就是 27B，9070 被自己的
        #   27B 占着，清掉再重启 = 白白断会话、重加载 22.8 GiB 权重。
        if profile.get("shares_base") or process_running(profile.get("pgrep_pattern", "")):
            step_results[-1] = (step_results[-1][0], "skip",
                                "Port held by shared base / own process (idempotent start)")
            return
        if not port_in_use(target_port):
            step_results[-1] = (step_results[-1][0], "skip", f"Port {target_port} already free")
            return
        import re
        r = subprocess.run(["ss", "-tlnp", f"sport = :{target_port}"],
                           capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            if "pid=" in line:
                m = re.search(r'pid=(\d+)', line)
                if m:
                    os.kill(int(m.group(1)), 15)
                    time.sleep(2)
                    step_results[-1] = (step_results[-1][0], "ok", f"Killed orphan PID {m.group(1)}")
                    return
        step_results[-1] = (step_results[-1][0], "skip", "Port clear")

    steps.append(("Clear port", clear_port))

    # Step 3: Start the profile
    def start_profile_step():
        script = os.path.expanduser(profile.get("start_script", ""))
        if script and os.path.isfile(script):
            result = subprocess.run(
                [script, "start"], capture_output=True, text=True, timeout=720)
            if result.returncode != 0:
                raise Exception(f"Exit code {result.returncode}: {result.stderr[:200]}")
        else:
            sd_svc = profile.get("systemd_service", selected_name)
            result = subprocess.run(
                f"systemctl --user start {sd_svc}", shell=True,
                capture_output=True, text=True, timeout=720)
            if result.returncode != 0:
                raise Exception(f"systemd start failed: {result.stderr[:200]}")

        # Step 3b: readiness gate. systemctl start returns the moment systemd
        # forks the process — a 27B load takes minutes after that. Without
        # this gate a half-loaded model is reported as deployed (2026-10-15:
        # coder390 "succeeded" in seconds while the GPU held a few hundred MB).
        deadline = time.time() + 600
        last_err = ""
        while time.time() < deadline:
            ok, _data, err = check_http_health(
                f"http://localhost:{VLLM_PORT}/v1/models", timeout=3)
            if ok:
                return
            last_err = err or ""
            time.sleep(2)
        raise Exception(f"started but not serving after 600s: {last_err[:120]}")

    steps.append(("Start " + selected_name, start_profile_step))

    # ── Render progress overlay ──
    def render_overlay():
        stdscr.clear()
        overlay_h = 14
        overlay_w = min(w - 2, 62)
        start_y = max(0, (h - overlay_h) // 2)
        start_x = max(0, (w - overlay_w) // 2)

        # Title bar
        title = f" Deploying: {selected_name} "
        try:
            stdscr.addstr(start_y, start_x, "┌" + "─" * (overlay_w - 2) + "┐",
                          curses.color_pair(9) | curses.A_BOLD)
            title_padded = title.center(overlay_w - 2)
            stdscr.addstr(start_y + 1, start_x, "│" + title_padded + "│",
                          curses.color_pair(6) | curses.A_BOLD)
        except curses.error:
            pass

        # Steps
        step_y = start_y + 3
        for i, (label, status, detail) in enumerate(step_results):
            if i >= len(steps):
                break
            if status == "ok":
                sym = "✓"
                attr = curses.color_pair(1) | curses.A_BOLD
            elif status == "fail":
                sym = "✗"
                attr = curses.color_pair(2) | curses.A_BOLD
            elif status == "running":
                sym = "▶"
                attr = curses.color_pair(5) | curses.A_BOLD
            elif status == "skip":
                sym = "○"
                attr = curses.color_pair(11) | curses.A_DIM
            else:
                sym = "○"
                attr = curses.A_NORMAL

            step_line = f"  [{sym}] {label}"
            if detail:
                step_line += f"  {detail}"
            try:
                stdscr.addstr(step_y + i, start_x + 1,
                              step_line[:overlay_w - 3], attr)
            except curses.error:
                pass

        # Progress bar
        completed = sum(1 for _, s, _ in step_results if s in ("ok", "skip"))
        total = len(step_results)
        pct = int(completed / total * 100) if total else 0
        bar_w = overlay_w - 8
        filled = int(bar_w * pct / 100)
        bar = "█" * filled + "░" * (bar_w - filled)
        bar_line = f"  [{bar}] {pct}%"
        try:
            stdscr.addstr(step_y + total + 1, start_x + 1,
                          bar_line[:overlay_w - 3], curses.color_pair(3))
        except curses.error:
            pass

        # Engine info
        try:
            stdscr.addstr(step_y + total + 3, start_x + 1,
                          f"  Engine: {engine}  Port: {target_port}", curses.A_DIM)
        except curses.error:
            pass

        # Cancel hint
        try:
            stdscr.addstr(h - 1, 0, "  Press [Esc] to cancel  " * 3, curses.A_DIM)
        except curses.error:
            pass

        stdscr.refresh()

    # ── Execute steps ──
    cancelled = False
    for i, (label, func) in enumerate(steps):
        step_results.append((label, "running", ""))
        render_overlay()

        try:
            func()
            step_results[i] = (label, "ok", "")
        except Exception as e:
            detail = str(e)[:50]
            step_results[i] = (label, "fail", detail)
            render_overlay()
            # Show error and wait
            stdscr.clear()
            err_y = h // 2 - 2
            err_w = min(w - 4, 60)
            try:
                stdscr.addstr(err_y, 2, "✗ Deploy Failed",
                              curses.color_pair(2) | curses.A_BOLD)
                stdscr.addstr(err_y + 1, 4, f"Step: {label}", curses.A_BOLD)
                stdscr.addstr(err_y + 2, 4, f"Error: {detail}", curses.color_pair(2))
                stdscr.addstr(err_y + 4, 2, "Press [Esc] to return", curses.A_DIM)
            except curses.error:
                pass
            stdscr.refresh()
            while True:
                key = stdscr.getch()
                if key == 27:
                    break
            return 1

        render_overlay()

    # ── Success ──
    stdscr.clear()
    ok_y = h // 2 - 2
    try:
        stdscr.addstr(ok_y, max(0, (w - 30) // 2),
                      "✓ Deploy Complete",
                      curses.color_pair(1) | curses.A_BOLD)
        stdscr.addstr(ok_y + 1, max(0, (w - 40) // 2),
                      f"{selected_name} is now running on port {target_port}",
                      curses.color_pair(1))
        stdscr.addstr(ok_y + 3, max(0, (w - 30) // 2),
                      "Press [Esc] to return", curses.A_DIM)
    except curses.error:
        pass
    stdscr.refresh()

    while True:
        key = stdscr.getch()
        if key == 27:
            break

    return 0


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
    node_selected = 0  # Interactive node index
    last_refresh = 0
    # 第一屏不等探测：探测在后台线程跑，UI 先用占位符画出来。
    # 模型正在 load_weight / 代理不健康时，一轮探测要 8 s（实测）——
    # 同步等它就是「打开 TUI 要接近 30 秒」的根因。
    hub = StatusHub(profiles, defaults).start()
    status, gpu, gpu_data, topology = {}, "", {}, dict(StatusHub.EMPTY_TOPOLOGY)

    while True:
        now = time.time()
        # 每 2 秒向后台要一轮新数据（立即返回）。所有阻塞 I/O 都在
        # StatusHub 的线程里，渲染线程只读快照 —— 按键不再等网络。
        if now - last_refresh > 2:
            hub.request_refresh()
            last_refresh = now
        snap = hub.snapshot()
        status, gpu, gpu_data, topology = hub.view()

        h, w = stdscr.getmaxyx()
        if h < 8 or w < 40:
            stdscr.addstr(0, 0, "Terminal too small. Resize and retry.")
            stdscr.refresh()
            continue

        # ── Render topology as default view ──
        nodes = build_interactive_nodes(topology, gpu)
        node_selected = min(node_selected, len(nodes) - 1)

        # Add GPU + active info to topology header
        render_topology(stdscr, topology, gpu=gpu, status=status, profiles=profiles,
                        defaults=defaults, profile_names=profile_names, gpu_data=gpu_data)

        # Node navigation bar (above footer)
        render_node_bar(stdscr, nodes, node_selected, h - 2, w)

        # Footer
        footer = "[P] deploy    [s] status    [r] refresh    [Esc] quit"
        if snap["gen"] == 0:
            footer += "   采集中…"
        elif now - snap["at"] > 10:
            # 采集线程卡住/后端不回话时，明确说「数据旧了」，别假装一切正常
            footer += f"   数据滞后 {int(now - snap['at'])}s"
        try:
            stdscr.addstr(h - 1, 0, (footer + " " * 20)[:w - 1], curses.A_DIM)
        except curses.error:
            pass

        stdscr.refresh()

        # Input
        key = stdscr.getch()
        if key == 27:  # Escape
            break
        elif key in (curses.KEY_LEFT, curses.KEY_UP, ord('h'), ord('a')):
            # Navigate nodes left
            if node_selected > 0:
                node_selected -= 1
        elif key in (curses.KEY_RIGHT, curses.KEY_DOWN, ord('l'), ord('d')):
            # Navigate nodes right
            if node_selected < len(nodes) - 1:
                node_selected += 1
        elif key == ord('\n') or key == ord(' '):
            # Enter on a node — open action menu or agents submenu
            node = nodes[node_selected]
            if node["type"] == "agents":
                # Open agents submenu
                result = render_agents_menu(stdscr, node["agents"])
                if result is not None:
                    agent_idx, action = result
                    agent = node["agents"][agent_idx]
                    if action:
                        execute_agent_action(agent, action, stdscr)
                        # Refresh status after action
                        hub.request_refresh()
                        hub.wait_for_next(timeout=1.5)   # 有界：只为了让界面立刻反映结果
                        last_refresh = 0
                stdscr.clear()
                stdscr.keypad(True)
                stdscr.timeout(300)
            else:
                action = render_node_action_menu(stdscr, node)
                if action:
                    execute_node_action(node, action, stdscr)
                    # Refresh status after action
                    hub.request_refresh()
                    hub.wait_for_next(timeout=1.5)   # 有界：只为了让界面立刻反映结果
                    last_refresh = 0
                stdscr.clear()
                stdscr.keypad(True)
                stdscr.timeout(300)
        elif key == ord('P'):  # Profile list overlay (deploy/stop/offload)
            result = render_profile_selector(stdscr, profile_names, profiles, defaults,
                                            status, selected, stdscr)
            if result is not None:
                chosen, action = result
                selected = chosen
                if action == "deploy":
                    deploy_with_progress(profile_names[selected], profiles, defaults, stdscr)
                elif action == "stop":
                    stop_profile(profile_names[selected], profiles[profile_names[selected]])
                elif action == "offload":
                    stop_profile(profile_names[selected], profiles[profile_names[selected]])
                    # Prevent watchdog from auto-restoring
                    with open("/tmp/.deploy-desired-state", "w") as f:
                        f.write("offloaded")
                # Reload after any action
                defaults, profiles = load_profiles()
                profile_names = list(profiles.keys())
                selected = min(selected, len(profile_names) - 1)
                hub.rebind(profiles, defaults)
                last_refresh = 0
            stdscr.clear()
            stdscr.keypad(True)
            stdscr.timeout(300)
        elif key == ord('R'):  # Reset all
            success, msg = reset_all_overlay(stdscr)
            hub.request_refresh()
            hub.wait_for_next(timeout=1.5)   # 有界：只为了让界面立刻反映结果
            last_refresh = 0
            stdscr.clear()
            stdscr.keypad(True)
            stdscr.timeout(300)
        elif key == ord('r'):  # Force refresh
            hub.request_refresh()
            hub.wait_for_next(timeout=1.5)
            last_refresh = time.time()
            stdscr.clear()
        elif key == ord('s'):  # Status
            curses.endwin()
            subprocess.call(["python3", str(CONFIG_PATH.parent / "deploy"), "status"])
            input("Press Enter to return...")
            stdscr.clear()
            stdscr.keypad(True)
            stdscr.timeout(300)
            hub.request_refresh()
            hub.wait_for_next(timeout=1.5)
            last_refresh = time.time()

    # 退出前停掉采集线程：线程池线程在解释器退出时会被 join，一轮探测在飞时
    # 会白等最多一个 3 s 超时。stop() 不等待在飞的那一轮。
    hub.stop()


# ==============================================================================
# Interactive Topology — Node Navigation + Action Menu
# ==============================================================================

def build_interactive_nodes(topology, gpu):
    """Build list of interactive nodes from topology data for navigation."""
    nodes = []

    # GPU node
    gpu_ok = gpu and "unknown" not in (gpu or "")
    gpu_detail = gpu or "GPU: unknown"
    nodes.append({
        "name": "GPU",
        "type": "gpu",
        "ok": gpu_ok,
        "pending": not gpu,
        "detail": gpu_detail,
        "actions": ["info", "reset"],
    })

    # vLLM node
    vv = topology.get("vllm") or {}
    nodes.append({
        "name": "Basalt" if vv.get("engine") == "basalt" else "vLLM",
        "type": "vllm",
        "ok": vv.get("ok"),
        "pending": bool(vv.get("pending")),
        "detail": vv.get("detail", "") or vv.get("error", ""),
        "port": VLLM_PORT,
        "actions": ["reset", "offload", "close"],
    })

    # LiteLLM node
    ll = topology.get("litellm") or {}
    nodes.append({
        "name": "LiteLLM",
        "type": "litellm",
        "ok": ll.get("ok"),
        "pending": bool(ll.get("pending")),
        "detail": ll.get("detail", "") or ll.get("error", ""),
        "port": LITELLM_PORT,
        "actions": ["reset", "close"],
    })

    # Agents as a single group node
    agents = topology.get("agents") or []
    agent_count = len(agents)
    running_count = sum(1 for a in agents if a.get("running"))
    nodes.append({
        "name": f"Agents ({running_count}/{agent_count})",
        "type": "agents",
        "ok": running_count > 0,
        "pending": agent_count == 0,
        "detail": f"{running_count} running, {agent_count - running_count} idle",
        "agents": agents,
        "actions": ["status", "restart_all", "kill_all"],
    })

    return nodes


def render_agents_menu(stdscr, agents):
    """Render agents submenu. Returns (agent_index, action) or None if cancelled."""
    h, w = stdscr.getmaxyx()
    overlay_h = min(len(agents) + 8, h - 2)
    overlay_w = min(w - 4, 75)
    start_y = max(0, (h - overlay_h) // 2)
    start_x = max(0, (w - overlay_w) // 2)

    selected = 0
    while True:
        stdscr.clear()

        # Title
        try:
            stdscr.addstr(start_y, start_x, "┌" + "─" * (overlay_w - 2) + "┐",
                          curses.color_pair(9) | curses.A_BOLD)
            title = " Agents — Submenu ".center(overlay_w - 2)
            stdscr.addstr(start_y + 1, start_x, "│" + title + "│",
                          curses.color_pair(6) | curses.A_BOLD)
            stdscr.addstr(start_y + 2, start_x, "└" + "─" * (overlay_w - 2) + "┘",
                          curses.color_pair(9))
        except curses.error:
            pass

        # Agent list
        for i, agent in enumerate(agents):
            a_ok = agent.get("running")
            sym = "●" if a_ok else "○"
            color = curses.color_pair(1) if a_ok else curses.color_pair(2)
            name = agent["name"]
            detail = f"PID {agent.get('pid', '?')}" if a_ok else "idle"
            line = f"  {sym} {name:<16} {detail}"
            if i == selected:
                color |= curses.A_REVERSE | curses.A_BOLD
            y = start_y + 4 + i
            if y < h - 1:
                try:
                    stdscr.addstr(y, start_x, line[:overlay_w - 1], color)
                except curses.error:
                    pass

        # Footer
        footer = "[↑↓] navigate  [Enter] action  [Esc] back"
        try:
            stdscr.addstr(h - 1, max(0, (w - len(footer)) // 2),
                          footer, curses.A_DIM)
        except curses.error:
            pass

        stdscr.refresh()

        key = stdscr.getch()
        if key == curses.KEY_UP and selected > 0:
            selected -= 1
        elif key == curses.KEY_DOWN and selected < len(agents) - 1:
            selected += 1
        elif key == ord('\n') or key == ord(' '):
            return selected, render_agent_action_menu(stdscr, agents[selected])
        elif key == 27:
            return None


def render_agent_action_menu(stdscr, agent):
    """Render action menu for an agent. Returns action string or None."""
    h, w = stdscr.getmaxyx()
    a_ok = agent.get("running")
    name = agent["name"]

    # Build action list based on running state
    actions = []
    if a_ok:
        actions.append(("Restart", "r", "Restart this agent"))
        actions.append(("Stop", "s", "Stop this agent"))
        actions.append(("Info", "i", "Show detailed status"))
    else:
        actions.append(("Launch", "l", "Launch this agent (infer)"))
        actions.append(("Info", "i", "Show install details"))

    overlay_h = len(actions) + 7
    overlay_w = min(w - 4, 55)
    start_y = max(0, (h - overlay_h) // 2)
    start_x = max(0, (w - overlay_w) // 2)

    selected = 0
    while True:
        stdscr.clear()

        # Title
        try:
            stdscr.addstr(start_y, start_x, "┌" + "─" * (overlay_w - 2) + "┐",
                          curses.color_pair(9) | curses.A_BOLD)
            title = f" {name} ".center(overlay_w - 2)
            stdscr.addstr(start_y + 1, start_x, "│" + title + "│",
                          curses.color_pair(6) | curses.A_BOLD)
            stdscr.addstr(start_y + 2, start_x, "└" + "─" * (overlay_w - 2) + "┘",
                          curses.color_pair(9))
        except curses.error:
            pass

        # Status
        if a_ok:
            status_sym = "● running"
            status_color = curses.color_pair(1)
            status_detail = f"PID {agent.get('pid', '?')}"
        else:
            status_sym = "○ stopped"
            status_color = curses.color_pair(2)
            status_detail = "idle"
        try:
            stdscr.addstr(start_y + 3, start_x + 2,
                          f"Status: {status_sym}  {status_detail}",
                          status_color | curses.A_BOLD)
        except curses.error:
            pass

        # Action list
        for i, (label, key_hint, desc) in enumerate(actions):
            line = f"  [{key_hint}] {label}  — {desc}"
            if i == selected:
                attr = curses.A_REVERSE | curses.A_BOLD
            else:
                attr = curses.A_NORMAL
            try:
                stdscr.addstr(start_y + 5 + i, start_x + 1,
                              line[:overlay_w - 2], attr)
            except curses.error:
                pass

        # Footer
        footer = " ↑↓ navigate  Enter: execute  Esc: cancel"
        try:
            stdscr.addstr(h - 1, max(0, (w - len(footer)) // 2),
                          footer, curses.A_DIM)
        except curses.error:
            pass

        stdscr.refresh()

        key = stdscr.getch()
        if key == curses.KEY_UP and selected > 0:
            selected -= 1
        elif key == curses.KEY_DOWN and selected < len(actions) - 1:
            selected += 1
        elif key == ord('\n') or key == ord(' '):
            return actions[selected][0].lower()
        elif key == 27:
            return None
        # Quick keys
        elif key in [ord(a[1]) for a in actions]:
            idx = [a[1] for a in actions].index(chr(key))
            return actions[idx][0].lower()


def render_node_bar(stdscr, nodes, selected, y, w):
    """Render the interactive node navigation bar."""
    # Build node labels with status indicator
    parts = []
    for i, node in enumerate(nodes):
        # 三态：… 未知（还没采到） / ● 正常 / ○ 停
        sym = "…" if node.get("pending") else ("●" if node["ok"] else "○")
        label = f"{sym} {node['name']}"
        if i == selected:
            parts.append(f"[{label}]")
        else:
            parts.append(f" {label} ")

    bar = "  ".join(parts)
    hint = " ←→/hl navigate  Enter: action  [R] reset-all  [P] deploy  [Esc] quit"
    line = bar + hint
    try:
        stdscr.addstr(y, 0, (line + " " * 20)[:w - 1], curses.color_pair(3) | curses.A_BOLD)
    except curses.error:
        pass


def render_node_action_menu(stdscr, node):
    """Render a popup menu of actions for a topology node. Returns action string or None."""
    h, w = stdscr.getmaxyx()
    actions = node["actions"]
    overlay_h = len(actions) + 5
    overlay_w = min(w - 4, 50)
    start_y = max(0, (h - overlay_h) // 2)
    start_x = max(0, (w - overlay_w) // 2)

    selected = 0
    while True:
        stdscr.clear()

        # Title
        title = f" {node['name']} — Actions "
        try:
            stdscr.addstr(start_y, start_x, "┌" + "─" * (overlay_w - 2) + "┐",
                          curses.color_pair(9) | curses.A_BOLD)
            title_padded = title.center(overlay_w - 2)
            stdscr.addstr(start_y + 1, start_x, "│" + title_padded + "│",
                          curses.color_pair(6) | curses.A_BOLD)
            stdscr.addstr(start_y + 2, start_x, "└" + "─" * (overlay_w - 2) + "┘",
                          curses.color_pair(9))
        except curses.error:
            pass

        # Status line
        status_sym = "● OK" if node["ok"] else "○ DOWN"
        status_color = curses.color_pair(1) if node["ok"] else curses.color_pair(2)
        try:
            stdscr.addstr(start_y + 3, start_x + 2,
                          f"Status: {status_sym}  {node.get('detail', '')}",
                          status_color)
        except curses.error:
            pass

        # Action list
        action_labels = {
            "reset": ("Reset", "Restart service and verify health"),
            "offload": ("Offload", "Unload model from GPU, free VRAM"),
            "close": ("Close", "Stop process without restarting"),
            "info": ("Info", "Show detailed status"),
            "status": ("Status", "View agents submenu"),
            "restart_all": ("Restart All", "Restart all running agents"),
            "kill_all": ("Kill All", "Stop all running agents"),
        }

        for i, action in enumerate(actions):
            label, desc = action_labels.get(action, (action, ""))
            line = f"  [{action[0].upper()}] {label}"
            if desc:
                line += f"  — {desc}"
            if i == selected:
                attr = curses.A_REVERSE | curses.A_BOLD
            else:
                attr = curses.A_NORMAL
            try:
                stdscr.addstr(start_y + 5 + i, start_x + 1,
                              line[:overlay_w - 2], attr)
            except curses.error:
                pass

        # Footer
        footer = " ↑↓ navigate  Enter: execute  Esc: cancel"
        try:
            stdscr.addstr(h - 1, max(0, (w - len(footer)) // 2),
                          footer, curses.A_DIM)
        except curses.error:
            pass

        stdscr.refresh()

        key = stdscr.getch()
        if key == curses.KEY_UP and selected > 0:
            selected -= 1
        elif key == curses.KEY_DOWN and selected < len(actions) - 1:
            selected += 1
        elif key == ord('\n') or key == ord(' '):
            # For agents group, always open submenu first
            if node["type"] == "agents":
                return None  # Will be handled by main loop
            return actions[selected]
        elif key == 27:
            return None
        # Quick keys: first letter of action
        elif key in [ord(a[0]) for a in actions]:
            if node["type"] == "agents":
                return None  # Will be handled by main loop
            idx = [a[0] for a in actions].index(chr(key))
            return actions[idx]


def execute_agent_action(agent, action, stdscr):
    """Execute an agent action with progress overlay. Returns (success, message)."""
    h, w = stdscr.getmaxyx()
    name = agent["name"]
    pgrep = None
    binary = None
    # Find matching agent definition
    for a_name, pattern, path in AGENTS:
        if a_name == name:
            pgrep = pattern
            binary = path
            break

    def show_overlay(step, detail, status="running"):
        stdscr.clear()
        overlay_h = 8
        overlay_w = min(w - 2, 58)
        start_y = max(0, (h - overlay_h) // 2)
        start_x = max(0, (w - overlay_w) // 2)

        sym = {"ok": "✓", "fail": "✗", "running": "▶", "skip": "○"}
        color = {"ok": 1, "fail": 2, "running": 5, "skip": 11}

        try:
            stdscr.addstr(start_y, start_x, "┌" + "─" * (overlay_w - 2) + "┐",
                          curses.color_pair(9) | curses.A_BOLD)
            title = f" {name} — {action} "
            stdscr.addstr(start_y + 1, start_x, "│" + title.center(overlay_w - 2) + "│",
                          curses.color_pair(6) | curses.A_BOLD)
            stdscr.addstr(start_y + 2, start_x, "└" + "─" * (overlay_w - 2) + "┘",
                          curses.color_pair(9))
            stdscr.addstr(start_y + 4, start_x + 2,
                          f"[{sym.get(status, '?')}] {step}",
                          curses.color_pair(color.get(status, 0)) | curses.A_BOLD)
            if detail:
                stdscr.addstr(start_y + 5, start_x + 4,
                              detail[:overlay_w - 6], curses.A_DIM)
        except curses.error:
            pass
        stdscr.refresh()

    try:
        if action == "restart":
            show_overlay("Stopping agent...", "")
            if pgrep:
                pid = process_running(pgrep)
                if pid:
                    os.kill(int(pid), 15)
                    time.sleep(2)
            show_overlay("Starting agent...", "")
            if binary:
                subprocess.Popen(
                    [binary, "--model", "local/Qwen3.6-27B-FP8"],
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL)
                time.sleep(3)
                new_pid = process_running(pgrep or "")
                if new_pid:
                    show_overlay("Restart complete", f"PID {new_pid}", "ok")
                else:
                    show_overlay("Restart partial", "Started but process not found", "fail")
                    time.sleep(2)
                    return False, "Process not found after restart"
            else:
                show_overlay("Restart failed", "No binary path configured", "fail")
                time.sleep(2)
                return False, "No binary path configured"
            time.sleep(1)
            return True, f"{name} restarted"

        elif action == "stop":
            show_overlay("Stopping agent...", "")
            if pgrep:
                pid = process_running(pgrep)
                if pid:
                    os.kill(int(pid), 15)
                    time.sleep(2)
                    show_overlay("Agent stopped", "", "ok")
                else:
                    show_overlay("Agent stopped", "Already stopped", "skip")
            else:
                show_overlay("Stop failed", "No pgrep pattern configured", "fail")
                time.sleep(2)
                return False, "No pgrep pattern configured"
            time.sleep(1)
            return True, f"{name} stopped"

        elif action == "launch":
            show_overlay("Launching agent (infer)...", "")
            if binary:
                subprocess.Popen(
                    [binary, "--model", "local/Qwen3.6-27B-FP8"],
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL)
                time.sleep(3)
                new_pid = process_running(pgrep or "")
                if new_pid:
                    show_overlay("Agent launched", f"PID {new_pid}", "ok")
                else:
                    show_overlay("Launch partial", "Started but process not found", "fail")
                    time.sleep(2)
                    return False, "Process not found after launch"
            else:
                show_overlay("Launch failed", "No binary path configured", "fail")
                time.sleep(2)
                return False, "No binary path configured"
            time.sleep(1)
            return True, f"{name} launched"

        elif action == "info":
            show_overlay(f"Agent: {name}", "", "running")
            a_ok = agent.get("running")
            if a_ok:
                info_lines = [
                    f"Status: running",
                    f"PID: {agent.get('pid', '?')}",
                    f"Binary: {binary or 'N/A'}",
                ]
            else:
                info_lines = [
                    f"Status: stopped",
                    f"Binary: {binary or 'N/A'}",
                    f"Installed: {'Yes' if (binary and os.path.isfile(binary)) else 'Unknown'}",
                ]
            info_text = "  ".join(info_lines)
            show_overlay("Agent Info", info_text[:50], "ok")
            time.sleep(3)
            return True, info_text

    except subprocess.TimeoutExpired:
        show_overlay("Timeout", "Action timed out", "fail")
        time.sleep(2)
        return False, "Timeout"
    except Exception as e:
        show_overlay("Error", str(e)[:50], "fail")
        time.sleep(2)
        return False, str(e)

    return True, "Complete"


def backend_action_cli():
    """Keep Basalt resets on the selected backend, including after stop frees 9070."""
    _, profiles = load_profiles()
    for cfg in profiles.values():
        if cfg.get("engine") == "basalt" and process_running(cfg.get("pgrep_pattern")):
            return os.path.expanduser(cfg["start_script"])
    return "vllm_fp8"


def execute_node_action(node, action, stdscr):
    """Execute a node action with a progress overlay. Returns (success, message)."""
    h, w = stdscr.getmaxyx()
    REPO = "/home/xuefeiz2/deploy"

    def show_overlay(step, detail, status="running"):
        stdscr.clear()
        overlay_h = 8
        overlay_w = min(w - 2, 58)
        start_y = max(0, (h - overlay_h) // 2)
        start_x = max(0, (w - overlay_w) // 2)

        sym = {"ok": "✓", "fail": "✗", "running": "▶", "skip": "○"}
        color = {"ok": 1, "fail": 2, "running": 5, "skip": 11}

        try:
            stdscr.addstr(start_y, start_x, "┌" + "─" * (overlay_w - 2) + "┐",
                          curses.color_pair(9) | curses.A_BOLD)
            title = f" {node['name']} — {action} "
            stdscr.addstr(start_y + 1, start_x, "│" + title.center(overlay_w - 2) + "│",
                          curses.color_pair(6) | curses.A_BOLD)
            stdscr.addstr(start_y + 2, start_x, "└" + "─" * (overlay_w - 2) + "┘",
                          curses.color_pair(9))
            stdscr.addstr(start_y + 4, start_x + 2,
                          f"[{sym.get(status, '?')}] {step}",
                          curses.color_pair(color.get(status, 0)) | curses.A_BOLD)
            if detail:
                stdscr.addstr(start_y + 5, start_x + 4,
                              detail[:overlay_w - 6], curses.A_DIM)
        except curses.error:
            pass
        stdscr.refresh()

    try:
        if node["type"] == "vllm":
            backend_cli = backend_action_cli()
        if action == "reset":
            if node["type"] == "vllm":
                show_overlay("Stopping backend...", "")
                subprocess.run([backend_cli, "stop"], capture_output=True, timeout=60)
                time.sleep(3)

                show_overlay("Starting backend...", "")
                r = subprocess.run([backend_cli, "start"], capture_output=True, text=True, timeout=300)
                if r.returncode != 0:
                    show_overlay("Start failed", r.stderr[:50], "fail")
                    time.sleep(2)
                    return False, r.stderr[:100]

                show_overlay("Verifying health...", "")
                time.sleep(5)
                ok = check_http_health(f"http://localhost:{VLLM_PORT}/v1/models")[0]
                if ok:
                    show_overlay("Reset complete", "Backend is healthy", "ok")
                else:
                    show_overlay("Reset partial", "Started but health check failed", "fail")
                    time.sleep(2)
                    return False, "Health check failed after restart"
                time.sleep(1)
                return True, "Backend reset successfully"

            elif node["type"] == "litellm":
                show_overlay("Regenerating config...", "")
                subprocess.run(
                    ["python3", f"{REPO}/proxy-switch/core/generate-litellm-config.py",
                     "--port", "9070",
                     "--template", f"{REPO}/proxy-switch/litellm-proxy-config.template.yaml",
                     "--output", f"{REPO}/proxy-switch/litellm-proxy-config.yaml",
                     "--timeout", "10"],
                    capture_output=True, timeout=15)

                show_overlay("Restarting LiteLLM via systemctl...", "")
                r = subprocess.run(
                    ["systemctl", "--user", "restart", "cc-switch-proxy.service"],
                    capture_output=True, text=True, timeout=30)
                if r.returncode != 0:
                    show_overlay("Start failed", r.stderr[:50], "fail")
                    time.sleep(2)
                    return False, r.stderr[:100]

                show_overlay("Verifying health...", "")
                ok, _, _ = wait_for_health(
                    f"http://localhost:{LITELLM_PORT}/health",
                    headers=LITELLM_HEADERS,
                    max_wait=8, interval=1)
                if ok:
                    show_overlay("Reset complete", "LiteLLM is healthy", "ok")
                else:
                    show_overlay("Reset partial", "Started but health check failed", "fail")
                    time.sleep(2)
                    return False, "Health check failed after restart"
                time.sleep(1)
                return True, "LiteLLM reset successfully"

            elif node["type"] == "gpu":
                show_overlay("Resetting GPU...", "")
                r = subprocess.run(["nvidia-smi", "reset"],
                                   capture_output=True, text=True, timeout=30)
                if r.returncode == 0:
                    show_overlay("GPU reset complete", "", "ok")
                else:
                    show_overlay("GPU reset failed", r.stderr[:50], "fail")
                    time.sleep(2)
                    return False, r.stderr[:100]
                time.sleep(1)
                return True, "GPU reset successfully"

        elif action == "restart_all":
            show_overlay("Restarting all agents...", "")
            restarted = 0
            for a_name, pgrep, binary in AGENTS:
                pid = process_running(pgrep)
                if pid:
                    os.kill(int(pid), 15)
                    time.sleep(1)
                if binary:
                    subprocess.Popen(
                        [binary, "--model", "local/Qwen3.6-27B-FP8"],
                        start_new_session=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL)
                    restarted += 1
            time.sleep(3)
            show_overlay(f"Restarted {restarted} agents", "", "ok")
            time.sleep(1)
            return True, f"Restarted {restarted} agents"

        elif action == "kill_all":
            show_overlay("Stopping all agents...", "")
            stopped = 0
            for a_name, pgrep, binary in AGENTS:
                pid = process_running(pgrep)
                if pid:
                    os.kill(int(pid), 15)
                    stopped += 1
                    time.sleep(1)
            show_overlay(f"Stopped {stopped} agents", "", "ok")
            time.sleep(1)
            return True, f"Stopped {stopped} agents"

        elif action == "offload":
            show_overlay("Offloading model...", "")
            subprocess.run([backend_cli, "stop"], capture_output=True, timeout=60)
            time.sleep(5)

            # Verify GPU memory released
            r = subprocess.run(
                ["nvidia-smi", "--query-gpu=memory.used",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10)
            mem = r.stdout.strip()[:10]

            # Clear port
            subprocess.run(["fuser", "-k", f"{VLLM_PORT}/tcp"],
                           capture_output=True, timeout=10)
            subprocess.run(["fuser", "-k", f"{LITELLM_PORT}/tcp"],
                           capture_output=True, timeout=10)

            # Update desired state
            with open("/tmp/.deploy-desired-state", "w") as f:
                f.write("offloaded")

            show_overlay("Offload complete", f"GPU memory: {mem}MB", "ok")
            time.sleep(1)
            return True, f"Model offloaded, GPU memory: {mem}MB"

        elif action == "close":
            if node["type"] == "vllm":
                show_overlay("Stopping backend...", "")
                subprocess.run([backend_cli, "stop"], capture_output=True, timeout=60)
                # Update desired state
                with open("/tmp/.deploy-desired-state", "w") as f:
                    f.write("stopped")
                show_overlay("Backend stopped", "", "ok")
                time.sleep(1)
                return True, "Backend stopped"

            elif node["type"] == "litellm":
                show_overlay("Stopping LiteLLM...", "")
                subprocess.run(["fuser", "-k", f"{LITELLM_PORT}/tcp"],
                               capture_output=True, timeout=10)
                show_overlay("LiteLLM stopped", "", "ok")
                time.sleep(1)
                return True, "LiteLLM stopped"

        elif action == "info":
            if node["type"] == "gpu":
                show_overlay("GPU Info", "", "running")
                r = subprocess.run(
                    ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,"
                     "utilization.gpu,temperature.gpu",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=10)
                info = r.stdout.strip().replace(",", ", ")
                show_overlay("GPU Info", info[:50], "ok")
                time.sleep(3)
                return True, info

            elif node["type"] == "agent":
                show_overlay(f"Agent: {node['name']}", node.get("detail", ""), "ok")
                time.sleep(3)
                return True, node.get("detail", "")

            else:
                show_overlay(f"Info: {node['name']}", node.get("detail", ""), "ok")
                time.sleep(2)
                return True, node.get("detail", "")

    except subprocess.TimeoutExpired:
        show_overlay("Timeout", "Action timed out", "fail")
        time.sleep(2)
        return False, "Timeout"
    except Exception as e:
        show_overlay("Error", str(e)[:50], "fail")
        time.sleep(2)
        return False, str(e)

    return True, "Complete"


def reset_all_overlay(stdscr):
    """Reset full stack (vLLM → proxy → verify) with progress overlay. Returns (success, message)."""
    REPO = "/home/xuefeiz2/deploy"

    h, w = stdscr.getmaxyx()
    backend_cli = backend_action_cli()
    steps = [
        ("Stopping all services", lambda: subprocess.run([backend_cli, "stop"], capture_output=True, timeout=60)),
        ("Clearing ports", lambda: (
            subprocess.run(["fuser", "-k", f"{VLLM_PORT}/tcp"], capture_output=True, timeout=10),
            subprocess.run(["fuser", "-k", f"{LITELLM_PORT}/tcp"], capture_output=True, timeout=10)
        )),
        ("Starting backend", lambda: subprocess.run([backend_cli, "start"], capture_output=True, text=True, timeout=300)),
        ("Verifying backend health", lambda: check_http_health(f"http://localhost:{VLLM_PORT}/v1/models")),
        ("Verifying proxy health", lambda: wait_for_health(
            f"http://localhost:{LITELLM_PORT}/health",
            headers=LITELLM_HEADERS,
            max_wait=8, interval=1)),
    ]

    for i, (label, func) in enumerate(steps):
        def show_step(j, status="running", detail=""):
            stdscr.clear()
            overlay_h = 10
            overlay_w = min(w - 2, 58)
            start_y = max(0, (h - overlay_h) // 2)
            start_x = max(0, (w - overlay_w) // 2)

            try:
                stdscr.addstr(start_y, start_x, "┌" + "─" * (overlay_w - 2) + "┐",
                              curses.color_pair(9) | curses.A_BOLD)
                stdscr.addstr(start_y + 1, start_x,
                              "│" + " Reset All — Restart Full Stack ".center(overlay_w - 2) + "│",
                              curses.color_pair(6) | curses.A_BOLD)
                stdscr.addstr(start_y + 2, start_x, "└" + "─" * (overlay_w - 2) + "┘",
                              curses.color_pair(9))

                for k in range(len(steps)):
                    if k < i:
                        sym, color = "✓", 1
                    elif k == i:
                        sym, color = "▶" if status == "running" else ("✗" if status == "fail" else "✓"), \
                                     5 if status == "running" else (2 if status == "fail" else 1)
                    else:
                        sym, color = "○", 11
                    line = f"  [{sym}] {steps[k][0]}"
                    try:
                        stdscr.addstr(start_y + 4 + k, start_x + 1,
                                      line[:overlay_w - 3],
                                      curses.color_pair(color) | curses.A_BOLD)
                    except curses.error:
                        pass
            except curses.error:
                pass
            stdscr.refresh()

        show_step(i, "running")

        try:
            result = func()
            # For health checks, result is (ok, data, err)
            if isinstance(result, tuple) and len(result) == 3:
                ok = result[0]
            elif hasattr(result, 'returncode'):
                ok = result.returncode == 0
            else:
                ok = True

            if not ok:
                show_step(i, "fail")
                time.sleep(1)
                return False, f"Failed at step: {label}"
        except subprocess.TimeoutExpired:
            show_step(i, "fail")
            time.sleep(1)
            return False, f"Timeout at step: {label}"
        except Exception as e:
            show_step(i, "fail")
            time.sleep(1)
            return False, f"Error at step: {label}: {str(e)[:50]}"

        # For vLLM start, wait for it to load
        if label == "Starting backend":
            time.sleep(5)

    # Update desired state
    with open("/tmp/.deploy-desired-state", "w") as f:
        f.write("running")

    show_step(len(steps) - 1, "ok")
    time.sleep(1)
    return True, "Full stack reset complete"


if __name__ == "__main__":
    # Reduce ESC delay so Escape key responds quickly
    os.environ["ESCDELAY"] = "25"
    try:
        curses.wrapper(main)
    except KeyboardInterrupt:
        pass  # Ctrl+C to quit

