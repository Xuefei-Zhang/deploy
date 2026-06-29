# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**proxy-switch** — A deploy verification framework for LLM inference engines (vLLM, llama-server) and proxy layers (cc-switch/LiteLLM). Validates health of local inference deployments via JSON-configured profiles.

## Architecture

```
deploy/
├── deploy.sh              # Main entry point (bash wrapper → inline Python)
├── profiles/              # Deployment configs + loader
│   ├── loader.py          # JSON profile parser, list/print utilities
│   ├── __init__.py
│   ├── vllm-prod.json     # vLLM + Qwopus3.6-27B-v2-FP8, direct (no proxy)
│   ├── qwopus-prod.json   # vLLM + Qwen3.6-27B-FP8, via cc-switch proxy (port 15721)
│   └── qwen35b-prod.json  # llama.cpp + Qwen3.6-35B-A3B-GGUF, direct
├── core/
│   ├── health_check.py    # Engine health checkers (vLLM metrics, llama-server /v1/models, proxy)
│   └── sub_agent_test.py  # End-to-end Claude Code sub-agent test (write→compile→run C++ hello world)
└── tests/                 # Currently empty
```

**Entry point**: `deploy.sh` — parses CLI args, delegates to inline Python.

**Flow**: `deploy.sh` → Python heredoc → `load_profile()` → health checks per engine/proxy/model → summary report.

## Key Commands

```bash
# Deploy verification (default profile: vllm-prod)
./deploy.sh

# Verify a specific profile
./deploy.sh --profile qwopus-prod
./deploy.sh --profile qwen35b-prod

# Include end-to-end Claude Code sub-agent test
./deploy.sh --sub-agent

# JSON output
./deploy.sh --json

# List available profiles
python3 -m profiles.loader

# Show a profile summary
python3 -m profiles.loader qwopus-prod

# Run health checks directly (bypass deploy.sh)
python3 -m core.health_check vllm-prod
```

## Profile Config Format

JSON keys in `profiles/<name>.json`:

| Key | Type | Description |
|-----|------|-------------|
| `name` | string | Human-readable display name |
| `engine` | "vllm" \| "llama-server" | Inference backend |
| `port` | int | Engine HTTP port |
| `model` | string | Model name |
| `model_path` | string | Path to model (file or directory) |
| `model_type` | "file" \| "directory" | How to interpret model_path |
| `proxy_port` | int or null | Optional proxy layer port |
| `proxy_type` | string or null | "cc-switch/litellm" or null |
| `proxy_tool`, `proxy_tool_path` | string or null | Optional proxy binary |
| `litellm_config` | string or null | LiteLLM config YAML path |
| `cc_switch_script` | string or null | cc-switch Python script path |
| `health_endpoint` | string | Metrics endpoint path |
| `metrics_prefix` | string | Prometheus metric prefix |

## Core Module Reference

**`core.health_check`**:
- `check_vllm_metrics(port)` → queries `GET /metrics`, parses Prometheus text for KV cache, request counts, TTF
- `check_llama_server(port)` → queries `GET /v1/models`, checks model count
- `check_proxy_health(port)` → queries `GET /v1/models` via proxy, returns health status
- `run_all_checks(profile)` → orchestrates full check suite for a profile

**`core.sub_agent_test`**:
- `run_sub_agent_test(base_url, model_name, api_key)` → spawns `claude --print` to write/compile/run a C++ file end-to-end. Validates the full proxy→LLM→Claude Code pipeline.

## Adding a New Profile

1. Copy an existing `profiles/*.json` and adjust fields.
2. Name it `<environment>-prod.json` or similar.
3. No code changes needed in `deploy.sh` — it auto-discovers `profiles/*.json` files.

## Testing

The `tests/` directory is currently empty. Add tests alongside code modules as needed. Python modules use `if __name__ == "__main__"` for standalone invocation.
