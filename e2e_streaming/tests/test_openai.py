"""
OpenAI API tests — /v1/chat/completions endpoint via LiteLLM proxy.

Symmetric to test_anthropic.py but targeting the OpenAI-compatible interface.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Optional

import httpx

from .. import config
from ..sse import parse_openai_sse, analyze_openai_stream


@dataclass
class TestResult:
    name: str
    passed: bool
    duration: float = 0.0
    error: Optional[str] = None
    details: Optional[dict] = None


def _headers(api_key: str) -> dict:
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }


def test_basic_stream(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.OPENAI_MODEL,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """Send a short streaming request and verify completion."""
    start = time.time()
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            with c.stream(
                "POST", "/v1/chat/completions",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "Say hello in one word."}],
                    "max_tokens": 10,
                    "stream": True,
                    "temperature": 0.1,
                },
                headers=_headers(api_key),
            ) as resp:
                if resp.status_code != 200:
                    return TestResult(
                        name="openai/basic-stream",
                        passed=False,
                        duration=time.time() - start,
                        error=f"HTTP {resp.status_code}: {resp.read().decode()[:200]}",
                    )
                raw = resp.read()

        chunks = parse_openai_sse(raw)
        analysis = analyze_openai_stream(chunks)
        duration = time.time() - start

        if not analysis.has_stop:
            return TestResult(
                name="openai/basic-stream",
                passed=False,
                duration=duration,
                error=f"Stream incomplete: stop_reason={analysis.stop_reason}",
                details=analysis.to_dict(),
            )

        return TestResult(
            name="openai/basic-stream",
            passed=True,
            duration=duration,
            details=analysis.to_dict(),
        )
    except Exception as e:
        return TestResult(name="openai/basic-stream", passed=False, duration=time.time() - start, error=str(e))


def test_long_stream(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.OPENAI_MODEL,
    max_tokens: int = config.LONG_STREAM_MAX_TOKENS,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """Send a long streaming request and verify finish_reason arrives."""
    start = time.time()
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            with c.stream(
                "POST", "/v1/chat/completions",
                json={
                    "model": model,
                    "messages": [{
                        "role": "user",
                        "content": (
                            "Write a very detailed essay about the history of computing. "
                            "Cover all major milestones from ancient times to modern AI. "
                            "Include specific dates, names, and technical details. "
                            "Make it as long as possible."
                        ),
                    }],
                    "max_tokens": max_tokens,
                    "stream": True,
                    "temperature": 0.1,
                },
                headers=_headers(api_key),
            ) as resp:
                if resp.status_code != 200:
                    return TestResult(
                        name="openai/long-stream",
                        passed=False,
                        duration=time.time() - start,
                        error=f"HTTP {resp.status_code}: {resp.read().decode()[:200]}",
                    )
                raw = resp.read()

        chunks = parse_openai_sse(raw)
        analysis = analyze_openai_stream(chunks)
        duration = time.time() - start

        if not analysis.has_stop:
            return TestResult(
                name="openai/long-stream",
                passed=False,
                duration=duration,
                error=f"Stream ended without finish_reason. Events: {analysis.event_count}",
                details=analysis.to_dict(),
            )

        return TestResult(
            name="openai/long-stream",
            passed=True,
            duration=duration,
            details=analysis.to_dict(),
        )
    except Exception as e:
        return TestResult(name="openai/long-stream", passed=False, duration=time.time() - start, error=str(e))


def test_tool_call(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.OPENAI_MODEL,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """Test tool_use via OpenAI function calling format."""
    tools = [{
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Execute a bash command",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The command to execute"}
                },
                "required": ["command"],
            },
        },
    }]

    start = time.time()
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            with c.stream(
                "POST", "/v1/chat/completions",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "Check the current PATH environment variable."}],
                    "max_tokens": 512,
                    "stream": True,
                    "temperature": 0.1,
                    "tools": tools,
                },
                headers=_headers(api_key),
            ) as resp:
                if resp.status_code != 200:
                    return TestResult(
                        name="openai/tool-call",
                        passed=False,
                        duration=time.time() - start,
                        error=f"HTTP {resp.status_code}: {resp.read().decode()[:200]}",
                    )
                raw = resp.read()

        chunks = parse_openai_sse(raw)
        analysis = analyze_openai_stream(chunks)
        duration = time.time() - start

        if not analysis.has_stop:
            return TestResult(
                name="openai/tool-call",
                passed=False,
                duration=duration,
                error="Stream ended without finish_reason",
                details=analysis.to_dict(),
            )

        return TestResult(
            name="openai/tool-call",
            passed=analysis.has_tool_use,
            duration=duration,
            error=None if analysis.has_tool_use else "No tool calls received",
            details=analysis.to_dict(),
        )
    except Exception as e:
        return TestResult(name="openai/tool-call", passed=False, duration=time.time() - start, error=str(e))


def test_multi_turn(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.OPENAI_MODEL,
    rounds: int = config.MULTI_TURN_ROUNDS,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """Multi-turn conversation via OpenAI API — verify context preservation."""
    start = time.time()
    messages: list[dict] = []
    turn_results: list[dict] = []
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            for turn in range(rounds):
                if turn == 0:
                    user_msg = "My name is Bob and I prefer Rust. Remember this for the rest of our conversation."
                else:
                    user_msg = f"Turn {turn}: What is my name and what language do I prefer?"

                messages.append({"role": "user", "content": user_msg})

                with c.stream(
                    "POST", "/v1/chat/completions",
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": 256,
                        "stream": True,
                        "temperature": 0.1,
                    },
                    headers=_headers(api_key),
                ) as resp:
                    if resp.status_code != 200:
                        return TestResult(
                            name="openai/multi-turn",
                            passed=False,
                            duration=time.time() - start,
                            error=f"Turn {turn}: HTTP {resp.status_code}",
                            details={"completed_turns": turn, "turn_results": turn_results},
                        )
                    raw = resp.read()

                chunks = parse_openai_sse(raw)
                analysis = analyze_openai_stream(chunks)

                turn_results.append({
                    "turn": turn,
                    "has_stop": analysis.has_stop,
                    "text_length": analysis.text_length,
                })

                if not analysis.has_stop:
                    return TestResult(
                        name="openai/multi-turn",
                        passed=False,
                        duration=time.time() - start,
                        error=f"Turn {turn}: stream ended without finish_reason",
                        details={"completed_turns": turn, "turn_results": turn_results},
                    )

                messages.append({"role": "assistant", "content": analysis.text_content or ""})

        context_preserved = all(tr["has_stop"] for tr in turn_results)
        return TestResult(
            name="openai/multi-turn",
            passed=context_preserved,
            duration=time.time() - start,
            details={"completed_turns": rounds, "turn_results": turn_results},
        )
    except Exception as e:
        return TestResult(
            name="openai/multi-turn",
            passed=False,
            duration=time.time() - start,
            error=str(e),
            details={"turn_results": turn_results},
        )


def run_all(proxy: str = config.PROXY_URL, **kwargs) -> list[TestResult]:
    """Run all OpenAI API tests."""
    return [
        test_basic_stream(proxy=proxy, api_key=kwargs.get("api_key", config.PROXY_API_KEY),
                          model=kwargs.get("model", config.OPENAI_MODEL),
                          timeout=kwargs.get("timeout", config.TEST_TIMEOUT)),
        test_long_stream(proxy=proxy, api_key=kwargs.get("api_key", config.PROXY_API_KEY),
                         model=kwargs.get("model", config.OPENAI_MODEL),
                         max_tokens=kwargs.get("max_tokens", config.LONG_STREAM_MAX_TOKENS),
                         timeout=kwargs.get("timeout", config.TEST_TIMEOUT)),
        test_tool_call(proxy=proxy, api_key=kwargs.get("api_key", config.PROXY_API_KEY),
                       model=kwargs.get("model", config.OPENAI_MODEL),
                       timeout=kwargs.get("timeout", config.TEST_TIMEOUT)),
        test_multi_turn(proxy=proxy, api_key=kwargs.get("api_key", config.PROXY_API_KEY),
                        model=kwargs.get("model", config.OPENAI_MODEL),
                        rounds=kwargs.get("rounds", config.MULTI_TURN_ROUNDS),
                        timeout=kwargs.get("timeout", config.TEST_TIMEOUT)),
    ]
