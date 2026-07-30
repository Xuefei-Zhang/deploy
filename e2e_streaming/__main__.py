"""
e2e-streaming — Unified entry point for chain link tests.

Usage:
    python3 -m e2e_streaming                    # Run all API tests (Anthropic + OpenAI)
    python3 -m e2e_streaming --group anthropic  # Anthropic only
    python3 -m e2e_streaming --group openai     # OpenAI only
    python3 -m e2e_streaming --group agents     # Agent tests
    python3 -m e2e_streaming --group scenarios  # Scenario tests
    python3 -m e2e_streaming --all              # Everything
    python3 -m e2e_streaming --json report.json # JSON output

All tests assume services are already running (vLLM on 9070, LiteLLM on 15721).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from typing import Optional

from . import config
from .tests import test_anthropic, test_openai, test_multi_agent, test_scenarios, test_jcode


def format_json_report(results: list) -> str:
    """Return a JSON report string for CI consumption."""
    return json.dumps({
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "overall_pass": all(r.passed for r in results),
        "total": len(results),
        "passed": sum(1 for r in results if r.passed),
        "failed": sum(1 for r in results if not r.passed),
        "results": [asdict(r) for r in results],
    }, indent=2)


def print_summary(results: list) -> None:
    """Print human-readable summary."""
    print(f"\n{'='*62}")
    overall = all(r.passed for r in results)
    passed = sum(1 for r in results if r.passed)
    print(f"  Overall: {'PASS ✓' if overall else 'FAIL ✗'}  ({passed}/{len(results)})")
    for r in results:
        sym = "✓" if r.passed else "✗"
        line = f"  [{sym}] {r.name} ({r.duration:.1f}s)"
        if r.error:
            line += f"  ERROR: {r.error}"
        print(line)
    print(f"{'='*62}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="E2E streaming tests for proxy chain (Anthropic + OpenAI + Agents)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--proxy", default=config.PROXY_URL, help="Proxy URL")
    parser.add_argument("--api-key", default=config.PROXY_API_KEY, help="Proxy API key")
    parser.add_argument("--anthropic-model", default=config.ANTHROPIC_MODEL, help="Anthropic model name")
    parser.add_argument("--openai-model", default=config.OPENAI_MODEL, help="OpenAI model name")
    parser.add_argument("--max-tokens", type=int, default=config.LONG_STREAM_MAX_TOKENS, help="Max tokens for long stream")
    parser.add_argument("--max-rounds", type=int, default=config.TOOL_CALL_MAX_ROUNDS, help="Max tool-call rounds")
    parser.add_argument(
        "--group", choices=["anthropic", "openai", "agents", "scenarios", "jcode"],
        help="Run a specific test group only",
    )
    parser.add_argument("--all", action="store_true", help="Run ALL test groups (including agents)")
    parser.add_argument("--json", dest="json_out", help="Output JSON report to file")
    parser.add_argument("--all-even-if-fail", action="store_true", help="Continue on failure")
    args = parser.parse_args(argv)

    all_results: list = []
    groups_to_run = []

    if args.all:
        groups_to_run = ["anthropic", "openai", "agents", "scenarios", "jcode"]
    elif args.group:
        groups_to_run = [args.group]
    else:
        # Default: API tests only (Anthropic + OpenAI)
        groups_to_run = ["anthropic", "openai"]

    kwargs = {
        "proxy": args.proxy,
        "api_key": args.api_key,
        "timeout": config.TEST_TIMEOUT,
    }

    for group in groups_to_run:
        print(f"\n{'='*62}")
        print(f"  Group: {group.upper()}")
        print(f"{'='*62}")

        if group == "anthropic":
            results = test_anthropic.run_all(
                proxy=args.proxy,
                api_key=args.api_key,
                model=args.anthropic_model,
                max_tokens=args.max_tokens,
                max_rounds=args.max_rounds,
                timeout=config.TEST_TIMEOUT,
            )
        elif group == "openai":
            results = test_openai.run_all(
                proxy=args.proxy,
                api_key=args.api_key,
                model=args.openai_model,
                max_tokens=args.max_tokens,
                max_rounds=args.max_rounds,
                timeout=config.TEST_TIMEOUT,
            )
        elif group == "agents":
            results = test_multi_agent.run_all(
                proxy=args.proxy,
                api_key=args.api_key,
                timeout=config.AGENT_TIMEOUT,
            )
        elif group == "scenarios":
            results = test_scenarios.run_all(
                proxy=args.proxy,
                api_key=args.api_key,
                model=args.anthropic_model,
                timeout=config.TEST_TIMEOUT,
            )
        elif group == "jcode":
            results = test_jcode.run_all(
                proxy=args.proxy,
                api_key=args.api_key,
                timeout=config.TEST_TIMEOUT,
            )
        else:
            continue

        for r in results:
            status = "PASS ✓" if r.passed else "FAIL ✗"
            print(f"  [{status}] {r.name} ({r.duration:.1f}s)")
            if r.error:
                print(f"         ERROR: {r.error}")

        all_results.extend(results)

        if not args.all_even_if_fail:
            group_failed = any(not r.passed for r in results)
            if group_failed:
                print(f"\n  Group '{group}' has failures. Stopping (use --all-even-if-fail to continue).")
                break

    print_summary(all_results)

    if args.json_out:
        with open(args.json_out, "w") as f:
            f.write(format_json_report(all_results))
        print(f"\n  JSON report written to {args.json_out}")

    return 0 if all(r.passed for r in all_results) else 1


if __name__ == "__main__":
    sys.exit(main())
