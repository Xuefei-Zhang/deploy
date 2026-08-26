import os

PROXY_URL = os.environ.get("PROXY_URL", "http://localhost:8080")
PROXY_API_KEY = os.environ.get("PROXY_API_KEY", "")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-20250514")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o")
LONG_STREAM_MAX_TOKENS = int(os.environ.get("LONG_STREAM_MAX_TOKENS", "4096"))
TEST_TIMEOUT = int(os.environ.get("TEST_TIMEOUT", "120"))
TOOL_CALL_MAX_ROUNDS = int(os.environ.get("TOOL_CALL_MAX_ROUNDS", "5"))
MULTI_TURN_ROUNDS = int(os.environ.get("MULTI_TURN_ROUNDS", "3"))
