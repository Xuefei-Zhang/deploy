"""Desired-state file shared between the watchdog and the CLI wrappers.

The file is a single line: one of ``running`` | ``stopped`` | ``offloaded``.
It is the contract by which a CLI wrapper tells the watchdog "I stopped this
on purpose, don't auto-restart" vs. "I started it, resume recovery".

This is a faithful Python port of ``common/desired-state.sh``. The path is
injectable so tests can point at a temp file.
"""
from __future__ import annotations

from pathlib import Path
from typing import Union

DEFAULT_STATE_FILE = Path("/tmp/.deploy-desired-state")
VALID_STATES = ("running", "stopped", "offloaded")
DEFAULT_STATE = "running"  # matches desired-state.sh: absent file => running


def get_desired_state(path: Union[str, Path] = DEFAULT_STATE_FILE) -> str:
    """Return the current desired state, or ``running`` if the file is absent."""
    p = Path(path)
    if not p.exists():
        return DEFAULT_STATE
    try:
        val = p.read_text().strip()
    except OSError:
        return DEFAULT_STATE
    return val if val else DEFAULT_STATE


def set_desired_state(
    state: str,
    path: Union[str, Path] = DEFAULT_STATE_FILE,
) -> None:
    """Write the desired state. Silently no-ops on write failure (mirrors the
    shell's ``|| true`` — the state file is best-effort, never fatal)."""
    p = Path(path)
    try:
        p.write_text(state + "\n")
    except OSError:
        pass
