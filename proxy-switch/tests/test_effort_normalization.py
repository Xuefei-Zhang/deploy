#!/usr/bin/env python3
"""
Unit test — reasoning-effort normalization in the extract_system hook.
=====================================================================

Regression test for the 2026-10-14 Claude Code breakage: Claude Code
sends `output_config: {"effort": "high"}` on every request, which the
Qwen3.8-Coder390 chat template rejects (it only passes "medium"/"low"
through; "high"/"max"/"xhigh" raise inside jinja and SGLang answers 500).
The proxy pre-call hook now drops unsupported effort values so the
template falls back to its native default.

Runs offline (no proxy, no GPU). Exercises the hook function directly.

Usage:
    pytest tests/test_effort_normalization.py -v
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.extract_system import _normalize_reasoning_effort

# Values the backend template passes through untouched.
SAFE_EFFORTS = ("medium", "low")
# Values that must be dropped (template raises or SGLang collapses
# xhigh -> max, which the template also rejects).
UNSAFE_EFFORTS = ("high", "max", "xhigh", "minimal", "bogus", "MINIMAL", "")


def test_safe_efforts_pass_through():
    for effort in SAFE_EFFORTS:
        data = {"output_config": {"effort": effort}}
        assert _normalize_reasoning_effort(data) is data
        assert data["output_config"]["effort"] == effort


@pytest.mark.parametrize("effort", UNSAFE_EFFORTS)
def test_unsafe_efforts_dropped(effort):
    data = {"output_config": {"effort": effort}}
    _normalize_reasoning_effort(data)
    assert "effort" not in data.get("output_config", {})


def test_empty_output_config_removed_entirely():
    data = {"output_config": {"effort": "high"}}
    _normalize_reasoning_effort(data)
    assert "output_config" not in data


def test_task_budget_survives_effort_drop():
    task_budget = {"type": "tokens", "total": 20000, "remaining": 18000}
    data = {"output_config": {"effort": "high", "task_budget": task_budget}}
    _normalize_reasoning_effort(data)
    assert data["output_config"] == {"task_budget": task_budget}


def test_no_output_config_is_noop():
    data = {"model": "claude-sonnet-4-6", "max_tokens": 100}
    assert _normalize_reasoning_effort(data) is data
    assert "output_config" not in data


def test_absent_effort_is_noop():
    data = {"output_config": {"task_budget": {"type": "tokens", "total": 500}}}
    assert _normalize_reasoning_effort(data) is data
    assert "effort" not in data["output_config"]
