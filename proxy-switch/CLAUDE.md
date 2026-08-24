# CLAUDE.md

This file provides guidance for agents working with code in `proxy-switch/`.

## Project Overview

**proxy-switch** — Health-check framework for local LLM inference engines (vLLM, SGLang, llama-server) plus the LiteLLM proxy layer (port 15721). Validates deployment health via JSON profiles and owns the LiteLLM config template + generation.

**Source of truth**: profiles in `profiles/*.json` are *generated* by `model-deploy/generate-artifacts.py` from `model-deploy/models/*.yaml`. To add or change a profile, edit the YAML and run the generator — do not hand-edit the JSON.

## Architecture

```
proxy-switch/
├── deploy.sh              # Main entry (bash → inline Python): run_all_checks
├── start-litellm.sh       # Start/restart LiteLLM via systemd
├── litellm-rollback.sh    # LiteLLM config rollback monitor
├── litellm-proxy-config.template.yaml   # Template with __CURRENT_MODEL__ placeholder
├── litellm-proxy-config.yaml            # Generated (DO NOT edit manually)
├── profiles/
│   ├── loader.py          # JSON profile parser, list/print utilities
│   ├── vllm-prod.json     # vLLM + Qwen3.6-27B-FP8, via LiteLLM (15721)
│   ├── qwopus-prod.json   # vLLM + Qwopus3.6-27B-v2-FP8, via LiteLLM
│   ├── qwen38-prod.json   # vLLM + Qwen3.8-27B (BF16), via LiteLLM
│   ├── qwen38-fp8-prod.json # vLLM + Qwen3.8-27B-FP8, via LiteLLM
│   ├── sglang-qwen38-prod.json # SGLang + Qwen3.8-27B, via LiteLLM
│   ├── sglang-qwen38-fp8-prod.json # SGLang + Qwen3.8-27B-FP8, via LiteLLM
│   ├── qwen35b-prod.json  # llama.cpp + Qwen3.6-35B-A3B-GGUF, direct
│   └── nvfp4-prod.json    # (frozen profile)
├── core/
│   ├── health_check.py    # vLLM metrics / llama-server / SGLang / proxy checkers
│   ├── backend_detect.py  # Engine auto-detection on a port (cmdline + endpoints)
│   ├── generate-litellm-config.py # Backend /v1/models → template → config
│   ├── extract_system.py  # LiteLLM hook: system role → system parameter
│   ├── model_mapping.py   # Model alias mapping helpers
│   ├── tool_callback.py / tool_passthrough_middleware.py  # Tool-call middleware
│   └── sub_agent_test.py  # E2E Claude Code test (write→compile→run C++)
└── tests/                 # pytest + shell tests (see below)
```

**Flow**: `deploy.sh` → Python heredoc → `load_profile()` → health checks per engine/proxy/model → summary report.

## Key Commands

```bash
./deploy.sh                              # Default profile: vllm-prod
./deploy.sh --profile qwopus-prod        # Specific profile
./deploy.sh --sub-agent                  # Include e2e Claude Code sub-agent test
./deploy.sh --json                       # JSON output
python3 -m profiles.loader               # List profiles
python3 -m core.health_check vllm-prod   # Health checks directly
python3 -m pytest tests/ -x -q           # Unit tests (no GPU needed for most)
python3 -m e2e_streaming                 # SSE streaming tests (proxy must be up)
```

## Critical Contracts (see root AGENTS.md for full history)

- **NEVER trust the PID file** for the proxy — use `fuser 15721/tcp` (`deploy-lib/litellm-register.sh`).
- **Always verify routing end-to-end** — a 200 on `/health` or `/v1/models` does NOT prove routing works; send a real `chat/completions` through the proxy.
- **Never revert to the `openai/` prefix** in the LiteLLM template — it emits duplicate `message_start` SSE events that break the Anthropic SDK.
- **`anthropic/` prefix and `api_base` change together** (api_base has NO trailing `/v1`).
- **`test_streaming_sse.py` is CI-required** for any proxy config change.

## Testing

`tests/` contains: backend-detect, config-generation (incl. regression tests for past
404/streaming bugs), health-check, litellm lifecycle, profile loading, model mapping,
SSE streaming, sub-agent, and cc-switch proxy tests. Pure-CPU unit tests run on the
cloud runner; `e2e-litellm-comprehensive.sh` and smoke tests need the self-hosted GPU runner.
