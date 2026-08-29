"""Smoke tests for proxy-switch — requires vLLM backend running.

These tests verify the full request chain:
Agent → LiteLLM → vLLM

Run with:
    pytest tests/test_smoke.py -v

Requirements:
- vLLM backend running on :9070
- LiteLLM proxy running on :15721
- Backend model loaded
"""

import json
import time
import pytest
import urllib.request
import urllib.error

# ─── Fixtures ───────────────────────────────────────────────────────────

BACKEND_URL = "http://localhost:9070/v1"
PROXY_URL = "http://localhost:15721/v1"
PROXY_KEY = "sk-litellm-proxy"
BACKEND_KEY = "sk-vllm-local"


def _get(url: str, headers: dict = None) -> dict:
    """HTTP GET returning parsed JSON."""
    req = urllib.request.Request(url)
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def _post_chat(url: str, model: str, message: str = "Say hello", max_tokens: int = 500) -> dict:
    """POST to chat/completions endpoint.

    max_tokens=500 (was 10): thinking models consume the token budget on
    reasoning before producing content; 10 can leave message.content empty.
    """
    data = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": message}],
        "max_tokens": max_tokens,
    }).encode()

    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if PROXY_KEY and "15721" in url:
        req.add_header("Authorization", f"Bearer {PROXY_KEY}")
    elif BACKEND_KEY and "9070" in url:
        req.add_header("Authorization", f"Bearer {BACKEND_KEY}")

    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


# ─── Tests ──────────────────────────────────────────────────────────────

class TestBackendHealth:
    """Verify vLLM backend is healthy."""

    def test_backend_returns_models(self):
        """vLLM /v1/models should return at least one model."""
        data = _get(f"{BACKEND_URL}/models")
        models = data.get("data", [])
        assert len(models) > 0, "Backend returned no models"
        assert all("id" in m for m in models), "Model entries missing 'id' field"

    def test_backend_model_loaded(self):
        """Current model should be loaded."""
        data = _get(f"{BACKEND_URL}/models")
        model_ids = [m["id"] for m in data.get("data", [])]
        # Just verify we can get a model name
        assert len(model_ids) >= 1


class TestProxyHealth:
    """Verify LiteLLM proxy is healthy."""

    def test_proxy_returns_models(self):
        """Proxy /v1/models should return models."""
        headers = {"Authorization": f"Bearer {PROXY_KEY}"}
        data = _get(f"{PROXY_URL}/models", headers=headers)
        models = data.get("data", [])
        assert len(models) > 0, "Proxy returned no models"

    def test_proxy_has_wildcard_routes(self):
        """Proxy should have wildcard routes configured."""
        headers = {"Authorization": f"Bearer {PROXY_KEY}"}
        data = _get(f"{PROXY_URL}/models", headers=headers)
        model_ids = [m["id"] for m in data.get("data", [])]
        # After wildcard config, we should see backend models, not just aliases
        assert any("Qwen" in m or "Llama" in m for m in model_ids), \
            f"Expected backend model in list, got: {model_ids}"


class TestRequestFlow:
    """Verify full request flow through proxy."""

    def test_fixed_model_request(self):
        """Request with fixed model name should succeed."""
        # Get actual model from backend
        backend_models = _get(f"{BACKEND_URL}/models")
        model_id = backend_models["data"][0]["id"]

        result = _post_chat(f"{PROXY_URL}/chat/completions", model=model_id)
        assert "choices" in result
        assert len(result["choices"]) > 0
        content = result["choices"][0]["message"]["content"]
        assert len(content) > 0, "Empty response from model"

    def test_catchall_request(self):
        """Request with wildcard model should work if backend has it."""
        backend_models = _get(f"{BACKEND_URL}/models")
        model_id = backend_models["data"][0]["id"]

        # Use catchall route with the actual model name
        result = _post_chat(f"{PROXY_URL}/chat/completions", model=model_id)
        assert "choices" in result

    def test_catchall_unknown_model_returns_404(self):
        """Unknown model names are routed to the backend via * catch-all (not 404)."""
        result = _post_chat(f"{PROXY_URL}/chat/completions", model="nonexistent-model-xyz")
        assert "choices" in result, f"Expected successful response, got: {result}"


class TestModelDiscovery:
    """Verify /v1/models returns backend models, not config aliases."""

    def test_models_are_backend_real(self):
        """Proxy /v1/models should return backend models when using openai/*."""
        headers = {"Authorization": f"Bearer {PROXY_KEY}"}
        data = _get(f"{PROXY_URL}/models", headers=headers)
        model_ids = [m["id"] for m in data.get("data", [])]

        # Should contain backend models, not just config aliases like "fast"
        backend_data = _get(f"{BACKEND_URL}/models")
        backend_ids = [m["id"] for m in backend_data.get("data", [])]

        # Intersection should have at least one real backend model
        intersection = set(model_ids) & set(backend_ids)
        assert len(intersection) > 0, f"No backend models found in proxy. Backend: {backend_ids}, Proxy: {model_ids}"


class TestRegression:
    """Regression tests — catch bugs that broke before."""

    def test_no_duplicate_model_entries(self):
        """Config should not have duplicate model entries."""
        headers = {"Authorization": f"Bearer {PROXY_KEY}"}
        data = _get(f"{PROXY_URL}/models", headers=headers)
        model_ids = [m["id"] for m in data.get("data", [])]
        seen = set()
        duplicates = []
        for m in model_ids:
            if m in seen:
                duplicates.append(m)
            seen.add(m)
        assert len(duplicates) == 0, f"Duplicate models in config: {duplicates}"
    def test_claude_wildcard_routes_to_backend(self):
        """claude-* wildcard model names should route to the backend model, not 404.

        Regression: the claude-* route used 'openai/*' which resolved the *
        to the matched suffix (e.g., 'opus-4-8'), causing vLLM 404.
        Fixed by using 'openai/__CURRENT_MODEL__' instead.
        """
        result = _post_chat(
            f"{PROXY_URL}/chat/completions",
            model="claude-opus-4-8",
            message="ok",
        )
        assert "choices" in result, f"claude-* wildcard should route to backend, got: {result}"

    def test_model_name_matches_backend(self):
        """Proxy should be configured with backend model name."""
        headers = {"Authorization": f"Bearer {PROXY_KEY}"}
        proxy_data = _get(f"{PROXY_URL}/models", headers=headers)
        proxy_models = [m["id"] for m in proxy_data.get("data", [])]

        backend_data = _get(f"{BACKEND_URL}/models")
        backend_models = [m["id"] for m in backend_data.get("data", [])]

        # At least one backend model should be proxyable
        common = set(proxy_models) & set(backend_models)
        assert len(common) > 0, f"Proxy has no overlap with backend. Proxy: {proxy_models}, Backend: {backend_models}"
