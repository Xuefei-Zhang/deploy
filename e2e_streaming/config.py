import os

# 本机实际链路：LiteLLM proxy 15721 → vLLM backend 9070（见 AGENTS.md）。
# 默认值与本机生产端口一致，环境变量可覆盖。
PROXY_URL = os.environ.get("PROXY_URL", "http://localhost:15721")
VLLM_URL = os.environ.get("VLLM_URL", "http://localhost:9070")
# 默认值与本机生产代理一致（同 proxy-switch 测试与 CI workflow 中使用的 key）。
# 93e4864 重写时 PROXY_API_KEY 默认被改成空串，会导致所有 API 测试 401。
PROXY_API_KEY = os.environ.get("PROXY_API_KEY", "sk-litellm-proxy")
VLLM_API_KEY = os.environ.get("VLLM_API_KEY", "sk-vllm-local")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-20250514")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o")
LONG_STREAM_MAX_TOKENS = int(os.environ.get("LONG_STREAM_MAX_TOKENS", "4096"))
TEST_TIMEOUT = int(os.environ.get("TEST_TIMEOUT", "120"))
# 93e4864 重写时误删了下面这些（main 上有 E2E_* 前缀版本），
# tests 模块 import 时即 AttributeError。按 main 的默认值恢复。
CONNECT_TIMEOUT = int(os.environ.get("CONNECT_TIMEOUT", "10"))
AGENT_TIMEOUT = int(os.environ.get("AGENT_TIMEOUT", "300"))
TOOL_CALL_MAX_ROUNDS = int(os.environ.get("TOOL_CALL_MAX_ROUNDS", "5"))
MULTI_TURN_ROUNDS = int(os.environ.get("MULTI_TURN_ROUNDS", "3"))

# ── Agent CLIs (test_multi_agent) ──────────────────────────────
AGENT_CLAUDE_CMD = os.environ.get("AGENT_CLAUDE_CMD", "claude")
AGENT_OMP_CMD = os.environ.get("AGENT_OMP_CMD", "omp")
AGENT_GROK_CMD = os.environ.get("AGENT_GROK_CMD", "grok")
AGENT_CODEX_CMD = os.environ.get("AGENT_CODEX_CMD", "codex")

# ── Anthropic API header ───────────────────────────────────────
ANTHROPIC_VERSION = "2023-06-01"
