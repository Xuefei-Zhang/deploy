"""deploylib — shared runtime helpers for the deploy/ single-machine LLM topology.

Stdlib-only so it can be imported by the on-demand CLIs (model-deploy/deploy,
model-deploy/deploy-tui.py) and unit-tested in CI without a GPU or a running
systemd. Three small modules:

    process  — /proc/<pid>/cmdline scanning (self-safe, no pgrep false-positives)
    state    — the /tmp/.deploy-desired-state file (watchdog ↔ CLI contract)
    models   — model registry derived from model-deploy/models/*.yaml
"""
from deploylib.process import read_proc_cmdlines, find_pid, process_running
from deploylib.state import get_desired_state, set_desired_state, DEFAULT_STATE_FILE
from deploylib.models import load_models, detect_cli_name, known_cli_names

__all__ = [
    "read_proc_cmdlines",
    "find_pid",
    "process_running",
    "get_desired_state",
    "set_desired_state",
    "DEFAULT_STATE_FILE",
    "load_models",
    "detect_cli_name",
    "known_cli_names",
]
