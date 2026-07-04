"""Seam 8: generate-litellm-config — get_backend_model, generate_config.

Uses importlib since filename has dashes (generate-litellm-config.py).
"""
import sys
import os
import json
import importlib.util
from unittest.mock import patch, MagicMock

import pytest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)


def _load_generate_config_module(detect_mock=None):
    """Load generate-litellm-config.py via importlib (filename has dashes).

    detect_mock: if provided, patch sys.modules['core.backend_detect'].detect
    BEFORE exec_module so the import picks it up.

    Creates a fresh module each time (removes from sys.modules if present)
    so each test gets a clean import with the correct mock.
    """
    # Remove any previous import of this module so we get a fresh one
    sys.modules.pop("generate_litellm_config", None)
    # Also clear core if we created a fake one
    fake_core = sys.modules.pop("core", None)
    fake_bd = sys.modules.pop("core.backend_detect", None)

    # Set up the backend_detect module the generated code will import
    import types
    fake_bd = types.ModuleType("core.backend_detect")
    if detect_mock is not None:
        fake_bd.detect = detect_mock
    else:
        from core.backend_detect import detect as real_detect
        fake_bd.detect = real_detect
    fake_core = types.ModuleType("core")
    fake_core.backend_detect = fake_bd
    sys.modules["core"] = fake_core
    sys.modules["core.backend_detect"] = fake_bd

    path = os.path.join(PROJECT_DIR, "core", "generate-litellm-config.py")
    spec = importlib.util.spec_from_file_location(
        "generate_litellm_config", path
    )
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass
    return mod


class TestGetBackendModel:
    """get_backend_model queries the backend and returns model name."""

    def test_returns_model_when_available(self, monkeypatch):
        """Backend responds with model → returns it."""
        mock_info = MagicMock()
        mock_info.model = "my-model"
        mock_info.engine = "vllm"

        mod = _load_generate_config_module(
            detect_mock=lambda port=9070, timeout=5: mock_info
        )
        result = mod.get_backend_model(port=9070)
        assert result == "my-model"

    def test_returns_engine_name_when_model_missing(self, monkeypatch):
        """Backend responds but no model → returns engine name as fallback."""
        mock_info = MagicMock()
        mock_info.model = None
        mock_info.engine = "vllm"

        mod = _load_generate_config_module(
            detect_mock=lambda port=9070, timeout=5: mock_info
        )
        result = mod.get_backend_model(port=9070)
        assert result == "vllm"

    def test_exits_error_when_no_backend(self):
        """No backend detected → sys.exit(1)."""
        mock_info = MagicMock()
        mock_info.model = None
        mock_info.engine = "unknown"

        mod = _load_generate_config_module(
            detect_mock=lambda port=9070, timeout=5: mock_info
        )
        with pytest.raises(SystemExit) as exc:
            mod.get_backend_model(port=9070)
        assert exc.value.code == 1


class TestGenerateConfig:
    """generate_config reads template, replaces placeholders, writes output."""

    def _get_module(self):
        """Load module without special detect mock."""
        return _load_generate_config_module(detect_mock=None)

    def test_replaces_backend_model_placeholder(self, write_text):
        template = (
            "model_list:\n"
            "  - model_name: claude-opus\n"
            "    litellm_params:\n"
            "      model: openai/{{BACKEND_MODEL}}\n"
        )
        template_path = write_text("template.yaml", template)
        output_path = write_text("output.yaml", "garbage")

        mod = self._get_module()
        mod.generate_config(template_path, output_path, "my-model.gguf")

        with open(output_path) as f:
            content = f.read()
        assert "my-model.gguf" in content
        assert "{{BACKEND_MODEL}}" not in content

    def test_replaces_multiple_placeholders(self, write_text):
        template = "model: {{BACKEND_MODEL}} and {{BACKEND_MODEL}}\n"
        template_path = write_text("t.yaml", template)
        output_path = write_text("o.yaml", "")

        mod = self._get_module()
        mod.generate_config(template_path, output_path, "model-a")

        with open(output_path) as f:
            content = f.read()
        assert content.count("model-a") == 2
        assert "{{BACKEND_MODEL}}" not in content

    def test_raises_file_not_found_when_template_missing(self, write_text):
        output_path = write_text("o.yaml", "")

        mod = self._get_module()
        with pytest.raises(FileNotFoundError):
            mod.generate_config("/nonexistent/template.yaml", output_path, "model")

    def test_preserves_non_placeholder_lines(self, write_text):
        template = (
            "callbacks: [prometheus]\n"
            "timeout: 600\n"
            "model: {{BACKEND_MODEL}}\n"
        )
        template_path = write_text("t.yaml", template)
        output_path = write_text("o.yaml", "")

        mod = self._get_module()
        mod.generate_config(template_path, output_path, "test-model")

        with open(output_path) as f:
            lines = f.readlines()
        content = "".join(lines)
        assert "callbacks: [prometheus]" in content
        assert "timeout: 600" in content

    def test_overwrites_output_file(self, write_text):
        template_path = write_text("t.yaml", "model: {{BACKEND_MODEL}}\n")
        output_path = write_text("o.yaml", "old content\n")

        mod = self._get_module()
        mod.generate_config(template_path, output_path, "new-model")

        with open(output_path) as f:
            assert f.read() == "model: new-model\n"


class TestMain:
    """main() entry point — uses get_backend_model + generate_config."""

    def test_main_exits_gracefully_when_backend_unreachable(self):
        """If --port target unreachable, main exits 1."""
        mock_info = MagicMock()
        mock_info.model = None
        mock_info.engine = "unknown"

        mod = _load_generate_config_module(
            detect_mock=lambda port=9070, timeout=5: mock_info
        )
        mod.sys.argv = ["generate-litellm-config.py", "--port", "9999"]

        with pytest.raises(SystemExit) as exc:
            mod.main()
        assert exc.value.code == 1
