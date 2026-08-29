"""
e2e-streaming — End-to-end chain link tests for the proxy chain.

Tests the full Agent → LiteLLM (15721) → vLLM (9070) path via:
- Anthropic API (/v1/messages)
- OpenAI API (/v1/chat/completions)
- Agent CLIs (claude, omp, grok, codex)
- Multi-turn, long-task, and tool-use scenarios

Usage:
    python3 -m e2e_streaming              # API tests (default)
    python3 -m e2e_streaming --all        # All groups
    python3 -m e2e_streaming --json out.json  # JSON report
"""
from .config import (
    PROXY_URL,
    VLLM_URL,
    PROXY_API_KEY,
    ANTHROPIC_MODEL,
    OPENAI_MODEL,
    TEST_TIMEOUT,
    CONNECT_TIMEOUT,
    AGENT_TIMEOUT,
)
from .sse import (
    parse_anthropic_sse,
    parse_openai_sse,
    analyze_anthropic_stream,
    analyze_openai_stream,
    StreamAnalysis,
)

__all__ = [
    "PROXY_URL",
    "VLLM_URL",
    "PROXY_API_KEY",
    "ANTHROPIC_MODEL",
    "OPENAI_MODEL",
    "TEST_TIMEOUT",
    "CONNECT_TIMEOUT",
    "AGENT_TIMEOUT",
    "parse_anthropic_sse",
    "parse_openai_sse",
    "analyze_anthropic_stream",
    "analyze_openai_stream",
    "StreamAnalysis",
]
