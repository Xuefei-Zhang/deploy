"""
e2e-streaming configuration.

All testable parameters live here. Override via environment variables or CLI args.
"""
from __future__ import annotations

import os


# ── Service endpoints ──────────────────────────────────────────
PROXY_URL: str = os.environ.get("E2E_PROXY_URL", "http://localhost:15721")
VLLM_URL: str = os.environ.get("E2E_VLLM_URL", "http://localhost:9070")

# ── Authentication ─────────────────────────────────────────────
PROXY_API_KEY: str = os.environ.get("E2E_PROXY_API_KEY", "sk-litellm-proxy")
VLLM_API_KEY: str = os.environ.get("E2E_VLLM_API_KEY", "sk-vllm-local")

# ── Model names ────────────────────────────────────────────────
# Anthropic API model name (as registered in LiteLLM proxy)
ANTHROPIC_MODEL: str = os.environ.get("E2E_ANTHROPIC_MODEL", "claude-sonnet-4-6")
# OpenAI API model name (as served by vLLM / registered in LiteLLM)
OPENAI_MODEL: str = os.environ.get("E2E_OPENAI_MODEL", "Qwen3.6-27B-FP8")

# ── Timeouts ───────────────────────────────────────────────────
TEST_TIMEOUT: int = int(os.environ.get("E2E_TEST_TIMEOUT", "120"))
CONNECT_TIMEOUT: int = int(os.environ.get("E2E_CONNECT_TIMEOUT", "10"))
AGENT_TIMEOUT: int = int(os.environ.get("E2E_AGENT_TIMEOUT", "300"))

# ── Test parameters ────────────────────────────────────────────
LONG_STREAM_MAX_TOKENS: int = int(os.environ.get("E2E_LONG_STREAM_TOKENS", "4096"))
TOOL_CALL_MAX_ROUNDS: int = int(os.environ.get("E2E_TOOL_CALL_ROUNDS", "5"))
MULTI_TURN_ROUNDS: int = int(os.environ.get("E2E_MULTI_TURN_ROUNDS", "5"))

# ── Agent CLIs ─────────────────────────────────────────────────
AGENT_CLAUDE_CMD: str = os.environ.get("E2E_CLAUDE_CMD", "claude")
AGENT_OMP_CMD: str = os.environ.get("E2E_OMP_CMD", "omp")
AGENT_GROK_CMD: str = os.environ.get("E2E_GROK_CMD", "grok")
AGENT_CODEX_CMD: str = os.environ.get("E2E_CODEX_CMD", "codex")

# ── Anthropic-specific headers ─────────────────────────────────
ANTHROPIC_VERSION: str = "2023-06-01"
