# T03 — Code Review Report

**Date**: 2026-07-20
**Scope**: `e2e-streaming/e2e-streaming.py`, `proxy-switch/tests/test-cloudcode-simulation.py`, `proxy-switch/core/sub_agent_test.py`, `model-deploy/e2e-test.py`

---

## 1. e2e-streaming/e2e-streaming.py

### Strengths
- **httpx-based**: Modern async-capable HTTP client, proper timeout handling
- **SSE parsing**: `parse_anthropic_sse_events()` is clean and correct for Anthropic format
- **StreamAnalysis**: Good abstraction — captures event types, message boundaries, tool_use detection
- **TestResult dataclass**: Consistent return type, includes duration, error, details
- **JSON report**: `format_json_report()` produces CI-consumable output
- **Two substantive tests**: `test_long_stream` and `test_tool_call_loop` cover the most critical failure modes
- **No service management**: Correctly assumes services are already running (lightweight CI-friendly)

### Weaknesses
- **Anthropic-only**: No OpenAI API (`/v1/chat/completions`) tests at all
- **No basic_stream test**: Jumps straight to long_stream; a quick sanity check is missing
- **No multi-turn test**: Conversation context preservation is untested
- **Hardcoded config**: Proxy URL, API key, model name are CLI defaults but not externalized to a config file
- **SSE parser is Anthropic-specific**: `event:` + `data:` format with `content_block_delta` etc. won't work for OpenAI SSE
- **No module structure**: Single file, not importable as a package
- **Tool call loop sends fake results**: The tool results are `{"output": "Command executed: echo 'step 1'"}` — this works for testing the round-trip but doesn't verify actual tool execution

### Verdict
**Suitable as extension foundation.** The SSE parsing, TestResult, StreamAnalysis, and httpx patterns are solid. The Anthropic tests can be migrated into `tests/test_anthropic.py` with minimal changes. The SSE parser needs to be generalized for OpenAI compatibility.

---

## 2. proxy-switch/tests/test-cloudcode-simulation.py

### Strengths
- **Covers both APIs**: Has `anthropic_stream_request()` AND `openai_stream_request()` — the only code that tests OpenAI through the proxy
- **Realistic scenarios**: `test_conversation_chain` builds 10-round context, `test_stream_with_keepalive` tests 8192 tokens
- **Idle period detection**: Tracks >5s idle gaps in streaming — useful for detecting silent truncation
- **Tool use in both APIs**: Tests Anthropic tool_use AND OpenAI tool_calls

### Weaknesses
- **urllib**: Uses `urllib.request` instead of httpx — no async support, verbose error handling, no connection pooling
- **No TestResult symmetry**: `StreamResult` is different from `e2e-streaming.py`'s `TestResult` — different fields, different semantics
- **SSE parsing duplicated**: Both `anthropic_stream_request` and `openai_stream_request` have their own SSE line-by-line parsing
- **Hardcoded constants**: `PROXY_URL`, `API_KEY`, `MODEL` at module level
- **No JSON report**: Summary is print-only
- **OpenAI tool_calls handling is shallow**: Only sets `has_tool_use = True` without extracting tool details
- **No timeout per test**: 600s global timeout on urlopen, but no per-test timeout enforcement

### Verdict
**Do NOT migrate urllib code.** The OpenAI test cases and scenario designs (conversation chain, keepalive) are valuable and should be ported to the new httpx-based framework. The actual urllib implementation should be left in place (per constraints).

---

## 3. proxy-switch/core/sub_agent_test.py

### Strengths
- **Real Agent testing**: Actually invokes `claude --print` as a subprocess — the gold standard for end-to-end validation
- **Proper env setup**: Sets `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`
- **Timeout handling**: `subprocess.TimeoutExpired` caught properly
- **File-based verification**: Checks that generated file exists, not just stdout

### Weaknesses
- **Claude Code only**: No OMP, Grok, or Codex
- **Single prompt**: Only tests "write hello world C++"
- **No JSON report**: Print-only output

### Verdict
**Pattern to extend, not replace.** The subprocess invocation pattern with env vars is exactly what `test_multi_agent.py` needs. Extend to 4 agents with multiple prompt types.

---

## 4. model-deploy/e2e-test.py

### Scope
This is a **deployment lifecycle** framework, not a chain-link test framework. It:
1. Checks hardware (GPU memory, ports, dependencies)
2. Starts/stops model processes
3. Runs API tests against the just-deployed model
4. Offloads (stops) the model

### Boundary with e2e-streaming
| Aspect | model-deploy/e2e-test.py | e2e-streaming/ |
|--------|--------------------------|----------------|
| Scope | Deploy → Test → Offload | Assume running → Test chain |
| Service mgmt | Starts/stops vLLM, proxy | No service management |
| Hardware checks | GPU, ports, deps | None |
| API coverage | OpenAI + Anthropic (via proxy) | Anthropic only (→ expanding) |
| Agent testing | None | Claude Code (→ expanding) |
| Config format | YAML profiles | → config.py |
| CI role | Deployment validation | Chain integrity verification |

### Verdict
**Do not modify.** Clear separation of concerns: `e2e-test.py` validates deployments, `e2e-streaming/` validates chain integrity. They may share the same running services but have different responsibilities.

---

## 5. Overlap Analysis

### SSE Parsing
- `e2e-streaming.py`: `parse_anthropic_sse_events()` — event/data format, Anthropic types
- `test-cloudcode-simulation.py`: inline parsing in both `anthropic_stream_request` and `openai_stream_request`
- **Resolution**: Create shared `sse.py` with:
  - `parse_anthropic_sse(raw_bytes)` — from e2e-streaming.py, improved
  - `parse_openai_sse(raw_bytes)` — new, for OpenAI format
  - Common `concatenate_text()` utility

### Stream Validation
- `e2e-streaming.py`: `StreamAnalysis` + `analyze_stream()` — event-level analysis
- `test-cloudcode-simulation.py`: `StreamResult` — token/char counting, idle detection
- **Resolution**: Merge into a unified analysis layer. `StreamAnalysis` captures structural properties (message boundaries, tool_use), `StreamResult` captures metrics (tokens, duration, idle). Both needed.

### Test Result
- `e2e-streaming.py`: `TestResult(name, passed, duration, error, details)`
- `test-cloudcode-simulation.py`: `StreamResult(name, tokens, chars, duration, ttft, error, finished, stop_reason, ...)`
- **Resolution**: Use `TestResult` as the top-level return type (matches CI expectations). Stream-specific metrics go in `details`.

---

## 6. Architecture Decision

```
e2e-streaming/
├── config.py          # Centralized config (ports, keys, models, timeouts)
├── sse.py             # Shared SSE parsing (Anthropic + OpenAI)
├── tests/
│   ├── test_anthropic.py    # Migrated from e2e-streaming.py + enhanced
│   ├── test_openai.py       # New (scenarios from test-cloudcode-simulation.py)
│   ├── test_multi_agent.py  # Extended from sub_agent_test.py pattern
│   └── test_scenarios.py    # Multi-turn, long-task, tool loops
├── __main__.py        # Unified entry point
├── __init__.py        # Package init
└── e2e-streaming.py   # Compat shim → __main__
```

Key principles:
- httpx only (no urllib)
- Config externalized
- Symmetric Anthropic/OpenAI test structure
- Each test returns `TestResult`
- `--json` report support
- 120s per-test timeout
- No service management (assume running)
