# Deploy — Unified Local LLM Inference Infrastructure

> **Machine**: Ubuntu 24.04 | Arrow Lake Ultra 9 285K | NVIDIA Blackwell RTX PRO 6000 (sm_120, CUDA 13.2)
>
> **Local LLM**: Qwen3.6-27B-FP8 (vLLM) + Qwopus3.6-27B-v2-FP8 (vLLM) + Qwen3.6-35B-A3B-GGUF (llama.cpp)
>
> **Claude Code → Model path**: `Claude Code` → `cc-switch-proxy (15721)` → `vLLM (9070)` → `GPU`
>
> **All traffic on 127.0.0.1 loopback — zero external network.**

## Architecture

```
┌──────────────┐   HTTP/JSON    ┌──────────────────────┐   HTTP/JSON    ┌────────────┐
│  Claude Code  │───────────────▶│  cc-switch-proxy      │──────────────▶│  vLLM       │
│  v2.1.159     │  Anthropic API │  Port 15721 (aiohttp) │  Anthropic API │  Port 9070  │
│  model:       │  /v1/messages  │  Python 3 + aiohttp   │  /v1/messages  │  Qwen3.6-27B│
│  Qwen3.6-27B  │              │  MODEL_MAP: claude-*  │               │              │
└──────────────┘              └──────────────────────┘               └────────────┘
                                    │  watchdog.sh (15s keepalive)
                                    │
                              ┌─────▼──────┐
                              │ systemd user│
                              │ services    │
                              └────────────┘

llama.cpp path:
┌──────────────┐              ┌──────────────────┐
│ Claude Code   │  OpenAI API │  llama-server     │
│ → 9070 (or    │─────────────▶  Port 9070       │
│    other port) │  /v1/*     │  Qwen3.6-35B-GGUF │
└──────────────┘              └──────────────────┘
```

## Directory Structure

```
deploy/
├── model-deploy/            ← Unified deployment CLI wrapper (start/stop/status/switch)
├── proxy-switch/            ← Deploy verification & health check framework
├── vllm-prod/               ← vLLM + Qwen3.6-27B-FP8 (Claude Code primary model)
├── qwopus-prod/             ← vLLM + Qwopus3.6-27B-v2-FP8 (Opus-clone variant)
├── qwen35b-prod/            ← llama.cpp + Qwen3.6-35B-A3B-GGUF (no venv, no proxy)
└── vllm-grafana/            ← Prometheus + Grafana monitoring stack
```

## Quick Reference — CLI Commands

Each deployed model has a **symlinked CLI command** in `~/.local/bin/` (on `$PATH`):

| Command | Model | Engine | Port | Proxy | Memory |
|---------|-------|--------|------|-------|--------|
| `vllm_fp8` | Qwen3.6-27B-FP8 | vLLM 0.21.0 | 9070 | cc-switch (15721) | ~29 GB |
| `qwopus` | Qwopus3.6-27B-v2-FP8 | vLLM 0.21.0 | 9070 | cc-switch (15721) | ~29 GB |
| `qwen35b` | Qwen3.6-35B-A3B-GGUF | llama.cpp | 9070 | none | ~9 GB (Q4_K_XL) |

### vllm_fp8 (Qwen3.6-27B-FP8)

```bash
vllm_fp8 start           # Start vLLM + cc-switch proxy + crash watcher + metrics scraper
vllm_fp8 stop            # Stop all components (vLLM, proxy, watcher, scraper)
vllm_fp8 status          # Show vLLM process, GPU stats, live KV cache metrics, proxy status
vllm_fp8 report          # Today's token/cost/throughput summary from metrics logs
vllm_fp8 trace today     # Show today's lifecycle trace log
vllm_fp8 trace crash     # Search for crashes in last 7 days
vllm_fp8 trace summary   # Aggregated session stats (starts/stops/crashes)
vllm_fp8 full-report     # Generate 7-day HTML report
vllm_fp8 cleanup         # Delete old logs (>30d) and traces (>90d)
```

### qwopus (Qwopus3.6-27B-v2-FP8)

```bash
qwopus start             # Start Qwopus vLLM (auto-checks port 9070 conflict)
qwopus stop              # Stop Qwopus vLLM
qwopus status            # Show vLLM process, GPU stats, KV cache metrics, proxy status
qwopus restart           # Stop + start
```

**Switching between vllm_fp8 and qwopus** (same port 9070, exclusive):

```bash
vllm_fp8 stop && qwopus start   # Switch to Qwopus
qwopus stop && vllm_fp8 start   # Switch back to Qwen3.6
```

### qwen35b (Qwen3.6-35B-A3B-GGUF)

```bash
qwen35b start                # Start llama-server via systemd (qwen35b.service)
qwen35b stop                 # Stop llama-server
qwen35b status               # Show llama-server process, GPU stats, models endpoint
```

No proxy layer, no venv — pure llama.cpp.

### Unified CLI (model-deploy)

```bash
deploy list                  # List all profiles from config.yaml
deploy start --profile qwen35b    # Start by profile name
deploy start --profile qwen35b --yarn  # With YaRN 1M context extension
deploy start --profile vllm-prod
deploy start --profile qwopus
deploy start --engine llama-server --model /path/to/model.gguf --port 9070  # One-off
deploy stop [--profile <name>]     # Stop by profile or all services
deploy status [--profile <name>]   # Check health of a profile
deploy init                    # Generate config.yaml from defaults
```

Profile definitions: `model-deploy/config.yaml`

### Health Check Framework (proxy-switch)

```bash
cd proxy-switch && ./deploy.sh              # Verify default profile (vllm-prod)
./deploy.sh --profile qwopus-prod           # Verify a specific profile
./deploy.sh --sub-agent                     # Include end-to-end Claude Code sub-agent test
./deploy.sh --json                          # JSON output format
./deploy.sh --help                          # Full usage

python3 -m profiles.loader                  # List available profiles
python3 -m profiles.loader qwopus-prod      # Show a profile summary
```

Each profile checks: engine health → proxy health → model file existence → (optional) sub-agent end-to-end.

### Monitoring (vllm-grafana)

```bash
cd vllm-grafana && docker compose up -d      # Start Prometheus + Grafana
cd vllm-grafana && docker compose down       # Stop monitoring stack
```

- **Prometheus**: `http://localhost:9091` (scrapes vLLM metrics from port 9070)
- **Grafana**: `http://localhost:3000` / `admin:admin`
  - Dashboards: Performance Statistics, Query Statistics

## Architecture Deep Dive

### vllm-prod: Claude Code → Local LLM Pipeline

**1. Claude Code configuration** (`~/.claude/settings.json`):
```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:15721",
    "ANTHROPIC_API_KEY": "PROXY_MANAGED",
    "ANTHROPIC_AUTH_TOKEN": "sk-vllm-local",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"
  },
  "model": "Qwen3.6-27B-FP8"
}
```

**2. cc-switch-proxy.py** (`proxy-switch/cc-switch-proxy.py`):
- Python aiohttp server on port 15721
- Maps any `claude-*` model request → `Qwen3.6-27B-FP8`
- Splits `system` messages for vLLM's Anthropic API
- SSE streaming passthrough (no parsing/reassembly)
- 600s total timeout, 30s connect timeout
- systemd service with `Restart=always`

**3. Watchdog** (`proxy-switch/watchdog.sh`):
- Runs every 15 seconds
- Checks proxy process + vLLM `/v1/models` health
- Auto-restarts proxy if vLLM is alive

**4. vLLM serve** (`vllm-prod/start.sh`):
```
Qwen3.6-27B-FP8 on port 9070
├── attention-backend: TRITON_ATTN (not FLASHINFER — avoids FP8 scaling factor crash)
├── max-model-len: 200,000 (200K context)
├── gpu-memory-utilization: 0.85 (2026-06-26 tuning)
├── kv-cache-dtype: fp8
├── max-num-seqs: 8 (was 4, tuned 2026-06-26)
├── max-num-batched-tokens: 16384 (was 8392, tuned 2026-06-26)
├── enable-auto-tool-choice + tool-call-parser: qwen3_coder
├── reasoning-parser: qwen3
├── enable-prefix-caching + enable-chunked-prefill
└── async-scheduling + disable-custom-all-reduce
```

**5. Chat Template**: Custom Jinja2 at `~/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja`
- Multi-modal support (images, video tokens)
- XML-style tool calls (`function=...` + `parameter=...`)
- Interleaved `think` tag handling (hidden reasoning before final answer)
- Auto-closing unclosed think tags

**6. Supporting daemons**:
- `vllm-metrics-scraper`: Polls `/metrics` every 15s → `~/vllm-logs/metrics-YYYY-MM-DD.log`
- `vllm-crash-watcher`: Detects vLLM process crashes
- `vllm-trace-helper`: Logs session start/stop/crash events → `~/vllm-logs/traces/` (weekly dirs)

### qwopus-prod: Qwopus3.6-27B-v2-FP8

Same infrastructure as vllm-prod (shares venv, proxy, watchdog), but:
- Different model: `~/models/Qwopus3.6-27B-v2-FP8/` (Jackrong's Opus-4.6/4.7 trace inversion fine-tune)
- `--gpu-memory-utilization: 0.85` (higher than vllm-prod)
- `--max-num-seqs: 4` (lower than vllm-prod, matches 4 concurrent agent connections)
- `--max-num-batched-tokens: 8392` (lower than vllm-prod)

### qwen35b-prod: llama.cpp GGUF

Minimal deployment — no venv, no proxy, no systemd orchestration beyond a single service:
- Model: `Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf` (~9 GB, 4-bit quantized MoE)
- llama.cpp built from `~/3rd/llm_inference/llama.cpp/build_release/`
- YaRN context scaling: 256K → 1M (ext-factor 4.0)
- KV cache: q4_0 quantization
- 24 threads, cont-batching, parallel=4

## Port Summary

| Service | Port | Notes |
|---------|------|-------|
| vLLM (Qwen3.6-27B) | 9070 | Exclusive — only one model at a time |
| vLLM (Qwopus3.6) | 9070 | Same port, stop vllm-fp8 first |
| llama-server | 9070 | Same port, stop vLLM first |
| cc-switch proxy | 15721 | Routes to whichever vLLM is running on 9070 |
| Prometheus | 9091 | vllm-grafana |
| Grafana | 3000 | vllm-grafana |

## Shared Infrastructure

| Resource | Value |
|----------|-------|
| Python venv | `~/deploy/vllm-prod/.venv/` (shared by vllm-prod + qwopus-prod) |
| vLLM version | 0.21.0 (Zero-Compile Mode) |
| PyTorch | cu130 (CUDA 13.2) |
| Proxy venv | Reuses vllm-prod venv |
| Model storage | `~/models/` |
| Metrics/logs | `~/vllm-logs/` |
| systemd user services | `~/.config/systemd/user/` |
| CLI commands | `~/.local/bin/` (symlinked) |

### systemd Services

| Service | Path | Description |
|---------|------|-------------|
| `vllm-fp8.service` | `vllm-prod/services/vllm-fp8.service` | vLLM Qwen3.6-27B-FP8 |
| `qwopus.service` | `qwopus-prod/services/qwopus.service` | vLLM Qwopus3.6 |
| `qwen35b.service` | `qwen35b-prod/services/qwen35b.service` | llama-server |
| `cc-switch-proxy.service` | `vllm-prod/services/cc-switch-proxy.service` | Proxy layer |
| `gpu-watchdog.service` | `vllm-prod/services/gpu-watchdog.service` | GPU monitoring |
| `guardian.service` | `vllm-prod/services/guardian.service` | System health daemon |

## Known Constraints

1. **Single model at port 9070**: vllm-prod, qwopus-prod, and qwen35b all use port 9070. Only one can run at a time.
2. **~27B vLLM models need ~29 GB GPU memory**: Cannot run vllm-prod and qwopus simultaneously.
3. **flash-attn must NOT be installed**: Compilation fails on Blackwell (sm_120). Lock file `.nocompile` in each vLLM project prevents accidental installation.
4. **TRITON_ATTN backend**: Required for both Qwen3.6-27B-FP8 and Qwopus3.6-27B-v2-FP8 because they lack FP8 q/k/v scaling factors. FLASHINFER would crash.
5. **No external network**: All model traffic is 127.0.0.1. Tailscale/remote access is not supported (SSE stream instability).

## Git Management

This is a single mono-repo with all deployment directories under one git history:

```bash
# Commit all changes
cd ~/deploy && git add -A && git commit -m "description"

# Push to remote
git push origin main

# Check status
git status
```

Previous per-directory git history is backed up in `.git-backup/` directories (ignored by git).

## Adding a New Profile

1. Create a new directory under `deploy/` (e.g., `new-model/`)
2. Write a CLI command (e.g., `new-model` symlinked to `~/.local/bin/`)
3. Add a systemd service if needed
4. Add a profile to `model-deploy/config.yaml`
5. Add a profile JSON to `proxy-switch/profiles/` for health checking
6. Commit and push

## Key File Index

| File | Purpose |
|------|---------|
| `model-deploy/deploy` | Unified deploy CLI (start/stop/status/list/init) |
| `model-deploy/config.yaml` | Profile definitions (engines, models, args) |
| `model-deploy/README.md` | model-deploy usage guide |
| `proxy-switch/deploy.sh` | Health check framework entry point |
| `proxy-switch/profiles/*.json` | Engine/proxy/model config per deployment |
| `proxy-switch/core/health_check.py` | vLLM metrics + llama-server + proxy checkers |
| `proxy-switch/core/sub_agent_test.py` | End-to-end Claude Code test |
| `vllm-prod/vllm_fp8` | Main CLI: start/stop/status/report/trace |
| `proxy-switch/cc-switch-proxy.py` | Claude Code ↔ vLLM proxy (port 15721) |
| `vllm-prod/start.sh` | vLLM serve entry point with all args |
| `proxy-switch/watchdog.sh` | 15s health check + auto-restart loop |
| `vllm-prod/CLAUDE-CODE-LOCAL-SETUP.md` | Full Claude Code configuration reference |
| `qwopus-prod/qwopus` | Qwopus CLI: start/stop/status/restart |
| `qwopus-prod/start.sh` | Qwopus vLLM entry point |
| `qwen35b-prod/qwen35b` | llama.cpp CLI: start/stop/status |
| `qwen35b-prod/start.sh` | llama-server entry point with YaRN config |
| `vllm-grafana/docker-compose.yaml` | Prometheus + Grafana monitoring |

## Troubleshooting

```bash
# Check what's using port 9070
ss -tlnp | grep 9070

# Check vLLM metrics directly
curl http://localhost:9070/metrics

# Check proxy
curl http://localhost:15721/v1/models

# Check proxy health
curl http://localhost:15721/health

# View systemd logs
journalctl --user -u vllm-fp8 -n 50 --no-pager
journalctl --user -u cc-switch-proxy -n 50 --no-pager
journalctl --user -u qwopus -n 50 --no-pager
journalctl --user -u qwen35b -n 50 --no-pager

# Check GPU
nvidia-smi

# Clean old logs
vllm_fp8 cleanup
```
