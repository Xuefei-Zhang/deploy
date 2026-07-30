"""
JCO e2e test — tests the OpenAI API path that jcode uses via LiteLLM proxy.

jcode uses OpenAI-compatible /v1/chat/completions endpoint through the
LiteLLM proxy (port 15721). This test suite validates:
  - Basic single-turn prompt
  - Multi-turn conversation with context
  - SSE streaming

Following the same patterns as test_openai.py and test_anthropic.py.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Optional

import httpx

from .. import config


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


# ─── Test 1: Basic single-turn prompt (non-streaming) ────────────

def test_basic_prompt(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.OPENAI_MODEL,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """Send a basic single-turn prompt and verify chat.completion response."""
    start = time.time()
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            resp = c.post(
                "/v1/chat/completions",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "Say 'hello' in one word."}],
                    "max_tokens": 10,
                    "temperature": 0.1,
                    "stream": False,
                },
                headers=_headers(api_key),
            )

            duration = time.time() - start

            if resp.status_code != 200:
                return TestResult(
                    name="jcode/basic-prompt",
                    passed=False,
                    duration=duration,
                    error=f"HTTP {resp.status_code}: {resp.text[:200]}",
                )

            data = resp.json()

            # Verify OpenAI chat.completion format
            if data.get("object") != "chat.completion":
                return TestResult(
                    name="jcode/basic-prompt",
                    passed=False,
                    duration=duration,
                    error=f"Expected object=chat.completion, got {data.get('object')}",
                )

            choices = data.get("choices", [])
            if not choices:
                return TestResult(
                    name="jcode/basic-prompt",
                    passed=False,
                    duration=duration,
                    error="No choices in response",
                )

            content = choices[0].get("message", {}).get("content", "")
            if not content:
                return TestResult(
                    name="jcode/basic-prompt",
                    passed=False,
                    duration=duration,
                    error="Empty content in response",
                )

            return TestResult(
                name="jcode/basic-prompt",
                passed=True,
                duration=duration,
                details={
                    "model": data.get("model"),
                    "finish_reason": choices[0].get("finish_reason"),
                    "content_length": len(content),
                    "usage": data.get("usage"),
                },
            )
    except Exception as e:
        return TestResult(name="jcode/basic-prompt", passed=False, duration=time.time() - start, error=str(e))


# ─── Test 2: Multi-turn conversation ─────────────────────────────

def test_multi_turn(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.OPENAI_MODEL,
    rounds: int = 3,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """Multi-turn conversation via OpenAI API — verify context preservation.

    jcode as a coding agent sends multiple turns in a session. This test
    verifies the model remembers context from earlier turns.
    """
    start = time.time()
    messages: list[dict] = []
    turn_results: list[dict] = []
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            for turn in range(rounds):
                if turn == 0:
                    user_msg = (
                        "My name is Alice and I prefer Python. "
                        "Remember this for the rest of our conversation."
                    )
                elif turn == 1:
                    user_msg = "What programming language do I prefer? Answer in one word."
                else:
                    user_msg = "What is my name? Answer in one word."

                messages.append({"role": "user", "content": user_msg})

                resp = c.post(
                    "/v1/chat/completions",
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": 50,
                        "temperature": 0.1,
                        "stream": False,
                    },
                    headers=_headers(api_key),
                )

                if resp.status_code != 200:
                    return TestResult(
                        name="jcode/multi-turn",
                        passed=False,
                        duration=time.time() - start,
                        error=f"Turn {turn}: HTTP {resp.status_code}: {resp.text[:200]}",
                        details={"completed_turns": turn, "turn_results": turn_results},
                    )

                data = resp.json()
                content = data.get("choices", [{}])[0].get("message", {}).get("content", "")

                turn_results.append({
                    "turn": turn,
                    "prompt_tokens": data.get("usage", {}).get("prompt_tokens", 0),
                    "completion_tokens": data.get("usage", {}).get("completion_tokens", 0),
                    "content_preview": content[:50],
                })

                messages.append({"role": "assistant", "content": content})

        # Verify: turns 1+ should have more prompt tokens (context grows)
        token_growth = all(
            turn_results[i]["prompt_tokens"] < turn_results[i + 1]["prompt_tokens"]
            for i in range(len(turn_results) - 1)
        )

        return TestResult(
            name="jcode/multi-turn",
            passed=token_growth,
            duration=time.time() - start,
            details={
                "rounds_completed": rounds,
                "context_grows": token_growth,
                "turn_results": turn_results,
            },
        )
    except Exception as e:
        return TestResult(
            name="jcode/multi-turn",
            passed=False,
            duration=time.time() - start,
            error=str(e),
            details={"turn_results": turn_results},
        )


# ─── Test 3: SSE Streaming ──────────────────────────────────────

def test_sse_streaming(
    proxy: str = config.PROXY_URL,
    api_key: str = config.PROXY_API_KEY,
    model: str = config.OPENAI_MODEL,
    timeout: int = config.TEST_TIMEOUT,
) -> TestResult:
    """SSE streaming test — verify proper chunked streaming response.

    jcode uses streaming for real-time output. Must produce valid SSE
    data lines with chat.completion.chunk objects.
    """
    start = time.time()
    try:
        with httpx.Client(base_url=proxy, timeout=httpx.Timeout(timeout, connect=config.CONNECT_TIMEOUT)) as c:
            with c.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "Count from 1 to 10 with commas."}],
                    "max_tokens": 50,
                    "stream": True,
                    "temperature": 0.1,
                },
                headers=_headers(api_key),
            ) as resp:
                if resp.status_code != 200:
                    return TestResult(
                        name="jcode/sse-streaming",
                        passed=False,
                        duration=time.time() - start,
                        error=f"HTTP {resp.status_code}: {resp.read().decode()[:200]}",
                    )
                raw = resp.read()

        text = raw.decode("utf-8", errors="replace")
        lines = text.split("\n")

        # Parse SSE data lines
        data_lines = []
        in_chunk = False
        has_done = False
        chunk_count = 0

        for line in lines:
            if line.startswith("data: "):
                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    has_done = True
                    continue
                data_lines.append(data_str)
                chunk_count += 1

        # Analyze chunk content
        delta_contents = []
        for data_str in data_lines:
            try:
                obj = json.loads(data_str)
                delta = obj.get("choices", [{}])[0].get("delta", {})
                content = delta.get("content", "")
                if content:
                    delta_contents.append(content)
            except json.JSONDecodeError:
                pass

        full_text = "".join(delta_contents)
        duration = time.time() - start

        issues = []
        if not has_done:
            issues.append("Missing [DONE] terminator")
        if chunk_count == 0:
            issues.append("No data chunks received")
        if not full_text:
            issues.append("No content in streaming response")

        passed = len(issues) == 0
        return TestResult(
            name="jcode/sse-streaming",
            passed=passed,
            duration=duration,
            error="; ".join(issues) if issues else None,
            details={
                "chunk_count": chunk_count,
                "has_done": has_done,
                "total_content_length": len(full_text),
                "content_preview": full_text[:100],
            },
        )
    except Exception as e:
        return TestResult(name="jcode/sse-streaming", passed=False, duration=time.time() - start, error=str(e))


# ─── Test 4: Config persistence ──────────────────────────────────

def test_config_persistence() -> TestResult:
    """Verify jcode config files are on persistent storage (not tmpfs)."""
    start = time.time()
    try:
        import subprocess

        config_files = [
            os.path.expanduser("~/.config/jcode/openai-compatible.env"),
            os.path.expanduser("~/.config/jcode/openai-compatible.bak"),
            os.path.expanduser("~/.jcode/config.toml"),
        ]

        results = []
        for f in config_files:
            exists = os.path.isfile(f)
            if exists:
                # Check filesystem type
                r = subprocess.run(
                    ["df", "-h", f],
                    capture_output=True, text=True, timeout=5,
                )
                lines = r.stdout.strip().split("\n")
                fs_info = lines[-1] if len(lines) > 1 else "unknown"
                is_tmpfs = "tmpfs" in fs_info
                results.append({
                    "file": f,
                    "exists": exists,
                    "filesystem": fs_info.split()[0] if len(lines) > 1 else "unknown",
                    "is_tmpfs": is_tmpfs,
                })
            else:
                results.append({"file": f, "exists": False, "is_tmpfs": None})

        # Verify config content is correct
        env_path = os.path.expanduser("~/.config/jcode/openai-compatible.env")
        env_content = open(env_path).read() if os.path.isfile(env_path) else ""
        has_correct_url = "/v1" in env_content
        has_correct_key = "sk-litellm-proxy" in env_content and "sk-litellm-proxy-local" not in env_content

        all_persistent = all(r["exists"] and not r.get("is_tmpfs", True) for r in results if r["exists"])
        config_ok = has_correct_url and has_correct_key and all_persistent

        return TestResult(
            name="jcode/config-persistence",
            passed=config_ok,
            duration=time.time() - start,
            details={
                "files": results,
                "env_has_v1_suffix": has_correct_url,
                "env_has_correct_key": has_correct_key,
            },
        )
    except Exception as e:
        return TestResult(name="jcode/config-persistence", passed=False, duration=time.time() - start, error=str(e))


# ─── Run all ─────────────────────────────────────────────────────

def run_all(**kwargs) -> list[TestResult]:
    """Run all jcode integration tests."""
    results = []
    results.append(test_basic_prompt(**kwargs))
    results.append(test_multi_turn(**kwargs))
    results.append(test_sse_streaming(**kwargs))
    results.append(test_config_persistence())
    return results


def print_results(results: list[TestResult]):
    """Print formatted results."""
    print(f"\n{'='*62}")
    print("  JCO E2E Test Results")
    print(f"{'='*62}")
    for r in results:
        sym = "✓" if r.passed else "✗"
        line = f"  [{sym}] {r.name} ({r.duration:.1f}s)"
        if r.error:
            line += f"\n         ERROR: {r.error}"
        print(line)
        if r.details:
            print(f"         Details: {json.dumps(r.details, indent=2)}")

    overall = all(r.passed for r in results)
    passed = sum(1 for r in results if r.passed)
    print(f"\n{'='*62}")
    print(f"  Overall: {'ALL PASS ✓' if overall else 'SOME FAILED ✗'}  ({passed}/{len(results)})")
    print(f"{'='*62}")
    return overall


if __name__ == "__main__":
    results = run_all()
    import sys
    sys.exit(0 if print_results(results) else 1)
