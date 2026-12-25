#!/usr/bin/env python3
"""
Regression tests for generate-artifacts.py gates (offline).

Covers the two gates added in the 2026-10-15 deploy incident aftermath:

1. check_pgrep_collisions must catch sibling profiles whose patterns match
   each other's command line — including the trailing-space boundary anchor
   class (identical model dir, different port: coder390 eval vs mixed).
2. check_missing_cli_wrappers must flag port-9070 profiles whose
   hand-maintained CLI wrapper is absent (the missing wrapper made the TUI
   fall back to `systemctl start`, reporting a half-loaded model as deployed).

Usage:
    pytest tests/test_generate_artifacts_gates.py -v
"""
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "model-deploy" / "generate-artifacts.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("generate_artifacts", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ga = _load_module()


def _profile(pid, pattern, port=9070, cli_name=None, folder=None, engine="sglang"):
    return {
        "id": pid,
        "folder": folder or pid,
        "engine": {"type": engine},
        "model": {"path": "/models/M", "pgrep_pattern": pattern},
        "network": {"port": port},
        "service": {"cli_name": cli_name} if cli_name else {},
    }


# ── Gate 1: pgrep collisions ────────────────────────────────────

def test_collision_caught_with_trailing_space_anchor():
    """Identical model dir + differing port: the trailing-space boundary
    anchor must not blind the comparison (the 2026-10-15 blind spot)."""
    base = "sglang serve --model-path /models/M "
    profiles = {
        "a-prod": _profile("a-prod", base),
        "b-eval": _profile("b-eval", base, port=9071),
    }
    hits = ga.check_pgrep_collisions(profiles)
    assert hits, "identical patterns across siblings must be flagged"


def test_collision_distinct_ports_are_clean():
    """Port-anchored patterns for the same model dir do not collide."""
    profiles = {
        "a-prod": _profile("a-prod", "sglang serve --model-path /models/M --port 9070 "),
        "b-eval": _profile("b-eval", "sglang serve --model-path /models/M --port 9071 "),
    }
    assert ga.check_pgrep_collisions(profiles) == []


def test_collision_short_pattern_matching_sibling_cmdline():
    """A short pattern that matches a sibling's full chain is a collision
    (the active profile re-matching the legacy profile's process)."""
    profiles = {
        "legacy": _profile("legacy", "vllm serve /models/M --x 1 ", engine="vllm"),
        "active": _profile("active", "vllm serve /models/M ", engine="vllm"),
    }
    hits = ga.check_pgrep_collisions(profiles)
    assert any("active" in h for h in hits)


# ── Gate 2: missing CLI wrappers ───────────────────────────────

def test_missing_wrapper_flagged_on_backend_port(tmp_path):
    pid, cli = "some-prod", "some_cli"
    prof = _profile(pid, "x", port=9070, cli_name=cli)
    hits = ga.check_missing_cli_wrappers({pid: prof})
    assert len(hits) == 1 and pid in hits[0]


def test_missing_wrapper_ignored_off_backend_port():
    """Eval/parallel profiles (not TUI-deployed) are out of scope."""
    pid, cli = "some-eval", "some_eval"
    prof = _profile(pid, "x", port=9071, cli_name=cli)
    assert ga.check_missing_cli_wrappers({pid: prof}) == []


def test_present_wrapper_not_flagged():
    pid, cli = "qwen35b-prod", "qwen35b"  # real wrapper exists in repo
    prof = _profile(pid, "x", port=9070, cli_name=cli, folder="qwen35b-prod")
    assert ga.check_missing_cli_wrappers({pid: prof}) == []
