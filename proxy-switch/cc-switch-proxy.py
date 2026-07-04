#!/usr/bin/env python3
"""cc-switch proxy: Claude Code (15721) -> backend (auto-detected)"""
import argparse
import asyncio
import json
import logging
import os
import sys
import time
from aiohttp import web, ClientSession, ClientTimeout

UPSTREAM = "http://localhost:9070"
API_KEY = "sk-vllm-local"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("cc-switch-proxy")

# ── Auto-detect backend model (single source of truth) ──────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(SCRIPT_DIR, "core"))
from backend_detect import detect as _detect

_backend = _detect(port=9070)
_backend_model = _backend.model or "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"

MODEL_MAP = {
    "claude-opus-4-8": _backend_model,
    "claude-opus-4-8[1m]": _backend_model,
    "claude-opus-4-7": _backend_model,
    "claude-opus-4-7[1m]": _backend_model,
    "claude-sonnet-4-6": _backend_model,
    "claude-sonnet-4-5": _backend_model,
    "claude-haiku-4-5": _backend_model,
}

DEFAULT_MODEL = _backend_model

def resolve_model(requested):
    return MODEL_MAP.get(requested, DEFAULT_MODEL)

class ProxyClient:
    def __init__(self):
        self.timeout = ClientTimeout(total=600, connect=30)
        self._session = None
    async def get_session(self):
        if not self._session or self._session.closed:
            self._session = ClientSession(timeout=self.timeout)
        return self._session
    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

client = ProxyClient()

# ── Metrics: Prometheus-compatible counters ──────────────────────────
# Tracks active requests so ASAS can detect "is the proxy serving?"
# When running behind LiteLLM, LiteLLM provides its own metrics endpoint.
_active_requests = 0
_request_count = 0
_request_bytes_in = 0
_request_bytes_out = 0
_request_errors = 0

async def _metrics_text() -> str:
    """Return Prometheus exposition format text."""
    lines = [
        f"# HELP llm_request_running Number of requests currently being served",
        f"# TYPE llm_request_running gauge",
        f"llm_request_running {_active_requests}",
        f"# HELP llm_requests_total Total requests served",
        f"# TYPE llm_requests_total counter",
        f"llm_requests_total {_request_count}",
        f"# HELP llm_request_bytes_in Total bytes received",
        f"# TYPE llm_request_bytes_in counter",
        f"llm_request_bytes_in {_request_bytes_in}",
        f"# HELP llm_request_bytes_out Total bytes sent",
        f"# TYPE llm_request_bytes_out counter",
        f"llm_request_bytes_out {_request_bytes_out}",
        f"# HELP llm_request_errors_total Total request errors",
        f"# TYPE llm_request_errors_total counter",
        f"llm_request_errors_total {_request_errors}",
    ]
    return "\n".join(lines) + "\n"

async def proxy_post(path, request, is_anthropic=True):
    global _active_requests, _request_count, _request_bytes_in, _request_bytes_out, _request_errors

    try:
        data = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    body_bytes = len(json.dumps(data).encode("utf-8"))
    _request_count += 1
    _request_bytes_in += body_bytes
    _active_requests += 1

    requested_model = data.get("model", "")
    resolved_model = resolve_model(requested_model)
    data["model"] = resolved_model
    is_stream = data.get("stream", False)

    if is_anthropic:
        upstream_url = f"{UPSTREAM}/v1/messages?beta=true"
        headers = {"Content-Type": "application/json", "x-api-key": API_KEY}
        for k, v in request.headers.items():
            if k.lower().startswith("anthropic-"):
                headers[k] = v
    else:
        upstream_url = f"{UPSTREAM}{path}"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {API_KEY}"}

    session = await client.get_session()
    log.info(f">>> {path} model={resolved_model} stream={is_stream} body_chars={body_bytes}")

    try:
        async with session.post(upstream_url, json=data, headers=headers) as resp:
            if resp.status != 200:
                err_body = await resp.text()
                log.error(f"Upstream {resp.status}: {err_body[:200]}")
                _request_errors += 1
                return web.Response(status=resp.status, text=err_body, content_type="application/json")
            if is_stream:
                resp_obj = web.StreamResponse(status=200, headers={
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                })
                await resp_obj.prepare(request)
                try:
                    async for chunk in resp.content.iter_chunked(4096):
                        _request_bytes_out += len(chunk)
                        await resp_obj.write(chunk)
                except (ConnectionError, asyncio.CancelledError, Exception) as e:
                    log.warning(f"Stream broken for {path}: {type(e).__name__}: {e}")
                return resp_obj
            else:
                body = await resp.text()
                _request_bytes_out += len(body.encode("utf-8"))
                return web.Response(status=200, text=body, content_type="application/json")
    finally:
        _active_requests -= 1

async def metrics_handler(request):
    """Prometheus-compatible /metrics endpoint."""
    text = await _metrics_text()
    return web.Response(text=text, content_type="text/plain; version=0.0.4")

async def handle_messages(request):
    raw = await request.text()
    log.info(f"handle_messages request body size: {len(raw)} chars")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    msgs = data.get("messages", [])
    system_parts = []
    remaining = []
    for m in msgs:
        if m.get("role") == "system":
            c = m.get("content", "")
            if isinstance(c, str):
                system_parts.append(c)
            elif isinstance(c, list):
                for b in c:
                    if isinstance(b, str):
                        system_parts.append(b)
                    elif isinstance(b, dict) and b.get("type") == "text":
                        system_parts.append(b.get("text", ""))
        else:
            remaining.append(m)
    if system_parts:
        data["system"] = chr(10).join(system_parts)
    data["messages"] = remaining
    return await proxy_post_with_data("/v1/messages", request, data, is_anthropic=True)

async def proxy_post_with_data(path, request, data, is_anthropic):
    global _active_requests, _request_count, _request_bytes_in, _request_bytes_out, _request_errors

    body_bytes = len(json.dumps(data).encode("utf-8"))
    _request_count += 1
    _request_bytes_in += body_bytes
    _active_requests += 1

    requested_model = data.get("model", "")
    resolved_model = resolve_model(requested_model)
    data["model"] = resolved_model
    is_stream = data.get("stream", False)

    if is_anthropic:
        upstream_url = f"{UPSTREAM}/v1/messages?beta=true"
        headers = {"Content-Type": "application/json", "x-api-key": API_KEY}
        for k, v in request.headers.items():
            if k.lower().startswith("anthropic-"):
                headers[k] = v
    else:
        upstream_url = f"{UPSTREAM}{path}"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {API_KEY}"}

    session = await client.get_session()
    log.info(f">>> {path} model={resolved_model} stream={is_stream} body_chars={body_bytes}")

    try:
        async with session.post(upstream_url, json=data, headers=headers) as resp:
            if resp.status != 200:
                err_body = await resp.text()
                log.error(f"Upstream {resp.status}: {err_body[:200]}")
                _request_errors += 1
                return web.Response(status=resp.status, text=err_body, content_type="application/json")
            if is_stream:
                resp_obj = web.StreamResponse(status=200, headers={
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                })
                await resp_obj.prepare(request)
                try:
                    async for chunk in resp.content.iter_chunked(4096):
                        _request_bytes_out += len(chunk)
                        await resp_obj.write(chunk)
                except (ConnectionError, asyncio.CancelledError, Exception) as e:
                    log.warning(f"Stream broken for {path}: {type(e).__name__}: {e}")
                return resp_obj
            else:
                body = await resp.text()
                _request_bytes_out += len(body.encode("utf-8"))
                return web.Response(status=200, text=body, content_type="application/json")
    finally:
        _active_requests -= 1


async def handle_chat_completions(request):
    return await proxy_post("/v1/chat/completions", request, is_anthropic=False)

async def handle_models(request):
    models = [{"id": _backend_model, "object": "model", "created": int(time.time()), "owned_by": _backend.engine or "vllm"}]
    for alias in MODEL_MAP:
        models.append({"id": alias, "object": "model", "created": int(time.time()), "owned_by": "vllm"})
    return web.json_response({"data": models, "object": "list"})

async def handle_health(request):
    """Health check: probes upstream GET /v1/models."""
    try:
        async with client._session.get(f"{UPSTREAM}/v1/models", timeout=ClientTimeout(total=5)) as resp:
            if resp.status == 200:
                data = await resp.json()
                return web.json_response({"status": "ok", "upstream": UPSTREAM, "models": data.get("data", [])})
            else:
                return web.json_response({"status": "error", "upstream": UPSTREAM, "error": f"upstream returned {resp.status}"}, status=502)
    except Exception as e:
        return web.json_response({"status": "error", "upstream": UPSTREAM, "error": str(e)}, status=502)

async def catch_all(request):
    upstream_url = f"{UPSTREAM}{request.path}"
    if request.query_string:
        upstream_url += f"?{request.query_string}"
    try:
        body = await request.read()
    except Exception:
        body = b""
    headers = {k: v for k, v in request.headers.items() if k.lower() not in ("host", "content-length")}
    session = await client.get_session()
    try:
        async with session.request(method=request.method, url=upstream_url, headers=headers, data=body) as resp:
            return web.Response(status=resp.status, body=await resp.read(), content_type=resp.content_type)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=502)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=15721)
    parser.add_argument("--upstream", type=str, default="http://localhost:9070")
    parser.add_argument("--api-key", type=str, default="sk-vllm-local")
    parser.add_argument("--metrics", action="store_true", help="Enable Prometheus /metrics endpoint on /metrics")
    args = parser.parse_args()
    UPSTREAM = args.upstream
    API_KEY = args.api_key

    app = web.Application()
    app.router.add_post("/v1/messages", handle_messages)
    app.router.add_post("/v1/chat/completions", handle_chat_completions)
    app.router.add_get("/v1/models", handle_models)
    app.router.add_get("/health", handle_health)
    if args.metrics:
        app.router.add_get("/metrics", metrics_handler)
    app.router.add_route("*", "/{path:.*}", catch_all)
    app.on_shutdown.append(lambda a: client.close())
    log.info(f"cc-switch proxy starting on port {args.port} -> {args.upstream}")
    web.run_app(app, host="0.0.0.0", port=args.port, print=None)
