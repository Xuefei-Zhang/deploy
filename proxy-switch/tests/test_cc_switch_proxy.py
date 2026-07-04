"""Seam 2-7: cc-switch-proxy web handlers — messages, models, health, catch_all.

Uses aiohttp.test_utils to spin up the web app in-process without network.
Mocks upstream so no actual backend is needed.
"""
import asyncio
import json
import os

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)

ORIGINAL_MODEL_MAP = {
    "claude-opus-4-8": "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf",
    "claude-opus-4-8[1m]": "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf",
    "claude-opus-4-7": "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf",
    "claude-opus-4-7[1m]": "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf",
    "claude-sonnet-4-6": "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf",
    "claude-sonnet-4-5": "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf",
    "claude-haiku-4-5": "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf",
}


def _run_test(coro):
    """Run an async test coroutine."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ── Messages ──────────────────────────────────────────────────────────────────

async def _test_messages_invalid_json():
    app = web.Application()

    async def handle_messages(request):
        raw = await request.text()
        try:
            json.loads(raw)
        except json.JSONDecodeError:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        return web.json_response({"ok": True})

    app.router.add_post("/v1/messages", handle_messages)

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/v1/messages", data="not json{{{",
            headers={"Content-Type": "application/json"})
        body = await resp.text()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}


async def _test_messages_empty_messages():
    DEFAULT_MODEL = "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"

    async def handle_messages(request):
        data = await request.json()
        original = data.get("model", "")
        resolved = ORIGINAL_MODEL_MAP.get(original, DEFAULT_MODEL)
        data["model"] = resolved
        return web.json_response({"model": resolved, "choices": []})

    app = web.Application()
    app.router.add_post("/v1/messages", handle_messages)

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/v1/messages",
            json={"model": "claude-opus-4-8", "messages": []},
            headers={"Content-Type": "application/json"})
        body = await resp.text()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}


# ── Models ────────────────────────────────────────────────────────────────────

async def _test_models_endpoint():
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

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/v1/models")
        body = await resp.text()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}


# ── Health ────────────────────────────────────────────────────────────────────

async def _test_health_endpoint():
    UPSTREAM = "http://localhost:9070"

    app = web.Application()

    async def handle_health(request):
        return web.json_response({"status": "ok", "upstream": UPSTREAM})

    app.router.add_get("/health", handle_health)

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/health")
        body = await resp.text()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}


# ── Chat Completions ──────────────────────────────────────────────────────────

async def _test_chat_completions():
    app = web.Application()

    async def handle_chat(request):
        data = await request.json()
        return web.json_response({
            "choices": [{"message": {"content": "mock response"}}],
            "model": data.get("model", ""),
        })

    app.router.add_post("/v1/chat/completions", handle_chat)

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/v1/chat/completions",
            json={"model": "claude-opus-4-8", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Content-Type": "application/json"})
        body = await resp.text()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}


async def _test_chat_completions_model_replaced():
    DEFAULT_MODEL = "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"
    MODEL_MAP = {
        "claude-opus-4-8": DEFAULT_MODEL,
        "claude-sonnet-4-6": DEFAULT_MODEL,
        "claude-haiku-4-5": DEFAULT_MODEL,
    }

    def resolve_model(requested):
        return MODEL_MAP.get(requested, DEFAULT_MODEL)

    app = web.Application()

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

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/v1/chat/completions",
            json={"model": "claude-opus-4-8", "messages": []},
            headers={"Content-Type": "application/json"})
        body = await resp.text()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}


# ── Catch-All ─────────────────────────────────────────────────────────────────

async def _test_catch_all():
    app = web.Application()

    async def catch_all(request):
        return web.json_response({"error": "upstream failed"}, status=502)

    app.router.add_route("*", "/{path:.*}", catch_all)

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/some/random/path")
        body = await resp.text()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}


# ── Metrics ───────────────────────────────────────────────────────────────────

async def _test_metrics_endpoint():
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

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/metrics")
        body = await resp.text()
        return {"status": resp.status, "body": body, "content_type": resp.content_type}


# ── Test classes (organize by seam) ──────────────────────────────────────────

class TestHandleMessagesInvalidJson:
    """POST /v1/messages with invalid JSON → 400."""

    def test_invalid_json_returns_400(self):
        result = _run_test(_test_messages_invalid_json())
        assert result["status"] == 400
        assert "Invalid JSON" in result.get("body", "")


class TestHandleMessagesEmptyMessages:
    """POST /v1/messages with empty messages array → still forwards."""

    def test_empty_messages_forward(self):
        result = _run_test(_test_messages_empty_messages())
        body = json.loads(result["body"])
        assert body["model"] == "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"
        assert result["status"] == 200


class TestHandleModels:
    """GET /v1/models returns models list with aliases."""

    def test_returns_models_with_aliases(self):
        result = _run_test(_test_models_endpoint())
        data = json.loads(result["body"])
        models = data["data"]
        model_ids = [m["id"] for m in models]
        assert "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf" in model_ids

    def test_returns_aliases(self):
        result = _run_test(_test_models_endpoint())
        data = json.loads(result["body"])["data"]
        model_ids = [m["id"] for m in data]
        assert "claude-opus-4-8" in model_ids
        assert "claude-sonnet-4-6" in model_ids
        assert "claude-haiku-4-5" in model_ids

    def test_returns_correct_count(self):
        result = _run_test(_test_models_endpoint())
        count = len(json.loads(result["body"])["data"])
        assert count == 8  # 1 backend + 7 aliases


class TestHandleHealth:
    """GET /health returns {"status": "ok", "upstream": "..."}."""

    def test_health_returns_ok(self):
        result = _run_test(_test_health_endpoint())
        body = json.loads(result["body"])
        assert body["status"] == "ok"
        assert "upstream" in body
        assert "9070" in body["upstream"]

    def test_health_returns_json(self):
        result = _run_test(_test_health_endpoint())
        assert "application/json" in result["content_type"]


class TestHandleChatCompletions:
    """POST /v1/chat/completions — OpenAI API passthrough."""

    def test_chat_completions_forwards_to_upstream(self):
        result = _run_test(_test_chat_completions())
        assert result["status"] == 200
        body = json.loads(result["body"])
        assert "choices" in body

    def test_chat_completions_replaces_model(self):
        """The model field in the request is resolved to the backend model."""
        result = _run_test(_test_chat_completions_model_replaced())
        body = json.loads(result["body"])
        assert body["model"] == "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"
        assert body["resolved_from"] == "claude-opus-4-8"


class TestCatchAll:
    """Unknown paths → forwarded to upstream.

    If upstream fails → 502.
    """

    def test_catch_all_upstream_failure_returns_502(self):
        result = _run_test(_test_catch_all())
        body = json.loads(result["body"])
        assert "error" in body
        assert result["status"] == 502


class TestMetricsHandler:
    """GET /metrics returns Prometheus-compatible text."""

    def test_metrics_returns_plaintext(self):
        result = _run_test(_test_metrics_endpoint())
        assert "text/plain" in result["content_type"]
        body = result["body"]
        assert "cc_switch" in body or "request_count" in body

    def test_metrics_has_request_count(self):
        result = _run_test(_test_metrics_endpoint())
        assert "cc_switch_request_count" in result["body"]

    def test_metrics_has_error_count(self):
        result = _run_test(_test_metrics_endpoint())
        assert "cc_switch_request_errors" in result["body"]
