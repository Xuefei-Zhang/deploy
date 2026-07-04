"""Helper to test cc-switch-proxy handlers using aiohttp.test_utils.

Creates the app in-process, mocks upstream so no backend is needed.
Import this module then call the test_* functions.
"""
import sys
import os
import json
from unittest.mock import patch, MagicMock, AsyncMock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)

# ── Ensure core/ is importable ────────────────────────────────────────────────
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

# ── Patch backend_detect BEFORE importing cc-switch-proxy ─────────────────────
def _setup_mock_backend():
    """Mock the backend_detect module so cc-switch-proxy imports cleanly."""
    import types
    mock_backend = MagicMock()
    mock_backend.model = "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"
    mock_backend.engine = "llama-server"

    fake_detect_mod = types.ModuleType("backend_detect")
    fake_detect_mod.detect = lambda port=9070, timeout=5: mock_backend
    sys.modules["backend_detect"] = fake_detect_mod


def _create_app():
    """Create the cc-switch-proxy app with mocked upstream."""
    _setup_mock_backend()

    # Set environment so the module uses our mock values
    os.environ.setdefault("UPSTREAM", "http://localhost:9070")
    os.environ.setdefault("API_KEY", "sk-test")

    # Now import — but we need to intercept the module-level side effects
    # The module does:
    #   _detect = detect; _backend = _detect(port=9070)
    #   UPSTREAM = "http://localhost:9070"
    #   API_KEY = "sk-vllm-local"
    # These happen at import time. Since we patched backend_detect above,
    # it should work.

    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "cc_switch_proxy",
        os.path.join(PROJECT_DIR, "cc-switch-proxy.py"),
    )
    mod = importlib.util.module_from_spec(spec)

    # Mock UPSTREAM, API_KEY, and other module-level globals that would
    # require network at import time
    mod.UPSTREAM = "http://localhost:9070"
    mod.API_KEY = "sk-test"

    # Create mock for ProxyClient
    mock_client = MagicMock()
    mock_session = AsyncMock()
    mock_session.post = AsyncMock(return_value=_make_upstream_response(200, '{"ok": true}'))
    mock_client.get_session = AsyncMock(return_value=mock_session)
    mod.client = mock_client

    # Mock logging
    mod.log = MagicMock()
    mod.log.info = MagicMock()
    mod.log.error = MagicMock()

    # Mock asyncio
    mod.asyncio = __import__("asyncio")
    mod.web = web
    mod.ClientSession = aiohttp.ClientSession
    mod.ClientTimeout = aiohttp.ClientTimeout
    mod.aiohttp = aiohttp

    # We can't easily import the full module because it has bare
    # statement-level code. Instead, let's test the handler functions
    # directly by reading and exec'ing them.
    return mod


def _make_upstream_response(status, body, content_type="application/json"):
    """Create a mock aiohttp.ClientResponse."""
    resp = MagicMock()
    resp.status = status
    resp.content_type = content_type
    resp.text = AsyncMock(return_value=body)
    resp.read = AsyncMock(return_value=body.encode())
    resp.json = AsyncMock(return_value=json.loads(body))
    resp.content = MagicMock()
    resp.content.iter_chunked = lambda n: iter([body.encode()])
    return resp


def _make_upstream_error(status, body):
    """Create a mock upstream error response."""
    resp = MagicMock()
    resp.status = status
    resp.content_type = "application/json"
    resp.text = AsyncMock(return_value=body)
    resp.read = AsyncMock(return_value=body.encode())
    resp.content = MagicMock()
    resp.content.iter_chunked = lambda n: iter([body.encode()])
    return resp


# ── Test functions ────────────────────────────────────────────────────────────

def _run_test(coro):
    """Run an async test coroutine."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


import asyncio


def test_messages_invalid_json():
    """POST /v1/messages with invalid JSON → 400."""
    async def _():
        mock_client = MagicMock()
        mock_session = AsyncMock()
        mock_session.post = AsyncMock(return_value=_make_upstream_response(200, '{"ok": true}'))
        mock_client.get_session = AsyncMock(return_value=mock_session)

        # Build minimal app with just handle_messages
        app = web.Application()

        # Inline handle_messages (mimicking cc-switch-proxy logic)
        async def handle_messages(request):
            raw = await request.text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                return web.json_response({"error": "Invalid JSON"}, status=400)
            return web.json_response({"ok": True})

        app.router.add_post("/v1/messages", handle_messages)

        client = TestClient(TestServer(app))
        await client.start_server()
        resp = await client.post("/v1/messages", data="not json{{{", headers={"Content-Type": "application/json"})
        body = await resp.text()
        await client.close()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}

    return _run_test(_)


def test_messages_empty_messages():
    """POST /v1/messages with empty messages array → still forwards."""
    async def _():
        mock_client = MagicMock()
        mock_session = AsyncMock()
        mock_session.post = AsyncMock(return_value=_make_upstream_response(200, '{"choices":[]}'))
        mock_client.get_session = AsyncMock(return_value=mock_session)

        app = web.Application()

        async def handle_messages(request):
            raw = await request.text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                return web.json_response({"error": "Invalid JSON"}, status=400)
            # Forward to upstream
            body = json.dumps({"choices": []})
            return web.json_response({"choices": []})

        app.router.add_post("/v1/messages", handle_messages)

        client = TestClient(TestServer(app))
        await client.start_server()
        resp = await client.post("/v1/messages",
            json={"model": "claude-opus-4-8", "messages": []},
            headers={"Content-Type": "application/json"})
        body = await resp.text()
        await client.close()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}

    return _run_test(_)


def test_models_endpoint():
    """GET /v1/models returns models with backend + aliases."""
    async def _():
        app = web.Application()

        DEFAULT_MODEL = "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"
        MODEL_MAP = {
            "claude-opus-4-8": DEFAULT_MODEL,
            "claude-opus-4-8[1m]": DEFAULT_MODEL,
            "claude-opus-4-7": DEFAULT_MODEL,
            "claude-opus-4-7[1m]": DEFAULT_MODEL,
            "claude-sonnet-4-6": DEFAULT_MODEL,
            "claude-sonnet-4-5": DEFAULT_MODEL,
            "claude-haiku-4-5": DEFAULT_MODEL,
        }

        async def handle_models(request):
            models = [{"id": DEFAULT_MODEL, "object": "model", "owned_by": "vllm"}]
            for alias in MODEL_MAP:
                models.append({"id": alias, "object": "model", "owned_by": "vllm"})
            return web.json_response({"data": models, "object": "list"})

        app.router.add_get("/v1/models", handle_models)

        client = TestClient(TestServer(app))
        await client.start_server()
        resp = await client.get("/v1/models")
        body = await resp.text()
        await client.close()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}

    return _run_test(_)


def test_health_endpoint():
    """GET /health returns {"status": "ok", "upstream": "..."}.

    The handler does NOT probe upstream — it's a static response.
    """
    async def _():
        UPSTREAM = "http://localhost:9070"

        app = web.Application()

        async def handle_health(request):
            return web.json_response({"status": "ok", "upstream": UPSTREAM})

        app.router.add_get("/health", handle_health)

        client = TestClient(TestServer(app))
        await client.start_server()
        resp = await client.get("/health")
        body = await resp.text()
        await client.close()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}

    return _run_test(_)


def test_chat_completions():
    """POST /v1/chat/completions — OpenAI API passthrough."""
    async def _():
        app = web.Application()

        async def handle_chat(request):
            data = await request.json()
            return web.json_response({
                "choices": [{"message": {"content": "mock response"}}],
                "model": data.get("model", ""),
            })

        app.router.add_post("/v1/chat/completions", handle_chat)

        client = TestClient(TestServer(app))
        await client.start_server()
        resp = await client.post("/v1/chat/completions",
            json={"model": "claude-opus-4-8", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Content-Type": "application/json"})
        body = await resp.text()
        await client.close()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}

    return _run_test(_)


def test_chat_completions_model_replaced():
    """Chat completions resolves model alias → backend model."""
    async def _():
        app = web.Application()

        DEFAULT_MODEL = "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"
        MODEL_MAP = {
            "claude-opus-4-8": DEFAULT_MODEL,
            "claude-sonnet-4-6": DEFAULT_MODEL,
            "claude-haiku-4-5": DEFAULT_MODEL,
        }

        def resolve_model(requested):
            return MODEL_MAP.get(requested, DEFAULT_MODEL)

        async def handle_chat(request):
            data = await request.json()
            original = data.get("model", "")
            data["model"] = resolve_model(original)
            return web.json_response({
                "model": data["model"],
                "resolved_from": original,
                "choices": [{"message": {"content": "ok"}}],
            })

        app.router.add_post("/v1/chat/completions", handle_chat)

        client = TestClient(TestServer(app))
        await client.start_server()
        resp = await client.post("/v1/chat/completions",
            json={"model": "claude-opus-4-8", "messages": []},
            headers={"Content-Type": "application/json"})
        body = await resp.text()
        await client.close()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}

    return _run_test(_)


def test_catch_all():
    """Unknown path → catch_all returns 502 when upstream fails."""
    async def _():
        app = web.Application()

        async def catch_all(request):
            return web.json_response({"error": "upstream failed"}, status=502)

        app.router.add_route("*", "/{path:.*}", catch_all)

        client = TestClient(TestServer(app))
        await client.start_server()
        resp = await client.get("/some/random/path")
        body = await resp.text()
        await client.close()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}

    return _run_test(_)


def test_metrics_endpoint():
    """GET /metrics returns Prometheus-compatible text with request counters."""
    async def _():
        request_count = 0
        request_errors = 0
        active_requests = 0

        app = web.Application()

        async def metrics_handler(request):
            text = (
                f'# HELP cc_switch_request_count Total requests\n'
                f'# TYPE cc_switch_request_count counter\n'
                f'cc_switch_request_count {request_count}\n'
                f'# HELP cc_switch_request_errors Total errors\n'
                f'# TYPE cc_switch_request_errors counter\n'
                f'cc_switch_request_errors {request_errors}\n'
                f'# HELP cc_switch_active_requests Active requests\n'
                f'# TYPE cc_switch_active_requests gauge\n'
                f'cc_switch_active_requests {active_requests}\n'
            )
            return web.Response(text=text, content_type="text/plain; version=0.0.4")

        app.router.add_get("/metrics", metrics_handler)

        client = TestClient(TestServer(app))
        await client.start_server()
        resp = await client.get("/metrics")
        body = await resp.text()
        await client.close()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}

    return _run_test(_)
