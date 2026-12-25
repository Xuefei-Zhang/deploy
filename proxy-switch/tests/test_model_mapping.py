"""Seams 1, 9: resolve_model, update_model_map, MODEL_MAP."""
import copy
import sys
import os

import pytest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core.model_mapping import (
    DEFAULT_MODEL,
    MODEL_MAP,
    resolve_model,
    update_model_map,
)

# ── Fixtures ──────────────────────────────────────────────────────────────────

_original_model_map = copy.deepcopy(MODEL_MAP)
_original_default = DEFAULT_MODEL


@pytest.fixture(autouse=True)
def _restore_state():
    """Restore original MODEL_MAP and DEFAULT_MODEL after each test.

    update_model_map() rewrites the module-level DEFAULT_MODEL global, not
    just MODEL_MAP values; without restoring both, later test files that
    import core.model_mapping see a stale default (cross-test pollution).
    """
    yield
    MODEL_MAP.clear()
    MODEL_MAP.update(_original_model_map)
    import core.model_mapping as _mm
    _mm.DEFAULT_MODEL = _original_default


class TestResolveModel:
    """resolve_model maps known aliases → backend model; unknown → default."""

    def test_known_alias_returns_backend_model(self):
        result = resolve_model("claude-opus-4-8")
        assert result == DEFAULT_MODEL

    def test_all_known_aliases_map_to_default(self):
        for alias in MODEL_MAP:
            assert resolve_model(alias) == DEFAULT_MODEL

    def test_unknown_alias_returns_default(self):
        result = resolve_model("some-unknown-model")
        assert result == DEFAULT_MODEL

    def test_empty_string_returns_default(self):
        assert resolve_model("") == DEFAULT_MODEL

    def test_none_raises_type_error_or_returns_default(self):
        # MODEL_MAP.get(None, DEFAULT_MODEL) is safe — returns DEFAULT_MODEL
        result = resolve_model(None)  # type: ignore[arg-type]
        assert result == DEFAULT_MODEL

    def test_model_map_not_empty(self):
        assert len(MODEL_MAP) >= 7
        assert "claude-opus-4-8" in MODEL_MAP
        assert "claude-sonnet-4-6" in MODEL_MAP
        assert "claude-haiku-4-5" in MODEL_MAP


class TestUpdateModelMap:
    """update_model_map re-points all aliases to a new backend."""

    def test_all_aliases_point_to_new_model(self):
        update_model_map("new-backend-model.gguf")
        for alias in MODEL_MAP:
            assert MODEL_MAP[alias] == "new-backend-model.gguf"

    def test_default_model_updated(self):
        update_model_map("new-backend-model.gguf")
        assert resolve_model("claude-opus-4-8") == "new-backend-model.gguf"

    def test_unknown_alias_falls_to_new_default(self):
        update_model_map("new-backend-model.gguf")
        assert resolve_model("unknown") == "new-backend-model.gguf"
