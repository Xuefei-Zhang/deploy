#!/usr/bin/env python3
"""
Diagnostic trace for Issue #11 — streaming break root cause analysis.
=====================================================================

This script captures raw SSE streams at three points in the chain:
  1. vLLM directly (OpenAI endpoint: /v1/chat/completions)
  2. vLLM directly (Anthropic endpoint: /v1/messages)
  3. LiteLLM proxy (Anthropic endpoint: /v1/messages)

For each path, it records:
  - Raw SSE event sequence (event type order)
  - message_start count (should be exactly 1)
  - message_stop presence
  - Any truncation or connection reset
  - Timing of each event

Additionally tests:
  - tool_use scenario (the ~50% failure mode)
  - system message in messages array (the 400 error mode)
  - Long stream stability (4k tokens)

Usage:
    python3 -m e2e_streaming.tests.test_diagnostic
    python3 -m e2e_streaming.tests.test_diagnostic --json report.json
"""
from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Optional

try:
    import httpx
except ImportError:
    sys.exit("httpx required: pip install httpx")

from .. import config
from ..sse import parse_anthropic_sse, analyze_anthropic_stream


@dataclass
class TracePoint:
    """A single trace point in the SSE stream."""
    timestamp_ms: int = 0
    event_type: str = ""
    data_summary: str = ""
    raw_line: str = ""


@dataclass
class PathResult:
    """Result of one path test."""
    path_name: str = ""
    endpoint: str = ""
    base_url: str = ""
    http_status: int = 0
    success: bool = False
    duration_s: float = 0.0
    error: Optional[str] = None
    event_sequence: list[str] = field(default_factory=list)
    event_counts: dict = field(default_factory=dict)
    message_start_count: int = 0
    message_stop_count: int = 0
    has_tool_use: bool = False
    text_length: int = 0
    trace_points: list[dict] = field(default_factory=list)
    raw_first_20_lines: list[str] = field(default_factory=list)


def capture_raw_sse(proxy_url: str, endpoint: str, headers: dict,
                    payload: dict, timeout: int = 120) -> tuple[int, bytes, str]:
    """Send a streaming request and capture raw response. Returns (status, raw_bytes, error)."""
    try:
        with httpx.Client(base_url=proxy_url, timeout=httpx.Timeout(timeout, connect=10)) as c:
            with c.stream("POST", endpoint, json=payload, headers=headers) as resp:
                if resp.status_code != 200:
                    return resp.status_code, b"", resp.read().decode()[:300]
                raw = resp.read()
                return 200, raw, ""
    except Exception as e:
        return 0, b"", str(e)


def analyze_raw_sse(raw: bytes) -> PathResult:
    """Analyze raw SSE bytes for event structure."""
    result = PathResult()
    text = raw.decode("utf-8", errors="replace")
    lines = text.split("\n")
    result.raw_first_20_lines = [l[:120] for l in lines[:20]]

    events = parse_anthropic_sse(raw)
    event_types = [e.get("type", "unknown") for e in events]
    result.event_sequence = event_types

    # Count events
    counts: dict[str, int] = {}
    for et in event_types:
        counts[et] = counts.get(et, 0) + 1
    result.event_counts = counts
    result.message_start_count = counts.get("message_start", 0)
    result.message_stop_count = counts.get("message_stop", 0)

    # Text content
    for ev in events:
        if ev.get("type") == "content_block_delta":
            delta = ev.get("delta", {})
            if delta.get("type") == "text_delta":
                result.text_length += len(delta.get("text", ""))
        if ev.get("type") == "tool_use":
            result.has_tool_use = True

    return result


def test_path_vllm_openai() -> PathResult:
    """Path 1: Direct to vLLM OpenAI endpoint (/v1/chat/completions)."""
    start = time.time()
    result = PathResult(
        path_name="vLLM-OpenAI",
        endpoint="/v1/chat/completions",
        base_url=config.VLLM_URL,
    )

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {config.VLLM_API_KEY}",
    }
    payload = {
        "model": config.OPENAI_MODEL,
        "messages": [{"role": "user", "content": "Say hello in one word."}],
        "max_tokens": 10,
        "stream": True,
    }

    status, raw, error = capture_raw_sse(config.VLLM_URL, "/v1/chat/completions",
                                         headers, payload)
    result.http_status = status
    result.duration_s = time.time() - start

    if error:
        result.error = error
        return result

    # OpenAI SSE format — different from Anthropic
    # Lines are: data: {json}  (no event: prefix)
    text = raw.decode("utf-8", errors="replace")
    lines = text.split("\n")
    result.raw_first_20_lines = [l[:120] for l in lines[:20]]

    # Parse OpenAI-style SSE
    result.event_sequence = []
    for line in lines:
        if line.startswith("data: "):
            data_str = line[6:].strip()
            if data_str == "[DONE]":
                result.event_sequence.append("[DONE]")
                result.event_counts = {"[DONE]": 1}
                result.message_stop_count = 1  # [DONE] = stop
            else:
                try:
                    data = json.loads(data_str)
                    delta = data.get("choices", [{}])[0].get("delta", {})
                    content = delta.get("content", "")
                    if content:
                        result.text_length += len(content)
                        result.event_sequence.append("text_chunk")
                    finish = data.get("choices", [{}])[0].get("finish_reason")
                    if finish:
                        result.event_sequence.append(f"finish:{finish}")
                        result.message_stop_count = 1
                except (json.JSONDecodeError, IndexError, KeyError):
                    result.event_sequence.append("parse_error")
    result.success = True
    return result


def test_path_vllm_anthropic() -> PathResult:
    """Path 2: Direct to vLLM Anthropic endpoint (/v1/messages)."""
    start = time.time()
    result = PathResult(
        path_name="vLLM-Anthropic",
        endpoint="/v1/messages",
        base_url=config.VLLM_URL,
    )

    headers = {
        "Content-Type": "application/json",
        "x-api-key": config.VLLM_API_KEY,
        "anthropic-version": config.ANTHROPIC_VERSION,
    }
    payload = {
        "model": config.OPENAI_MODEL,
        "messages": [{"role": "user", "content": "Say hello in one word."}],
        "max_tokens": 10,
        "stream": True,
    }

    status, raw, error = capture_raw_sse(config.VLLM_URL, "/v1/messages",
                                         headers, payload)
    result.http_status = status
    result.duration_s = time.time() - start

    if status != 200:
        result.error = f"HTTP {status}: {error}"
        return result

    analyzed = analyze_raw_sse(raw)
    result.event_sequence = analyzed.event_sequence
    result.event_counts = analyzed.event_counts
    result.message_start_count = analyzed.message_start_count
    result.message_stop_count = analyzed.message_stop_count
    result.text_length = analyzed.text_length
    result.raw_first_20_lines = analyzed.raw_first_20_lines
    result.success = analyzed.message_start_count == 1 and analyzed.message_stop_count >= 1
    return result


def test_path_vllm_anthropic_system_msg() -> PathResult:
    """Path 2b: vLLM Anthropic endpoint with system role in messages array (should 400)."""
    start = time.time()
    result = PathResult(
        path_name="vLLM-Anthropic+system",
        endpoint="/v1/messages (with system role)",
        base_url=config.VLLM_URL,
    )

    headers = {
        "Content-Type": "application/json",
        "x-api-key": config.VLLM_API_KEY,
        "anthropic-version": config.ANTHROPIC_VERSION,
    }
    payload = {
        "model": config.OPENAI_MODEL,
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Say hello in one word."},
        ],
        "max_tokens": 10,
        "stream": True,
    }

    status, raw, error = capture_raw_sse(config.VLLM_URL, "/v1/messages",
                                         headers, payload)
    result.http_status = status
    result.duration_s = time.time() - start

    if status != 200:
        result.error = f"HTTP {status}: {error[:200]}"
        return result

    analyzed = analyze_raw_sse(raw)
    result.event_sequence = analyzed.event_sequence
    result.message_start_count = analyzed.message_start_count
    result.message_stop_count = analyzed.message_stop_count
    result.raw_first_20_lines = analyzed.raw_first_20_lines
    result.success = True  # If it didn't 400, that's good
    return result


def test_path_vllm_anthropic_system_param() -> PathResult:
    """Path 2c: vLLM Anthropic endpoint with system as a separate parameter (correct Anthropic way)."""
    start = time.time()
    result = PathResult(
        path_name="vLLM-Anthropic+system_param",
        endpoint="/v1/messages (system as param)",
        base_url=config.VLLM_URL,
    )

    headers = {
        "Content-Type": "application/json",
        "x-api-key": config.VLLM_API_KEY,
        "anthropic-version": config.ANTHROPIC_VERSION,
    }
    payload = {
        "model": config.OPENAI_MODEL,
        "system": "You are a helpful assistant.",
        "messages": [{"role": "user", "content": "Say hello in one word."}],
        "max_tokens": 10,
        "stream": True,
    }

    status, raw, error = capture_raw_sse(config.VLLM_URL, "/v1/messages",
                                         headers, payload)
    result.http_status = status
    result.duration_s = time.time() - start

    if status != 200:
        result.error = f"HTTP {status}: {error[:200]}"
        return result

    analyzed = analyze_raw_sse(raw)
    result.event_sequence = analyzed.event_sequence
    result.message_start_count = analyzed.message_start_count
    result.message_stop_count = analyzed.message_stop_count
    result.raw_first_20_lines = analyzed.raw_first_20_lines
    result.success = analyzed.message_start_count == 1 and analyzed.message_stop_count >= 1
    return result


def test_path_proxy_anthropic() -> PathResult:
    """Path 3: Via LiteLLM proxy (Anthropic endpoint) — the production path."""
    start = time.time()
    result = PathResult(
        path_name="Proxy-Anthropic",
        endpoint="/v1/messages",
        base_url=config.PROXY_URL,
    )

    headers = {
        "Content-Type": "application/json",
        "x-api-key": config.PROXY_API_KEY,
        "anthropic-version": config.ANTHROPIC_VERSION,
    }
    payload = {
        "model": config.ANTHROPIC_MODEL,
        "messages": [{"role": "user", "content": "Say hello in one word."}],
        "max_tokens": 10,
        "stream": True,
    }

    status, raw, error = capture_raw_sse(config.PROXY_URL, "/v1/messages",
                                         headers, payload)
    result.http_status = status
    result.duration_s = time.time() - start

    if status != 200:
        result.error = f"HTTP {status}: {error[:200]}"
        return result

    analyzed = analyze_raw_sse(raw)
    result.event_sequence = analyzed.event_sequence
    result.event_counts = analyzed.event_counts
    result.message_start_count = analyzed.message_start_count
    result.message_stop_count = analyzed.message_stop_count
    result.text_length = analyzed.text_length
    result.raw_first_20_lines = analyzed.raw_first_20_lines
    result.success = analyzed.message_start_count == 1 and analyzed.message_stop_count >= 1
    return result


def test_path_proxy_anthropic_system_msg() -> PathResult:
    """Path 3b: Via LiteLLM proxy with system role in messages array."""
    start = time.time()
    result = PathResult(
        path_name="Proxy-Anthropic+system",
        endpoint="/v1/messages (with system role)",
        base_url=config.PROXY_URL,
    )

    headers = {
        "Content-Type": "application/json",
        "x-api-key": config.PROXY_API_KEY,
        "anthropic-version": config.ANTHROPIC_VERSION,
    }
    payload = {
        "model": config.ANTHROPIC_MODEL,
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Say hello in one word."},
        ],
        "max_tokens": 10,
        "stream": True,
    }

    status, raw, error = capture_raw_sse(config.PROXY_URL, "/v1/messages",
                                         headers, payload)
    result.http_status = status
    result.duration_s = time.time() - start

    if status != 200:
        result.error = f"HTTP {status}: {error[:200]}"
        return result

    analyzed = analyze_raw_sse(raw)
    result.event_sequence = analyzed.event_sequence
    result.message_start_count = analyzed.message_start_count
    result.message_stop_count = analyzed.message_stop_count
    result.raw_first_20_lines = analyzed.raw_first_20_lines
    result.success = analyzed.message_start_count == 1 and analyzed.message_stop_count >= 1
    return result


def test_path_proxy_tool_use() -> PathResult:
    """Path 3c: Via LiteLLM proxy with tool_use — the ~50% failure scenario."""
    start = time.time()
    result = PathResult(
        path_name="Proxy-Anthropic+tool_use",
        endpoint="/v1/messages (with tools)",
        base_url=config.PROXY_URL,
    )

    tool_def = {
        "name": "get_weather",
        "description": "Get weather for a location",
        "input_schema": {
            "type": "object",
            "properties": {
                "location": {"type": "string"}
            },
            "required": ["location"],
        },
    }

    headers = {
        "Content-Type": "application/json",
        "x-api-key": config.PROXY_API_KEY,
        "anthropic-version": config.ANTHROPIC_VERSION,
    }
    payload = {
        "model": config.ANTHROPIC_MODEL,
        "messages": [{"role": "user", "content": "What's the weather in Beijing?"}],
        "max_tokens": 512,
        "stream": True,
        "tools": [tool_def],
    }

    status, raw, error = capture_raw_sse(config.PROXY_URL, "/v1/messages",
                                         headers, payload)
    result.http_status = status
    result.duration_s = time.time() - start

    if status != 200:
        result.error = f"HTTP {status}: {error[:200]}"
        return result

    analyzed = analyze_raw_sse(raw)
    result.event_sequence = analyzed.event_sequence
    result.event_counts = analyzed.event_counts
    result.message_start_count = analyzed.message_start_count
    result.message_stop_count = analyzed.message_stop_count
    result.has_tool_use = analyzed.has_tool_use
    result.text_length = analyzed.text_length
    result.raw_first_20_lines = analyzed.raw_first_20_lines
    result.success = (analyzed.message_start_count == 1 and
                      analyzed.message_stop_count >= 1)
    return result


def test_path_proxy_long_stream() -> PathResult:
    """Path 3d: Via LiteLLM proxy — long stream (4096 tokens)."""
    start = time.time()
    result = PathResult(
        path_name="Proxy-Anthropic+long_4k",
        endpoint="/v1/messages (4096 tokens)",
        base_url=config.PROXY_URL,
    )

    headers = {
        "Content-Type": "application/json",
        "x-api-key": config.PROXY_API_KEY,
        "anthropic-version": config.ANTHROPIC_VERSION,
    }
    payload = {
        "model": config.ANTHROPIC_MODEL,
        "messages": [{
            "role": "user",
            "content": (
                "Write a detailed explanation of how HTTP Keep-Alive works. "
                "Cover connection pooling, timeout behavior, and client handling. "
                "Write at least 1500 words."
            ),
        }],
        "max_tokens": 4096,
        "stream": True,
        "temperature": 0.1,
    }

    status, raw, error = capture_raw_sse(config.PROXY_URL, "/v1/messages",
                                         headers, payload, timeout=180)
    result.http_status = status
    result.duration_s = time.time() - start

    if status != 200:
        result.error = f"HTTP {status}: {error[:200]}"
        return result

    analyzed = analyze_raw_sse(raw)
    result.event_sequence = analyzed.event_sequence
    result.event_counts = analyzed.event_counts
    result.message_start_count = analyzed.message_start_count
    result.message_stop_count = analyzed.message_stop_count
    result.text_length = analyzed.text_length
    result.raw_first_20_lines = analyzed.raw_first_20_lines
    result.success = analyzed.message_start_count == 1 and analyzed.message_stop_count >= 1
    return result


def test_path_proxy_openai() -> PathResult:
    """Path 4: Via LiteLLM proxy using OpenAI endpoint (/v1/chat/completions)."""
    start = time.time()
    result = PathResult(
        path_name="Proxy-OpenAI",
        endpoint="/v1/chat/completions",
        base_url=config.PROXY_URL,
    )

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {config.PROXY_API_KEY}",
    }
    payload = {
        "model": config.OPENAI_MODEL,
        "messages": [{"role": "user", "content": "Say hello in one word."}],
        "max_tokens": 10,
        "stream": True,
    }

    status, raw, error = capture_raw_sse(config.PROXY_URL, "/v1/chat/completions",
                                         headers, payload)
    result.http_status = status
    result.duration_s = time.time() - start

    if status != 200:
        result.error = f"HTTP {status}: {error[:200]}"
        return result

    # Parse OpenAI-style SSE
    text = raw.decode("utf-8", errors="replace")
    lines = text.split("\n")
    result.raw_first_20_lines = [l[:120] for l in lines[:20]]

    for line in lines:
        if line.startswith("data: "):
            data_str = line[6:].strip()
            if data_str == "[DONE]":
                result.event_sequence.append("[DONE]")
                result.message_stop_count = 1
            else:
                try:
                    data = json.loads(data_str)
                    delta = data.get("choices", [{}])[0].get("delta", {})
                    content = delta.get("content", "")
                    if content:
                        result.text_length += len(content)
                        result.event_sequence.append("text_chunk")
                    finish = data.get("choices", [{}])[0].get("finish_reason")
                    if finish:
                        result.event_sequence.append(f"finish:{finish}")
                        result.message_stop_count = 1
                except (json.JSONDecodeError, IndexError, KeyError):
                    result.event_sequence.append("parse_error")
    result.success = result.message_stop_count >= 1
    return result


# ── Run all diagnostic tests ─────────────────────────────────────

def run_all(proxy: str = config.PROXY_URL, **kwargs) -> list[PathResult]:
    """Run all diagnostic path tests."""
    return [
        test_path_vllm_openai(),
        test_path_vllm_anthropic(),
        test_path_vllm_anthropic_system_msg(),
        test_path_vllm_anthropic_system_param(),
        test_path_proxy_anthropic(),
        test_path_proxy_anthropic_system_msg(),
        test_path_proxy_tool_use(),
        test_path_proxy_long_stream(),
        test_path_proxy_openai(),
    ]


def print_diagnostic(results: list[PathResult]) -> str:
    """Print a structured diagnostic report."""
    lines = []
    lines.append("=" * 72)
    lines.append("  Issue #11 — Streaming Break Diagnostic Report")
    lines.append("=" * 72)
    lines.append("")

    for r in results:
        status = "PASS ✓" if r.success else ("FAIL ✗" if r.http_status == 200 else f"HTTP {r.http_status}")
        lines.append(f"[{status}] {r.path_name}")
        lines.append(f"  Endpoint: {r.endpoint}")
        lines.append(f"  Base URL: {r.base_url}")
        lines.append(f"  Duration: {r.duration_s:.2f}s")

        if r.message_start_count > 0:
            ms_status = "✓" if r.message_start_count == 1 else "✗ DUPLICATE"
            lines.append(f"  message_start: {r.message_start_count} {ms_status}")
        if r.message_stop_count > 0:
            lines.append(f"  message_stop: {r.message_stop_count} ✓")
        if r.text_length > 0:
            lines.append(f"  Text length: {r.text_length} chars")
        if r.has_tool_use:
            lines.append(f"  Tool use: yes")
        if r.event_counts:
            lines.append(f"  Event counts: {r.event_counts}")
        if r.error:
            lines.append(f"  ERROR: {r.error[:200]}")
        if r.raw_first_20_lines:
            lines.append(f"  First SSE lines:")
            for l in r.raw_first_20_lines[:5]:
                lines.append(f"    {l}")
        lines.append("")

    # Summary
    lines.append("-" * 72)
    lines.append("SUMMARY:")

    # Check for duplicate message_start (the key issue)
    proxy_anthropic = next((r for r in results if r.path_name == "Proxy-Anthropic"), None)
    if proxy_anthropic and proxy_anthropic.message_start_count > 1:
        lines.append(f"  ✗ CRITICAL: Proxy Anthropic path has {proxy_anthropic.message_start_count} message_start events!")
        lines.append("    This is the root cause of streaming breaks in Claude Code.")
    elif proxy_anthropic and proxy_anthropic.message_start_count == 1:
        lines.append("  ✓ Proxy Anthropic path has exactly 1 message_start event")
    elif proxy_anthropic and proxy_anthropic.http_status != 200:
        lines.append(f"  ✗ Proxy Anthropic path failed: HTTP {proxy_anthropic.http_status}")

    # Check system message support
    proxy_sys = next((r for r in results if r.path_name == "Proxy-Anthropic+system"), None)
    if proxy_sys and proxy_sys.http_status != 200:
        lines.append(f"  ✗ Proxy rejects system messages in array: HTTP {proxy_sys.http_status}")
    elif proxy_sys:
        lines.append("  ✓ Proxy accepts system messages in array")

    # Check vLLM system message rejection
    vllm_sys = next((r for r in results if r.path_name == "vLLM-Anthropic+system"), None)
    if vllm_sys and vllm_sys.http_status != 200:
        lines.append(f"  ✗ vLLM Anthropic endpoint rejects system messages: HTTP {vllm_sys.http_status}")
    elif vllm_sys:
        lines.append("  ✓ vLLM Anthropic endpoint accepts system messages")

    # Check vLLM system param
    vllm_sys_param = next((r for r in results if r.path_name == "vLLM-Anthropic+system_param"), None)
    if vllm_sys_param and vllm_sys_param.success:
        lines.append("  ✓ vLLM Anthropic endpoint accepts system as separate param")
    elif vllm_sys_param:
        lines.append(f"  ✗ vLLM Anthropic endpoint rejects system param: {vllm_sys_param.error}")

    # Check tool_use
    proxy_tool = next((r for r in results if r.path_name == "Proxy-Anthropic+tool_use"), None)
    if proxy_tool:
        if proxy_tool.message_start_count > 1:
            lines.append(f"  ✗ Tool-use path has {proxy_tool.message_start_count} message_start events")
        elif proxy_tool.success:
            lines.append("  ✓ Tool-use path is clean (1 message_start, has message_stop)")
        else:
            lines.append(f"  ✗ Tool-use path failed: {proxy_tool.error}")

    lines.append("-" * 72)
    return "\n".join(lines)
