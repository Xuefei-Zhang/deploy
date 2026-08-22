"""Unit tests for deploylib.state — the desired-state file contract."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploylib.state import get_desired_state, set_desired_state


def test_absent_file_defaults_to_running(tmp_path):
    p = tmp_path / "state"
    assert get_desired_state(p) == "running"


def test_set_then_get_roundtrip(tmp_path):
    p = tmp_path / "state"
    for st in ("stopped", "offloaded", "running"):
        set_desired_state(st, p)
        assert get_desired_state(p) == st


def test_get_strips_whitespace(tmp_path):
    p = tmp_path / "state"
    p.write_text("  stopped\n  ")
    assert get_desired_state(p) == "stopped"


def test_get_blank_file_defaults(tmp_path):
    p = tmp_path / "state"
    p.write_text("   \n")
    assert get_desired_state(p) == "running"


def test_set_is_best_effort_no_raise(tmp_path):
    # Writing to a path that is actually a directory must not raise
    # (mirrors the shell's `|| true` semantics).
    d = tmp_path / "dir".ljust(0)  # not a real path; just ensure no crash on odd input
    try:
        set_desired_state("running", tmp_path / "subdir" / "state")  # parent missing
    except Exception as e:
        raise AssertionError(f"set_desired_state raised: {e!r}")
