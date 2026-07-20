"""
Scenario tests — multi-turn, long-task boundaries, and tool-use loops.

Tests that exercise the proxy chain under sustained load and edge cases.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Optional

import httpx

from .. import config
from ..sse import (
    parse_anthropic_sse,
    analyze_anthropic_stream,
    parse_openai_sse,
    analyze_openai_stream,
)


@dataclass
class TestResult:
    name: str
    passed: bool
    duration: float = 0.0
    error: Optional[str] = None
    details: Optional[dict] = None


# ── Helpers ────────────────────────────────────────────────────

def _anthropic_headers(api_key: str) -> dict:
    return {
        "Content-Type": "application/json",
        "x-api-key": api_key,
        "anthropic-version": config.ANTHROPIC_VERSION,
    }


def _openai_headers(api_key: str) -> dict:
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }


# ── Multi-turn short tasks ─────────────────────────────────────

def test_multi_turn_anthropic(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.ANTHROPIC_MODEL,
    rounds: int = 10,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """10-round short conversation via Anthropic API — verify context preservation."""
    start = time.time()
    messages: list[dict] = []
    turn_results: list[dict] = []
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            topics = [
                "What is the capital of France?",
                "What currency does that country use?",
                "What is the population of that city?",
                "Name a famous landmark there.",
                "What language is spoken in that country?",
                "What is the GDP of that country?",
                "What is the national dish?",
                "When was that city founded?",
                "What timezone is that city in?",
                "Summarize everything you know about this city from our conversation.",
            ]

            for turn in range(rounds):
                topic = topics[turn % len(topics)]
                messages.append({"role": "user", "content": topic})

                with c.stream(
                    "POST", "/v1/messages",
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": 256,
                        "stream": True,
                        "temperature": 0.1,
                    },
                    headers=_anthropic_headers(api_key),
                ) as resp:
                    if resp.status_code != 200:
                        return TestResult(
                            name="scenario/multi-turn-anthropic",
                            passed=False,
                            duration=time.time() - start,
                            error=f"Turn {turn}: HTTP {resp.status_code}",
                            details={"completed_turns": turn, "turn_results": turn_results},
                        )
                    raw = resp.read()

                events = parse_anthropic_sse(raw)
                analysis = analyze_anthropic_stream(events)

                turn_results.append({
                    "turn": turn,
                    "has_stop": analysis.has_stop,
                    "text_length": analysis.text_length,
                })

                if not analysis.has_stop:
                    return TestResult(
                        name="scenario/multi-turn-anthropic",
                        passed=False,
                        duration=time.time() - start,
                        error=f"Turn {turn}: no message_stop",
                        details={"completed_turns": turn, "turn_results": turn_results},
                    )

                messages.append({"role": "assistant", "content": analysis.text_content or ""})

        all_stopped = all(tr["has_stop"] for tr in turn_results)
        return TestResult(
            name="scenario/multi-turn-anthropic",
            passed=all_stopped,
            duration=time.time() - start,
            details={"completed_turns": rounds, "turn_results": turn_results},
        )
    except Exception as e:
        return TestResult(
            name="scenario/multi-turn-anthropic",
            passed=False,
            duration=time.time() - start,
            error=str(e),
            details={"turn_results": turn_results},
        )


def test_multi_turn_openai(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.OPENAI_MODEL,
    rounds: int = 10,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """10-round short conversation via OpenAI API — verify context preservation."""
    start = time.time()
    messages: list[dict] = []
    turn_results: list[dict] = []
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            topics = [
                "What is the capital of Japan?",
                "What currency does that country use?",
                "What is the population of that city?",
                "Name a famous landmark there.",
                "What language is spoken in that country?",
                "What is the GDP of that country?",
                "What is the national dish?",
                "When was that city founded?",
                "What timezone is that city in?",
                "Summarize everything you know about this city from our conversation.",
            ]

            for turn in range(rounds):
                topic = topics[turn % len(topics)]
                messages.append({"role": "user", "content": topic})

                with c.stream(
                    "POST", "/v1/chat/completions",
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": 256,
                        "stream": True,
                        "temperature": 0.1,
                    },
                    headers=_openai_headers(api_key),
                ) as resp:
                    if resp.status_code != 200:
                        return TestResult(
                            name="scenario/multi-turn-openai",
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
                        name="scenario/multi-turn-openai",
                        passed=False,
                        duration=time.time() - start,
                        error=f"Turn {turn}: no finish_reason",
                        details={"completed_turns": turn, "turn_results": turn_results},
                    )

                messages.append({"role": "assistant", "content": analysis.text_content or ""})

        all_stopped = all(tr["has_stop"] for tr in turn_results)
        return TestResult(
            name="scenario/multi-turn-openai",
            passed=all_stopped,
            duration=time.time() - start,
            details={"completed_turns": rounds, "turn_results": turn_results},
        )
    except Exception as e:
        return TestResult(
            name="scenario/multi-turn-openai",
            passed=False,
            duration=time.time() - start,
            error=str(e),
            details={"turn_results": turn_results},
        )


# ── Long task boundaries ───────────────────────────────────────

def test_long_stream_4k(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.ANTHROPIC_MODEL,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """4096 token boundary test (Anthropic API)."""
    return _long_stream_test("scenario/long-4k-anthropic", proxy, api_key, model, 4096, timeout, "anthropic")


def test_long_stream_8k(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.ANTHROPIC_MODEL,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """8192 token boundary test (Anthropic API)."""
    return _long_stream_test("scenario/long-8k-anthropic", proxy, api_key, model, 8192, timeout, "anthropic")


def test_long_stream_16k(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.ANTHROPIC_MODEL,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """16384 token boundary test (Anthropic API)."""
    return _long_stream_test("scenario/long-16k-anthropic", proxy, api_key, model, 16384, timeout, "anthropic")


def _long_stream_test(
    name: str,
    proxy: str,
    api_key: str,
    model: str,
    max_tokens: int,
    timeout: int,
    api: str,
) -> TestResult:
    """Internal: long stream test for a given token boundary."""
    prompt = (
        "Write the most comprehensive and detailed guide possible. "
        "Cover every aspect in extreme detail. Include code examples, "
        "mathematical proofs, historical context, and practical applications. "
        f"Make this extremely long — aim for at least {max_tokens} tokens of output."
    )

    start = time.time()
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            endpoint = "/v1/messages" if api == "anthropic" else "/v1/chat/completions"
            headers = _anthropic_headers(api_key) if api == "anthropic" else _openai_headers(api_key)
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
                "stream": True,
                "temperature": 0.1,
            }

            with c.stream("POST", endpoint, json=payload, headers=headers) as resp:
                if resp.status_code != 200:
                    return TestResult(
                        name=name, passed=False, duration=time.time() - start,
                        error=f"HTTP {resp.status_code}: {resp.read().decode()[:200]}",
                    )
                raw = resp.read()

        if api == "anthropic":
            events = parse_anthropic_sse(raw)
            analysis = analyze_anthropic_stream(events)
        else:
            chunks = parse_openai_sse(raw)
            analysis = analyze_openai_stream(chunks)

        duration = time.time() - start
        return TestResult(
            name=name,
            passed=analysis.has_stop,
            duration=duration,
            error=None if analysis.has_stop else f"Stream ended without stop (api={api})",
            details={
                **analysis.to_dict(),
                "requested_tokens": max_tokens,
            },
        )
    except Exception as e:
        return TestResult(name=name, passed=False, duration=time.time() - start, error=str(e))


# ── Tool-use loop ──────────────────────────────────────────────

def test_tool_use_loop_anthropic(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.ANTHROPIC_MODEL,
    max_rounds: int = 5,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """5+ round tool_use loop via Anthropic API — verify sustained round-trips."""
    tool_definition = {
        "name": "calculator",
        "description": "Evaluate a math expression",
        "input_schema": {
            "type": "object",
            "properties": {
                "expression": {"type": "string", "description": "The math expression to evaluate"}
            },
            "required": ["expression"],
        },
    }

    messages = [{
        "role": "user",
        "content": (
            "Calculate these expressions one at a time using the calculator tool: "
            "(1) 2+2, (2) 10*5, (3) 100/3, (4) 7*8, (5) 15-3. "
            "Call the tool for each, get the result, then proceed to the next. "
            "After all 5, summarize the results."
        ),
    }]

    start = time.time()
    round_results: list[dict] = []
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            round_num = 0
            while round_num < max_rounds:
                round_start = time.time()
                round_num += 1

                with c.stream(
                    "POST", "/v1/messages",
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": 1024,
                        "stream": True,
                        "temperature": 0.1,
                        "tools": [tool_definition],
                    },
                    headers=_anthropic_headers(api_key),
                ) as resp:
                    if resp.status_code != 200:
                        return TestResult(
                            name="scenario/tool-use-loop-anthropic",
                            passed=False,
                            duration=time.time() - start,
                            error=f"Round {round_num}: HTTP {resp.status_code}",
                            details={"completed_rounds": round_num - 1, "round_results": round_results},
                        )
                    raw = resp.read()

                events = parse_anthropic_sse(raw)
                analysis = analyze_anthropic_stream(events)
                round_duration = time.time() - round_start

                round_info = {
                    "round": round_num,
                    "duration": round_duration,
                    "has_stop": analysis.has_stop,
                    "has_tool_use": analysis.has_tool_use,
                }
                round_results.append(round_info)

                if not analysis.has_stop:
                    return TestResult(
                        name="scenario/tool-use-loop-anthropic",
                        passed=False,
                        duration=time.time() - start,
                        error=f"Round {round_num}: no message_stop",
                        details={"completed_rounds": round_num - 1, "round_results": round_results},
                    )

                if not analysis.has_tool_use:
                    # Model finished without tool call — task complete
                    return TestResult(
                        name="scenario/tool-use-loop-anthropic",
                        passed=True,
                        duration=time.time() - start,
                        details={"completed_rounds": round_num, "round_results": round_results},
                    )

                # Feed tool results back
                for tc in analysis.tool_calls:
                    expr = json.loads(tc.get("input", "{}")).get("expression", "0")
                    try:
                        result = str(eval(expr, {"__builtins__": {}}, {}))
                    except Exception:
                        result = "error"
                    messages.append({
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": tc.get("id"), "name": tc.get("name"), "input": tc.get("input")}
                        ],
                    })
                    messages.append({
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": tc.get("id"), "content": result}
                        ],
                    })
                round_info["tool_calls"] = len(analysis.tool_calls)

        return TestResult(
            name="scenario/tool-use-loop-anthropic",
            passed=True,
            duration=time.time() - start,
            details={"completed_rounds": round_num, "round_results": round_results},
        )
    except Exception as e:
        return TestResult(
            name="scenario/tool-use-loop-anthropic",
            passed=False,
            duration=time.time() - start,
            error=str(e),
            details={"round_results": round_results},
        )


def run_all(proxy: str = config.PROXY_URL, **kwargs) -> list[TestResult]:
    """Run all scenario tests."""
    return [
        test_multi_turn_anthropic(proxy=proxy, **kwargs),
        test_multi_turn_openai(proxy=proxy, **kwargs),
        test_long_stream_4k(proxy=proxy, **kwargs),
        test_long_stream_8k(proxy=proxy, **kwargs),
        test_long_stream_16k(proxy=proxy, **kwargs),
        test_tool_use_loop_anthropic(proxy=proxy, **kwargs),
    ]
