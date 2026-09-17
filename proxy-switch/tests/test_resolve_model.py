"""Seam 1: resolve_model — alias → backend model mapping."""
import sys
import os
from unittest.mock import patch, MagicMock

import pytest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)


@pytest.fixture(autouse=True)
def _mock_proxy_module(monkeypatch):
    """Mock the backend_detect import and _detect call in cc-switch-proxy."""
    mock_backend = MagicMock()
    mock_backend.model = "test-backend-model.gguf"
    mock_backend.engine = "llama-server"
    monkeypatch.setenv("UPSTREAM", "http://localhost:9070")
    monkeypatch.setenv("API_KEY", "sk-test")

    # Patch the detect call
    def fake_detect(port=9070, timeout=5):
        return mock_backend

    # Patch the module directly via sys.modules
    import types
    fake_detect_mod = types.ModuleType("backend_detect")
    fake_detect_mod.detect = fake_detect
    monkeypatch.setitem(sys.modules, "backend_detect", fake_detect_mod)

    # Now import the real module — it will use our mock
    import importlib
    proxy_mod = importlib.import_module("cc-switch-proxy")
    return proxy_mod


@pytest.fixture()
def proxy_module(_mock_proxy_module):
    return _mock_proxy_module


class TestResolveModel:
    """resolve_model maps known aliases to the detected backend model."""

    def test_known_alias_returns_backend_model(self, proxy_module):
        result = proxy_module.resolve_model("claude-opus-4-8")
        assert result == "test-backend-model.gguf"

    def test_all_known_aliases_map_to_backend(self, proxy_module):
        expected_model = "test-backend-model.gguf"
        for alias in ("claude-opus-4-8", "claude-opus-4-8[1m]",
                       "claude-opus-4-7", "claude-opus-4-7[1m]",
                       "claude-sonnet-4-6", "claude-sonnet-4-5",
                       "claude-haiku-4-5"):
            assert proxy_module.resolve_model(alias) == expected_model

    def test_unknown_alias_returns_default(self, proxy_module):
        result = proxy_module.resolve_model("some-unknown-model")
        # Should fall back to DEFAULT_MODEL (the backend model)
        assert result == "test-backend-model.gguf"

    def test_empty_string_returns_default(self, proxy_module):
        result = proxy_module.resolve_model("")
        assert result == "test-backend-model.gguf"

    def test_none_raises(self, proxy_module):
        # Passing None is not a valid use, but let's check it doesn't crash
        # MODEL_MAP.get(None, DEFAULT_MODEL) returns DEFAULT_MODEL
        result = proxy_module.resolve_model(None)
        assert result == "test-backend-model.gguf"

    def test_model_map_contains_all_aliases(self, proxy_module):
        # Sanity: the MODEL_MAP is not empty and has all the Claude aliases
        # (MODEL_MAP lives in core.model_mapping, not on the proxy module)
        model_map = proxy_module.model_mapping.MODEL_MAP
        assert len(model_map) >= 7
        assert "claude-opus-4-8" in model_map
        assert "claude-sonnet-4-6" in model_map
        assert "claude-haiku-4-5" in model_map

    def test_default_model_equals_backend_model(self, proxy_module):
        # DEFAULT_MODEL lives in core.model_mapping (proxy module only re-exports resolve_model)
        assert proxy_module.model_mapping.DEFAULT_MODEL == "test-backend-model.gguf"
