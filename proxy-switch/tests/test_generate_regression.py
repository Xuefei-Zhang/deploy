"""Regression tests for generate-litellm-config.py.

Tests that verify:
1. Config generation works with new template
2. Model switching is handled correctly
3. No duplicate entries in generated config
"""

import sys
import os
import json
import tempfile
import importlib.util
from unittest.mock import patch, MagicMock

import pytest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)


def _load_generate_config_module():
    """Load generate-litellm-config.py via importlib."""
    sys.modules.pop("generate_litellm_config", None)
    sys.modules.pop("core", None)
    sys.modules.pop("core.backend_detect", None)

    import types
    fake_bd = types.ModuleType("core.backend_detect")
    fake_bd.detect = MagicMock()
    fake_bd.scan_active_ports = MagicMock()
    fake_core = types.ModuleType("core")
    fake_core.backend_detect = fake_bd
    sys.modules["core"] = fake_core
    sys.modules["core.backend_detect"] = fake_bd

    path = os.path.join(PROJECT_DIR, "core", "generate-litellm-config.py")
    spec = importlib.util.spec_from_file_location("generate_litellm_config", path)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass
    return mod


@pytest.fixture()
def generate_mod():
    """Load the generate config module."""
    return _load_generate_config_module()


@pytest.fixture()
def template_path(tmp_path):
    """Create a test template with the new format."""
    template = """model_list:
  - model_name: "Qwen3.6-27B-FP8"
    litellm_params:
      model: openai/__CURRENT_MODEL__
      api_base: http://localhost:{{BACKEND_PORT}}/v1
      api_key: sk-vllm-local
      timeout: 600
      max_retries: 2
  - model_name: "claude-*"
    litellm_params:
      model: openai/*
      api_base: http://localhost:{{BACKEND_PORT}}/v1
      api_key: sk-vllm-local
      timeout: 600
      max_retries: 2
  - model_name: "*"
    litellm_params:
      model: openai/*
      api_base: http://localhost:{{BACKEND_PORT}}/v1
      api_key: sk-vllm-local
      timeout: 600
      max_retries: 2

litellm_settings:
  max_num_seqs: 8
  callbacks: ["prometheus"]
"""
    p = tmp_path / "template.yaml"
    p.write_text(template)
    return str(p)


class TestGenerateConfigRegression:
    """Regression tests for config generation."""

    def test_no_duplicate_entries(self, generate_mod, template_path, tmp_path):
        """Generated config should not have duplicate model entries."""
        output = tmp_path / "output.yaml"
        generate_mod.generate_config(
            template_path, str(output), 9070, ["Qwen3.6-27B-FP8"]
        )

        import yaml
        with open(output) as f:
            config = yaml.safe_load(f)

        model_names = [m["model_name"] for m in config["model_list"]]
        assert len(model_names) == len(set(model_names)), \
            f"Duplicate model entries: {model_names}"

    def test_current_model_replaced(self, generate_mod, template_path, tmp_path):
        """__CURRENT_MODEL__ should be replaced with backend model."""
        output = tmp_path / "output.yaml"
        generate_mod.generate_config(
            template_path, str(output), 9070, ["Llama-3-70B"]
        )

        content = output.read_text()
        assert "__CURRENT_MODEL__" not in content, "Placeholder not replaced"
        assert "openai/Llama-3-70B" in content, "Backend model not in config"

    def test_backend_port_replaced(self, generate_mod, template_path, tmp_path):
        """{{BACKEND_PORT}} should be replaced with actual port."""
        output = tmp_path / "output.yaml"
        generate_mod.generate_config(
            template_path, str(output), 9070, ["Qwen3.6-27B-FP8"]
        )

        content = output.read_text()
        assert "{{BACKEND_PORT}}" not in content, "Port placeholder not replaced"
        assert "http://localhost:9070/v1" in content, "Backend URL incorrect"

    def test_model_switching_regression(self, generate_mod, template_path, tmp_path):
        """Model switching should work: new config reflects new model."""
        output = tmp_path / "output.yaml"

        # First config with Qwen
        generate_mod.generate_config(
            template_path, str(output), 9070, ["Qwen3.6-27B-FP8"]
        )
        content1 = output.read_text()
        assert "Qwen3.6-27B-FP8" in content1

        # Switch to Llama - simulate restart
        generate_mod.generate_config(
            template_path, str(output), 9070, ["Llama-3-70B"]
        )
        content2 = output.read_text()
        assert "Llama-3-70B" in content2
        # model_name "Qwen3.6-27B-FP8" is a fixed alias, so it stays — check routing changed
        assert "openai/Llama-3-70B" in content2
        assert "openai/Qwen3.6-27B-FP8" not in content2

    def test_catchall_route_preserved(self, generate_mod, template_path, tmp_path):
        """Wildcard catchall route should be preserved after model switch."""
        output = tmp_path / "output.yaml"
        generate_mod.generate_config(
            template_path, str(output), 9070, ["Llama-3-70B"]
        )

        import yaml
        with open(output) as f:
            config = yaml.safe_load(f)

        model_names = [m["model_name"] for m in config["model_list"]]
        assert "*" in model_names, "Catchall route missing"
        assert "claude-*" in model_names, "Claude route missing"


class TestTemplateValidation:
    """Template validation tests."""

    def test_template_syntax(self):
        """Template should be valid YAML."""
        import yaml
        template_path = os.path.join(PROJECT_DIR, "litellm-proxy-config.template.yaml")
        with open(template_path) as f:
            config = yaml.safe_load(f)
        assert "model_list" in config

    def test_template_has_required_routes(self):
        """Template should have all required routes."""
        import yaml
        template_path = os.path.join(PROJECT_DIR, "litellm-proxy-config.template.yaml")
        with open(template_path) as f:
            config = yaml.safe_load(f)

        model_names = [m["model_name"] for m in config["model_list"]]
        assert "Qwen3.6-27B-FP8" in model_names
        assert "claude-*" in model_names
        assert "*" in model_names

    def test_route_priority(self):
        """Routes should be in correct priority order."""
        import yaml
        template_path = os.path.join(PROJECT_DIR, "litellm-proxy-config.template.yaml")
        with open(template_path) as f:
            config = yaml.safe_load(f)

        model_names = [m["model_name"] for m in config["model_list"]]
        assert model_names.index("Qwen3.6-27B-FP8") < model_names.index("claude-*")
        assert model_names.index("claude-*") < model_names.index("*")
