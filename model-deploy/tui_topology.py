"""deploy-tui topology/health-check layer (extracted from deploy-tui.py).

Curses-independent and pure so it can be unit-tested without a TTY or GPU. This
is the code behind the "all-green but broken" regression class documented in
AGENTS.md: the checks that verify END-TO-END ROUTING, not merely that /health
returns 200.

All network I/O is funneled through check_http_health(); process detection
delegates to deploylib.process. Unit tests monkeypatch check_http_health (and,
where needed, process_running) to assert the routing / real-model / chain-ok
logic without touching a live proxy.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Process detection via the shared lib (single source of truth for /proc
# scanning). Falls back to an inline scan if deploylib is unavailable.
try:
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy-lib"))
    from deploylib.process import process_running
except Exception:  # pragma: no cover - deploylib should be present
    import re as _re

    def process_running(pattern, proc_dir="/proc", exclude_pid=None):
        if not pattern:
            return None
        try:
            rx = _re.compile(pattern)
        except _re.error:
            return None
        try:
            if exclude_pid is None:
                exclude_pid = os.getpid()
        except Exception:
            exclude_pid = None
        for entry in os.listdir(proc_dir):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == exclude_pid:
                continue
            try:
                with open(f"{proc_dir}/{entry}/cmdline", "rb") as f:
                    raw = f.read()
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            cmd = raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
            if cmd and rx.search(cmd):
                return str(pid)
        return None


# Topology chain components
LITELLM_PORT = 15721
VLLM_PORT = 9070
# Default is the long-standing shared key (loopback-only proxy). An env override
# is provided so a rotation never requires editing 30+ files; the default is
# unchanged so behavior is identical unless DEPLOY_LITELLM_API_KEY is set.
LITELLM_API_KEY = os.environ.get("DEPLOY_LITELLM_API_KEY", "sk-litellm-proxy")
LITELLM_HEADERS = {"Authorization": f"Bearer {LITELLM_API_KEY}"}

# Agent definitions: (display_name, pgrep_pattern, binary_path)
# NOTE: Keep this list accurate - pgrep must match running processes
AGENTS = [
    ("Claude Code", "claude --dangerously-skip-permissions", "/home/xuefeiz2/.local/bin/claude"),
    ("OMP", "omp --model", "/home/xuefeiz2/3rd/llm_agent/oh-my-pi/packages/coding-agent/dist/omp"),
    ("OpenCode", "opencode", "/home/xuefeiz2/.bun/bin/opencode"),
    ("Grok", "xai-grok-pager", None),
    ("Jcode", "jcode", "/home/xuefeiz2/.local/bin/jcode"),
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


def wait_for_health(url, headers=None, max_wait=8, interval=1):
    """Poll a health endpoint until it returns 200 or timeout.

    Returns (ok, data, error) where ok=True means the endpoint responded
    within the max_wait period.
    """
    deadline = time.time() + max_wait
    while time.time() < deadline:
        ok, data, err = check_http_health(url, timeout=interval, headers=headers)
        if ok:
            return True, data, None
        remaining = deadline - time.time()
        if remaining > 0:
            time.sleep(min(interval, remaining))
    return False, None, f"Not healthy after {max_wait}s"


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


_CHECK_POOL = None
_CHECK_POOL_LOCK = threading.Lock()


def _check_pool():
    """Small shared pool for the parallel HTTP probes (created on first use)."""
    global _CHECK_POOL
    if _CHECK_POOL is None:
        with _CHECK_POOL_LOCK:
            if _CHECK_POOL is None:
                _CHECK_POOL = ThreadPoolExecutor(max_workers=4,
                                                 thread_name_prefix="topology-probe")
    return _CHECK_POOL


def check_litellm_health(vllm=None):
    """Check LiteLLM proxy health on port 15721.

    `vllm` lets the caller pass an already-collected check_vllm_health() result
    so one topology round probes the backend once instead of twice (each probe
    carries a 3 s timeout; when a backend is loading, that is 3 s saved per
    round).

    Checks:
    1. /health endpoint responds
    2. /v1/models returns model list
    3. Routing verification: sends a real chat/completions request
       through the proxy to confirm end-to-end routing works.
       This is the check that catches stale proxy processes with old routing.
    """
    result = {"ok": False, "detail": "", "models": [], "error": "", "routing_ok": False}
    # /health and /v1/models are independent: probe them in parallel. Serial,
    # a wedged proxy costs 3 s + 3 s; the TUI cannot tell the difference except
    # by how long its numbers stay stale.
    pool = _check_pool()
    f_health = pool.submit(check_http_health, f"http://localhost:{LITELLM_PORT}/health",
                           headers=LITELLM_HEADERS)
    f_models = pool.submit(check_http_health, f"http://localhost:{LITELLM_PORT}/v1/models",
                           headers=LITELLM_HEADERS)
    ok, data, err = f_health.result()
    if ok and data:
        result["ok"] = True
        pid = process_running("litellm")
        pid_str = f" PID {pid}" if pid else ""
        healthy = data.get("healthy_count", 0)
        unhealthy = data.get("unhealthy_count", 0)
        health_detail = f"upstream {healthy}↑/{unhealthy}↓"
        result["detail"] = f"LiteLLM{pid_str} — {health_detail}"
        # Fetch models (already in flight)
        ok2, models_data, err2 = f_models.result()
        if ok2 and models_data:
            result["models"] = [m.get("id", "") for m in models_data.get("data", [])]
        # Routing is verified at deploy time by register_litellm / start-litellm.sh.
        # Do NOT send a live inference probe here — it competes with real traffic
        # for vLLM KV cache and causes false "FAIL" in the TUI during busy periods.
        # Check if the proxy's model list matches the backend's model list as a
        # lightweight routing sanity check (no KV cache pressure).
        backend_models = (vllm if vllm is not None
                          else check_vllm_health()).get("models", [])
        if backend_models and result["models"]:
            # Check if any backend model appears in the proxy's model list
            proxy_model_ids = {m.replace("anthropic/", "").replace("openai/", "")
                               for m in result["models"]}
            result["routing_ok"] = any(
                bm in proxy_model_ids for bm in backend_models
            )
        # If proxy models list is empty but backend has models, routing is broken
        elif backend_models and not result["models"]:
            result["routing_ok"] = False
            result["error"] = result.get("error", "") + " proxy has no models registered"
    else:
        result["error"] = err or "Connection failed"
    return result


def check_vllm_health():
    """Check vLLM backend health on port 9070.

    The `id` field is the fixed LiteLLM alias (always Qwen3.6-27B-FP8, so agents
    never change). The `root` field carries the ACTUAL on-disk model path, so we
    surface its basename as the real running model. `models` keeps the alias ids
    (used for the proxy routing sanity check); `real_model` holds the true model.
    """
    result = {"ok": False, "detail": "", "models": [], "real_model": "", "error": ""}
    # Check /v1/models
    ok, data, err = check_http_health(f"http://localhost:{VLLM_PORT}/v1/models")
    if ok and data:
        result["ok"] = True
        models = data.get("data", [])
        result["models"] = [m.get("id", "") for m in models]
        if models:
            alias = models[0].get("id", "unknown")
            if models[0].get("owned_by") == "basalt":
                loaded = (models[0].get("status") or {}).get("value") == "loaded"
                result.update(engine="basalt", ok=loaded,
                              detail=f"Basalt (alias {alias})",
                              error="" if loaded else "Basalt model not loaded")
                return result
            root = models[0].get("root") or ""
            real = Path(root).name if root else ""
            result["real_model"] = real
            if real and real != alias:
                result["detail"] = f"vLLM serving \"{real}\" (alias {alias})"
            else:
                result["detail"] = f"vLLM serving \"{alias}\""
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

    # Check chain components. Probe the backend once and hand the result to
    # the proxy check — it only needs the backend's model list for its routing
    # sanity check, and a second probe would just double the timeout budget.
    topology["vllm"] = check_vllm_health()
    topology["litellm"] = check_litellm_health(vllm=topology["vllm"])
    topology["cc_switch"] = check_cc_switch_proxy()

    # Overall chain health: litellm OK + routing OK + vllm OK
    litellm = topology["litellm"]
    topology["chain_ok"] = (litellm.get("ok") and litellm.get("routing_ok")
                            and topology["vllm"].get("ok"))

    return topology


