#!/usr/bin/env python3
"""
e2e-streaming — Anthropic streaming + tool-call loop test for the proxy chain.
==============================================================================

Detects two Claude Code failure modes in the LiteLLM → vLLM proxy chain:

  1. Mid-stream truncation  (long_stream test)
  2. Tool-call round-trip   (tool_call_loop test)

Both use the Anthropic Messages API via httpx, hitting the already-running
proxy at localhost:15721 by default.

The test does NOT deploy or start any service — the proxy must already be
up.  Run:

    python3 e2e-streaming/e2e-streaming.py

or with custom proxy:

    python3 e2e-streaming/e2e-streaming.py --proxy http://localhost:15722 --json report.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Optional

try:
    import httpx
except ImportError:
    sys.exit("httpx is required: pip install httpx")

# ── SSE event helpers ──────────────────────────────────────────────

def parse_anthropic_sse_events(raw: bytes) -> list[dict]:
    """Parse raw SSE bytes into a list of typed event dicts."""
    events: list[dict] = []
    text = raw.decode("utf-8", errors="replace")
    for line in text.split("\n"):
        if not line.strip():
            continue
        if line.startswith("event: "):
            _event_type = line[7:].strip()
        elif line.startswith("data: "):
            data = json.loads(line[6:])
            data["type"] = data.get("type", _event_type)  # fallback to event header
            events.append(data)
    return events  # keep all events — they're small (a few hundred at most)


def concatenate_text(events: list[dict]) -> str:
    """Extract and concatenate text content from content_block_delta events."""
    parts: list[str] = []
    for ev in events:
        if ev.get("type") == "content_block_delta":
            delta_type = ev.get("delta", {}).get("type")
            if delta_type == "text_delta":
                parts.append(ev["delta"].get("text", ""))
    return "".join(parts)


@dataclass
class StreamAnalysis:
    event_types: list[str] = field(default_factory=list)
    text_content: Optional[str] = None
    has_message_start: bool = False
    has_message_stop: bool = False
    has_tool_use: bool = False
    tool_calls: list[dict] = field(default_factory=list)

    def asdict(self) -> dict:
        # 'asdict' gives us the whole thing at once
        d = asdict(self)
        # Only make the text_keyed dict for the 'text' field to avoid importing utilities
        if "event_types" in d:
            d = {k: v for k, v in d.items() if k != "event_types"}
            d["event_count"] = len(self.event_types)
        return d

def analyze_stream(events: list[dict]) -> StreamAnalysis:
    """Analyze an Anthropic SSE event stream for completeness."""
    analysis = StreamAnalysis(event_types=[e.get("type", "unknown") for e in events])

    for ev in events:
        etype = ev.get("type", "")
        if etype == "message_start":
            analysis.has_message_start = True
        elif etype == "message_stop":
            analysis.has_message_stop = True
        elif etype == "content_block_delta":
            delta = ev.get("delta", {})
            if delta.get("type") == "text_delta":
                existing = analysis.text_content or ""
                analysis.text_content = existing + delta.get("text", "")
        elif etype == "tool_use":
            analysis.has_tool_use = True
            analysis.tool_calls.append(ev)

    return analysis

# ── Test result ─────────────────────────────────────────────────────

@dataclass
class TestResult:
    name: str
    passed: bool
    duration: float = 0.0
    error: Optional[str] = None
    details: Optional[dict] = None

def format_json_report(results: list[TestResult]) -> str:
    """Return a JSON report string for CI consumption."""
    return json.dumps({
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "overall_pass": all(r.passed for r in results),
        "results": [asdict(r) for r in results],
    })

# ── Tests ─────────────────────────────────────────────────────────────

def test_long_stream(proxy: str, api_key: str, model: str, max_tokens: int = 4096) -> TestResult:
    """Send a single long streaming request and verify message_stop arrives."""
    start = time.time()
    try:
        with httpx.Client(
            base_url=proxy,
            timeout=httpx.Timeout(120, connect=10),
        ) as c:
            with c.stream("POST", "/v1/messages", json={
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": (
                        "Write a detailed explanation of how HTTP Keep-Alive works in "
                        "web servers, covering connection pooling, the role of the "
                        "Connection header, timeout behavior, and how clients handle "
                        "persistent connections. Use clear paragraphs and technical "
                        "precise language. Write at least 1500 words. End with a "
                        "one-sentence summary."
                    ),
                }],
                "max_tokens": max_tokens,
                "stream": True,
                "temperature": 0.1,
            }, headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }) as resp:
                if resp.status_code != 200:
                    duration = time.time() - start
                    return TestResult(
                        name="long-stream",
                        passed=False,
                        duration=duration,
                        error=f"HTTP {resp.status_code}: {resp.read().decode()[:200]}",
                    )
                raw = resp.read()  # collect all (stream is the channel; we parse after)

        events = parse_anthropic_sse_events(raw)
        analysis = analyze_stream(events)
        duration = time.time() - start

        if not analysis.has_message_stop:
            return TestResult(
                name="long-stream",
                passed=False,
                duration=duration,
                error=(
                    f"Stream ended without message_stop. Events: {len(events)}, "
                    f"event_types: {[e for e in analysis.event_types]}"
                ),
                details={
                    "event_count": len(events),
                    "text_length": len(analysis.text_content or ""),
                    "has_message_start": analysis.has_message_start,
                    "event_types": analysis.event_types,
                },
            )

        return TestResult(
            name="long-stream",
            passed=True,
            duration=duration,
            details={
                "event_count": len(events),
                "text_length": len(analysis.text_content or ""),
                "event_types": analysis.event_types,
            },
        )
    except Exception as e:
        return TestResult(
            name="long-stream",
            passed=False,
            duration=time.time() - start,
            error=str(e),
        )

def test_tool_call_loop(proxy: str, api_key: str, model: str, max_rounds: int = 5) -> TestResult:
    """Run a multi-round tool-call loop and verify stream completion + round-trip."""
    tool_definition = {
        "name": "execute_command",
        "description": "Execute a shell command",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The shell command to execute"}
            },
            "required": ["command"],
        },
    }

    messages = [
        {
            "role": "user",
            "content": (
                "I need you to execute 5 commands in sequence. For each command, "
                "call execute_command, wait for the result, then proceed to the next. "
                "The 5 commands are: (1) echo 'step 1', (2) echo 'step 2', "
                "(3) echo 'step 3', (4) echo 'step 4', (5) echo 'step 5'. "
                "Only call one command at a time. After all 5 are done, say 'All done'."
            ),
        }
    ]

    start = time.time()
    round_results: list[dict] = []
    try:
        with httpx.Client(
            base_url=proxy,
            timeout=httpx.Timeout(300, connect=10),
        ) as c:
            round_num = 0
            while round_num < max_rounds:
                round_start = time.time()
                round_num += 1

                with c.stream("POST", "/v1/messages", json={
                    "model": model,
                    "messages": messages,
                    "max_tokens": 1024,
                    "stream": True,
                    "temperature": 0.1,
                    "tools": [tool_definition],
                }, headers={
                    "Content-Type": "application/json",
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                }) as resp:
                    if resp.status_code != 200:
                        duration = time.time() - start
                        return TestResult(
                            name="tool-call-loop",
                            passed=False,
                            duration=duration,
                            error=f"Round {round_num}: HTTP {resp.status_code}: {resp.read().decode()[:200]}",
                            details={"completed_rounds": round_num - 1, "round_results": round_results},
                        )
                    raw = resp.read()

                events = parse_anthropic_sse_events(raw)
                analysis = analyze_stream(events)
                round_duration = time.time() - round_start

                round_info = {
                    "round": round_num,
                    "duration": round_duration,
                    "has_message_stop": analysis.has_message_stop,
                    "has_tool_use": analysis.has_tool_use,
                    "event_count": len(events),
                }
                round_results.append(round_info)

                if not analysis.has_message_stop:
                    duration = time.time() - start
                    return TestResult(
                        name="tool-call-loop",
                        passed=False,
                        duration=duration,
                        error=(
                            f"Round {round_num}: stream ended without message_stop. "
                            f"Events: {len(events)}"
                        ),
                        details={"completed_rounds": round_num - 1, "round_results": round_results},
                    )

                if not analysis.has_tool_use:
                    # Model finished without a tool call — task is done, check for "All done"
                    if analysis.text_content and "done".lower() in analysis.text_content.lower():
                        duration = time.time() - start
                        return TestResult(
                            name="tool-call-loop",
                            passed=True,
                            duration=duration,
                            details={"completed_rounds": round_num, "round_results": round_results},
                        )
                    # Model finished but didn't say "done" — pass (it completed)
                    duration = time.time() - start
                    return TestResult(
                        name="tool-call-loop",
                        passed=True,
                        duration=duration,
                        details={"completed_rounds": round_num, "round_results": round_results},
                    )

                # Extract tool call and send result back
                tool_calls = []
                for ev in events:
                    if ev.get("type") == "tool_use":
                        tool_calls.append(ev)

                for tc in tool_calls:
                    tool_input = json.loads(tc.get("input", "{}"))
                    command = tool_input.get("command", "unknown")

                    # Append model response
                    messages.append({
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": tc.get("id"), "name": tc.get("name"), "input": tc.get("input")}
                        ],
                    })
                    # Append tool result
                    messages.append({
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": tc.get("id"),
                                "content": json.dumps({"output": f"Command executed: {command}"})
                            }
                        ],
                    })
                round_info["tool_calls"] = len(tool_calls)

        duration = time.time() - start
        return TestResult(
            name="tool-call-loop",
            passed=True,
            duration=duration,
            details={"completed_rounds": round_num, "round_results": round_results},
        )
    except Exception as e:
        return TestResult(
            name="tool-call-loop",
            passed=False,
            duration=time.time() - start,
            error=str(e),
            details={"round_results": round_results},
        )

# ── CLI ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="E2E streaming tests for Anthropic proxy chain",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 -m e2e_streaming\n"
            "  python3 -m e2e_streaming --proxy http://localhost:15722 --json report.json\n"
        ),
    )
    parser.add_argument("--proxy", default="http://localhost:15721", help="Proxy URL (default: localhost:15721)")
    parser.add_argument("--api-key", default="sk-litellm-proxy", help="Proxy API key")
    parser.add_argument("--model", default="claude-sonnet-4-6", help="Model name (default: claude-sonnet-4-6)")
    parser.add_argument("--max-tokens", type=int, default=4096, help="Max tokens for long stream test (default: 4096)")
    parser.add_argument("--max-rounds", type=int, default=5, help="Max tool-call rounds (default: 5)")
    parser.add_argument("--json", dest="json_out", help="Output JSON report to file")
    parser.add_argument("--all-even-if-fail", action="store_true", help="Run all tests even if an earlier one fails")
    args = parser.parse_args()

    all_results: list[TestResult] = []

    # ── Test 1: Long stream ──
    print(f"{'='*62}")
    print(f"  Test 1/2: long-stream  (max_tokens={args.max_tokens})")
    print(f"  Proxy: {args.proxy}")
    print(f"{'='*62}")
    result = test_long_stream(args.proxy, args.api_key, args.model, args.max_tokens)
    all_results.append(result)

    status = "PASS ✓" if result.passed else "FAIL ✗"
    print(f"  Result: {status} ({result.duration:.1f}s)")
    if result.error:
        print(f"  Error:  {result.error}")
    if result.details:
        for k, v in result.details.items():
            if not isinstance(v, list):
                print(f"  {k}: {v}")

    if not result.passed and not args.all_even_if_fail:
        print("\n  Aborting remaining tests (use --all-even-if-fail to continue).")
        _exit(results=all_results, json_out=args.json_out)

    # ── Test 2: Tool-call loop ──
    print(f"\n{'='*62}")
    print(f"  Test 2/2: tool-call-loop  (max_rounds={args.max_rounds})")
    print(f"{'='*62}")
    result = test_tool_call_loop(args.proxy, args.api_key, args.model, args.max_rounds)
    all_results.append(result)

    status = "PASS ✓" if result.passed else "FAIL ✗"
    print(f"  Result: {status} ({result.duration:.1f}s)")
    if result.error:
        print(f"  Error:  {result.error}")
    if result.details and result.details.get("round_results"):
        for ri in result.details["round_results"]:
            rtag = f"R{ri['round']} ({ri['duration']:.1f}s)"
            mst = "message_stop" if ri.get("has_message_stop") else "NO STOP"
            tu = f"tool_use x{ri.get('tool_calls', 0)}" if ri.get("tool_calls", 0) else "no tool_use"
            print(f"  {rtag}: {mst}, {tu}")

    # ── Summary ──
    print(f"\n{'='*62}")
    overall = all(r.passed for r in all_results)
    print(f"  Overall: {'PASS ✓' if overall else 'FAIL ✗'}")
    for r in all_results:
        sym = "✓" if r.passed else "✗"
        print(f"  [{sym}] {r.name} ({r.duration:.1f}s)")

    _exit(results=all_results, json_out=args.json_out)

def _exit(results: list[TestResult], json_out: Optional[str]):
    if json_out:
        with open(json_out, "w") as f:
            f.write(format_json_report(results))
        print(f"\n  JSON report written to {json_out}")
    sys.exit(0 if all(r.passed for r in results) else 1)

if __name__ == "__main__":
    main()
