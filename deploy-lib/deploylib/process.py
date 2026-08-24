"""/proc/<pid>/cmdline scanning shared by the deploy CLIs.

Why not `pgrep -f`? A pattern passed to `pgrep -f` (or run through a shell /
agent wrapper) appears in pgrep's OWN argv and the invoking shell's argv, so
it matches itself — a false positive. Worse, a short pattern that is a
substring of a SIBLING model's path (Qwen3.8-27B ⊂ Qwen3.8-27B-FP8) matches
the wrong process. This module reads /proc directly and matches in Python
memory, so neither hazard applies.

Everything is path-injectable (`proc_dir=`) so the pure logic is unit-testable
against a fixture directory on disk.
"""
from __future__ import annotations

import os
import re
from typing import Callable, Iterable, List, Optional, Tuple

ProcTable = List[Tuple[int, str]]


def read_proc_cmdlines(proc_dir: str = "/proc") -> ProcTable:
    """Return ``[(pid, cmdline), ...]`` for every readable process.

    ``cmdline`` is the NUL-separated argv joined with single spaces and
    stripped. Processes we can't read (gone, no permission) are skipped. A
    process whose cmdline is empty (e.g. a kernel thread) is omitted.
    """
    procs: ProcTable = []
    try:
        entries = os.listdir(proc_dir)
    except FileNotFoundError:
        return procs
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(os.path.join(proc_dir, entry, "cmdline"), "rb") as f:
                raw = f.read()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        if cmdline:
            procs.append((int(entry), cmdline))
    return procs


def find_pid(
    pattern: Optional[str],
    procs: Optional[ProcTable] = None,
    *,
    exclude_pid: Optional[int] = None,
) -> Optional[str]:
    """Return the first PID whose cmdline matches ``pattern`` (regex), or None.

    ``procs`` is a pre-built table (see :func:`read_proc_cmdlines`) so callers
    can scan once and match many patterns; when omitted, a fresh scan is done.
    ``exclude_pid`` (default: the caller's own pid is NOT auto-excluded — pass
    it explicitly) is never returned. An empty/None pattern or a bad regex
    yields None rather than raising.
    """
    if not pattern:
        return None
    try:
        rx = re.compile(pattern)
    except re.error:
        return None
    if procs is None:
        procs = read_proc_cmdlines()
    for pid, cmdline in procs:
        if exclude_pid is not None and pid == exclude_pid:
            continue
        if rx.search(cmdline):
            return str(pid)
    return None


def process_running(
    pattern: Optional[str],
    proc_dir: str = "/proc",
    exclude_pid: Optional[int] = None,
) -> Optional[str]:
    """Drop-in replacement for the per-script ``process_running`` helpers.

    Returns the PID of a process matching ``pattern`` (as str) or None.
    """
    if exclude_pid is None:
        try:
            exclude_pid = os.getpid()
        except Exception:
            exclude_pid = None
    return find_pid(pattern, read_proc_cmdlines(proc_dir), exclude_pid=exclude_pid)
