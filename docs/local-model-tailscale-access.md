# Local model via Tailscale (access from the 004 machine)

This box (`xuefeiz2-server`, Tailscale IP **100.64.62.82**) runs the local
inference stack. A second machine (your new company "004" computer) on the
same tailnet points its agents at `100.64.62.82` instead of `localhost`.

## Endpoints (on this box)

| Service | Host:port | Key | Notes |
|---|---|---|---|
| sglang (raw backend) | `100.64.62.82:9070` | `sk-vllm-local` | OpenAI/Anthropic native, `/v1/chat`, `/v1/messages` |
| litellm proxy | `100.64.62.82:15721` | `sk-litellm-proxy` | Routes fixed aliases + `*` fallback to the backend |
| embedding sidecar | `127.0.0.1:9075` (loopback only) | `sk-vllm-local` | `qwen3-embedding-8b`, not exposed on the tailscale IP |

Active served model name (the alias your agents write): **`Qwen3.6-27B-FP8`**.
Weights: `~/models/Qwen3.8-27B-Coder390-...-DFlash2/NVFP4/W4A4-W8A8` (the
"1M shadow" profile, served as `Qwen3.6-27B-FP8`).

## Verify from 004

```bash
curl -s http://100.64.62.82:9070/v1/models
# -> [{"id":"Qwen3.6-27B-FP8", ...}]

curl -s http://100.64.62.82:15721/v1/models \
  -H "Authorization: Bearer sk-litellm-proxy"
```

If `100.64.62.82` is unreachable, check `tailscale status` on this box
(a "no network map / unable to connect coordination server" warning means the
tailnet is degraded; peers may still reach it while it re-syncs).

## Point an agent at the local model (on 004)

Any OpenAI-compatible client:

```bash
export OPENAI_BASE_URL=http://100.64.62.82:15721
export OPENAI_API_KEY=sk-litellm-proxy
# model name in requests: Qwen3.6-27B-FP8 (or claude-* for Anthropic format)
```

For the litellm Anthropic passthrough (Claude-format tools), the config maps
`claude-*` and the `*` wildcard to `anthropic/Qwen3.6-27B-FP8` at `:9070`, so
Anthropic-shaped clients work the same way through `:15721`.

## On this box, how the stack is deployed

- Backend: `~/deploy/sglang-qwen38-fp8-prod/start.sh` (port 9070, `0.0.0.0`).
- Proxy: `~/deploy/proxy-switch/` (litellm, port 15721, `0.0.0.0`).
- Model profiles: `~/deploy/model-deploy/models/*.yaml`.
- This doc is the handoff: clone this repo on 004, then either run its own
  stack locally or route agents at `100.64.62.82:15721` to use the models
  here.
