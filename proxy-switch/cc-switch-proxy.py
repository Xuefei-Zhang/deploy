#!/usr/bin/env python3
"""cc-switch proxy: Claude Code (15721) -> vLLM (9070)"""
import argparse
import asyncio
import json
import logging
import time
from aiohttp import web, ClientSession, ClientTimeout

UPSTREAM = "http://localhost:9070"
API_KEY = "sk-vllm-local"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("cc-switch-proxy")

MODEL_MAP = {
    "claude-opus-4-8": "Qwen3.6-27B-FP8",
    "claude-opus-4-8[1m]": "Qwen3.6-27B-FP8",
    "claude-opus-4-7": "Qwen3.6-27B-FP8",
    "claude-opus-4-7[1m]": "Qwen3.6-27B-FP8",
    "claude-sonnet-4-6": "Qwen3.6-27B-FP8",
    "claude-sonnet-4-5": "Qwen3.6-27B-FP8",
    "claude-haiku-4-5": "Qwen3.6-27B-FP8",
}

DEFAULT_MODEL = "Qwen3.6-27B-FP8"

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

async def proxy_post(path, request, is_anthropic=True):
    try:
        data = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "Invalid JSON"}, status=400)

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
    log.info(f">>> {path} model={resolved_model} stream={is_stream} body_chars={len(json.dumps(data))}")

    async with session.post(upstream_url, json=data, headers=headers) as resp:
        if resp.status != 200:
            err_body = await resp.text()
            log.error(f"Upstream {resp.status}: {err_body[:200]}")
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
                    await resp_obj.write(chunk)
            except (ConnectionError, asyncio.CancelledError, Exception) as e:
                log.warning(f"Stream broken for {path}: {type(e).__name__}: {e}")
            return resp_obj
        else:
            body = await resp.text()
            return web.Response(status=200, text=body, content_type="application/json")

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
    log.info(f">>> {path} model={resolved_model} stream={is_stream} body_chars={len(json.dumps(data))}")

    async with session.post(upstream_url, json=data, headers=headers) as resp:
        if resp.status != 200:
            err_body = await resp.text()
            log.error(f"Upstream {resp.status}: {err_body[:200]}")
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
                    await resp_obj.write(chunk)
            except (ConnectionError, asyncio.CancelledError, Exception) as e:
                log.warning(f"Stream broken for {path}: {type(e).__name__}: {e}")
            return resp_obj
        else:
            body = await resp.text()
            return web.Response(status=200, text=body, content_type="application/json")


async def handle_chat_completions(request):
    return await proxy_post("/v1/chat/completions", request, is_anthropic=False)

async def handle_models(request):
    models = [{"id": "Qwen3.6-27B-FP8", "object": "model", "created": int(time.time()), "owned_by": "vllm"}]
    for alias in MODEL_MAP:
        models.append({"id": alias, "object": "model", "created": int(time.time()), "owned_by": "vllm"})
    return web.json_response({"data": models, "object": "list"})

async def handle_health(request):
    return web.json_response({"status": "ok", "upstream": UPSTREAM})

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
    args = parser.parse_args()
    UPSTREAM = args.upstream
    API_KEY = args.api_key

    app = web.Application()
    app.router.add_post("/v1/messages", handle_messages)
    app.router.add_post("/v1/chat/completions", handle_chat_completions)
    app.router.add_get("/v1/models", handle_models)
    app.router.add_get("/health", handle_health)
    app.router.add_route("*", "/{path:.*}", catch_all)
    app.on_shutdown.append(lambda a: client.close())
    log.info(f"cc-switch proxy starting on port {args.port} -> {args.upstream}")
    web.run_app(app, host="0.0.0.0", port=args.port, print=None)
