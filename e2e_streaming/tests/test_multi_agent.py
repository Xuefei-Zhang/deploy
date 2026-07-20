"""
Multi-Agent tests — verify each Agent CLI can route through the proxy chain.

Tests each Agent as a subprocess, sending prompts through the proxy chain
and verifying the response arrives. Each Agent has its own invocation pattern.

Agents tested:
- Claude Code: `claude -p "prompt"`
- OMP: `omp -p "prompt"`
- Grok: `grok -p "prompt"`
- Codex: `codex exec "prompt"`
"""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from typing import Optional

from .. import config


@dataclass
class TestResult:
    name: str
    passed: bool
    duration: float = 0.0
    error: Optional[str] = None
    details: Optional[dict] = None


# ── Standard prompt (all agents) ───────────────────────────────
STANDARD_PROMPT = (
    "Reply with exactly this sentence and nothing else: "
    "'Chain link test passed successfully.'"
)

# ── Tool-use prompt (agents that support tool_use) ─────────────
TOOL_USE_PROMPT = (
    "Use the bash tool to run: echo 'tool_use chain test passed'"
)

# ── Long task prompt ───────────────────────────────────────────
LONG_TASK_PROMPT = (
    "Write a comprehensive explanation of how TCP connection establishment works, "
    "including the three-way handshake, SYN cookies, and edge cases. "
    "Write at least 500 words with technical detail."
)


def _agent_env(base_url: str, api_key: str) -> dict[str, str]:
    """Build environment dict for agent subprocesses."""
    env = os.environ.copy()
    env["ANTHROPIC_BASE_URL"] = base_url
    env["ANTHROPIC_API_KEY"] = api_key
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env


def _run_agent(
    cmd: list[str],
    prompt: str,
    base_url: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> tuple[int, str, str]:
    """Run an agent subprocess and return (exit_code, stdout, stderr)."""
    env = _agent_env(base_url, api_key)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"Timeout after {timeout}s"
    except FileNotFoundError:
        return 127, "", f"Command not found: {cmd[0]}"
    except Exception as e:
        return -1, "", str(e)


# ── Claude Code ────────────────────────────────────────────────

def test_claude_standard(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """Claude Code: standard prompt verification."""
    start = time.time()
    cmd = [config.AGENT_CLAUDE_CMD, "-p", STANDARD_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, STANDARD_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and "Chain link test passed" in stdout
    error = None
    if exit_code == 127:
        error = "claude CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"
    elif not passed:
        error = f"Expected response not found. exit_code={exit_code}"

    return TestResult(
        name="agent/claude/standard",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


def test_claude_tool_use(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """Claude Code: tool_use prompt verification."""
    start = time.time()
    cmd = [config.AGENT_CLAUDE_CMD, "-p", TOOL_USE_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, TOOL_USE_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and ("tool_use chain test passed" in stdout or "bash" in stdout.lower())
    error = None
    if exit_code == 127:
        error = "claude CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"

    return TestResult(
        name="agent/claude/tool_use",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


def test_claude_long_task(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """Claude Code: long task prompt verification."""
    start = time.time()
    cmd = [config.AGENT_CLAUDE_CMD, "-p", LONG_TASK_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, LONG_TASK_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and len(stdout) > 100
    error = None
    if exit_code == 127:
        error = "claude CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"
    elif not passed:
        error = f"Response too short ({len(stdout)} chars)"

    return TestResult(
        name="agent/claude/long_task",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


# ── OMP ────────────────────────────────────────────────────────

def test_omp_standard(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """OMP: standard prompt verification."""
    start = time.time()
    cmd = [config.AGENT_OMP_CMD, "-p", STANDARD_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, STANDARD_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and "Chain link test passed" in stdout
    error = None
    if exit_code == 127:
        error = "omp CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"
    elif not passed:
        error = f"Expected response not found. exit_code={exit_code}"

    return TestResult(
        name="agent/omp/standard",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


def test_omp_tool_use(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """OMP: tool_use prompt verification."""
    start = time.time()
    cmd = [config.AGENT_OMP_CMD, "-p", TOOL_USE_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, TOOL_USE_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and ("tool_use chain test passed" in stdout or "bash" in stdout.lower())
    error = None
    if exit_code == 127:
        error = "omp CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"

    return TestResult(
        name="agent/omp/tool_use",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


def test_omp_long_task(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """OMP: long task prompt verification."""
    start = time.time()
    cmd = [config.AGENT_OMP_CMD, "-p", LONG_TASK_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, LONG_TASK_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and len(stdout) > 100
    error = None
    if exit_code == 127:
        error = "omp CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"
    elif not passed:
        error = f"Response too short ({len(stdout)} chars)"

    return TestResult(
        name="agent/omp/long_task",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


# ── Grok ───────────────────────────────────────────────────────

def test_grok_standard(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """Grok: standard prompt verification."""
    start = time.time()
    cmd = [config.AGENT_GROK_CMD, "-p", STANDARD_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, STANDARD_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and "Chain link test passed" in stdout
    error = None
    if exit_code == 127:
        error = "grok CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"
    elif not passed:
        error = f"Expected response not found. exit_code={exit_code}"

    return TestResult(
        name="agent/grok/standard",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


def test_grok_tool_use(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """Grok: tool_use prompt verification."""
    start = time.time()
    cmd = [config.AGENT_GROK_CMD, "-p", TOOL_USE_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, TOOL_USE_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and ("tool_use chain test passed" in stdout or "bash" in stdout.lower())
    error = None
    if exit_code == 127:
        error = "grok CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"

    return TestResult(
        name="agent/grok/tool_use",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


def test_grok_long_task(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """Grok: long task prompt verification."""
    start = time.time()
    cmd = [config.AGENT_GROK_CMD, "-p", LONG_TASK_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, LONG_TASK_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and len(stdout) > 100
    error = None
    if exit_code == 127:
        error = "grok CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"
    elif not passed:
        error = f"Response too short ({len(stdout)} chars)"

    return TestResult(
        name="agent/grok/long_task",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


# ── Codex ──────────────────────────────────────────────────────

def test_codex_standard(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """Codex: standard prompt verification."""
    start = time.time()
    cmd = [config.AGENT_CODEX_CMD, "exec", STANDARD_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, STANDARD_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and "Chain link test passed" in stdout
    error = None
    if exit_code == 127:
        error = "codex CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"
    elif not passed:
        error = f"Expected response not found. exit_code={exit_code}"

    return TestResult(
        name="agent/codex/standard",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


def test_codex_tool_use(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """Codex: tool_use prompt verification."""
    start = time.time()
    cmd = [config.AGENT_CODEX_CMD, "exec", TOOL_USE_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, TOOL_USE_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and ("tool_use chain test passed" in stdout or "bash" in stdout.lower())
    error = None
    if exit_code == 127:
        error = "codex CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"

    return TestResult(
        name="agent/codex/tool_use",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


def test_codex_long_task(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    timeout: int = config.AGENT_TIMEOUT,
) -> TestResult:
    """Codex: long task prompt verification."""
    start = time.time()
    cmd = [config.AGENT_CODEX_CMD, "exec", LONG_TASK_PROMPT]
    exit_code, stdout, stderr = _run_agent(cmd, LONG_TASK_PROMPT, proxy, api_key, timeout)
    duration = time.time() - start

    passed = exit_code != 124 and len(stdout) > 100
    error = None
    if exit_code == 127:
        error = "codex CLI not found"
    elif exit_code == 124:
        error = f"Timeout after {timeout}s"
    elif not passed:
        error = f"Response too short ({len(stdout)} chars)"

    return TestResult(
        name="agent/codex/long_task",
        passed=passed,
        duration=duration,
        error=error,
        details={"exit_code": exit_code, "stdout_length": len(stdout)},
    )


def run_all(proxy: str = config.PROXY_URL, **kwargs) -> list[TestResult]:
    """Run all agent tests."""
    return [
        test_claude_standard(proxy=proxy, **kwargs),
        test_claude_tool_use(proxy=proxy, **kwargs),
        test_claude_long_task(proxy=proxy, **kwargs),
        test_omp_standard(proxy=proxy, **kwargs),
        test_omp_tool_use(proxy=proxy, **kwargs),
        test_omp_long_task(proxy=proxy, **kwargs),
        test_grok_standard(proxy=proxy, **kwargs),
        test_grok_tool_use(proxy=proxy, **kwargs),
        test_grok_long_task(proxy=proxy, **kwargs),
        test_codex_standard(proxy=proxy, **kwargs),
        test_codex_tool_use(proxy=proxy, **kwargs),
        test_codex_long_task(proxy=proxy, **kwargs),
    ]
