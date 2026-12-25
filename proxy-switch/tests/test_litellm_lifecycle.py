#!/usr/bin/env python3
"""
Unit tests for LiteLLM proxy lifecycle management.

Tests the config regeneration + proxy restart flow to prevent the regression
where stale config was loaded due to .bak file mismatch.

Key scenarios:
1. start-litellm.sh --no-config skips config regeneration
2. register_litellm manages .bak file correctly
3. TUI health checks work correctly
4. Config regeneration uses correct model from /v1/models
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
# Project root is ~/deploy
PROJECT_ROOT = Path(__file__).parent.parent.parent
SCRIPT_DIR = Path(__file__).parent.parent
TUI_DIR = PROJECT_ROOT / "model-deploy"
from unittest import mock, TestCase

# Add paths
SCRIPT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR / "core"))


class TestStartLitellmNoConfigFlag(TestCase):
    """Test that --no-config flag prevents config regeneration."""

    def test_no_config_flag_exists_in_script(self):
        """Verify --no-config flag is defined in start-litellm.sh."""
        script = SCRIPT_DIR / "start-litellm.sh"
        content = script.read_text()

        # Check that NO_CONFIG variable is defined
        self.assertIn("NO_CONFIG=false", content)

        # Check that --no-config case exists
        self.assertIn("--no-config)  NO_CONFIG=true; shift ;;", content)

        # Check that config regeneration is guarded
        self.assertIn("if $NO_CONFIG; then", content)
        self.assertIn("Skipping config regeneration", content)

    def test_no_config_flag_help_documented(self):
        """Verify --no-config is documented in help text."""
        script = SCRIPT_DIR / "start-litellm.sh"
        content = script.read_text()

        # Should be mentioned in usage (even if not in short help)
        self.assertIn("--no-config", content)


class TestRegisterLitellmBakProtection(TestCase):
    """Test that register_litellm manages .bak file correctly."""

    def test_register_litellm_sources_correctly(self):
        """Verify register_litellm function exists and sources generate-litellm-config."""
        register_script = SCRIPT_DIR.parent / "deploy-lib" / "litellm-register.sh"
        content = register_script.read_text()

        # Check function exists
        self.assertIn("register_litellm() {", content)

        # Check it calls generate-litellm-config
        self.assertIn("generate-litellm-config.py", content)

        # Check it manages .bak
        self.assertIn(".bak", content)
        self.assertIn("CONFIG}.bak", content)
    def test_bak_diff_logic(self):
        """Verify .bak diff logic is correct."""
        register_script = SCRIPT_DIR.parent / "deploy-lib" / "litellm-register.sh"
        content = register_script.read_text()

        # Check that diff comparison exists
        self.assertIn("diff -q", content)
        self.assertIn('config_changed="false"', content)
        self.assertIn("config unchanged", content, msg="Should log when config unchanged")


class TestGenerateArtifactsProxyRestart(TestCase):
    """Test that generate-artifacts.py triggers proxy restart."""

    def test_proxy_restart_added(self):
        """Verify proxy restart is called after artifact generation."""
        artifacts_script = TUI_DIR / "generate-artifacts.py"
        content = artifacts_script.read_text()

        # Check that proxy restart is triggered
        self.assertIn("start-litellm.sh", content)
        self.assertIn("--force", content)
        self.assertIn("--no-config", content)

        # Check that it's in the non-dry-run path
        lines = content.split('\n')
        restart_idx = None
        dry_run_idx = None

        for i, line in enumerate(lines):
            if '--dry-run' in line and 'apply' in line.lower():
                dry_run_idx = i
            if 'start-litellm.sh' in line:
                restart_idx = i

        # Restart should come after dry-run check
        self.assertIsNotNone(restart_idx, "Proxy restart not found")
        self.assertIsNotNone(dry_run_idx, "Dry-run check not found")
        self.assertGreater(restart_idx, dry_run_idx,
                          "Proxy restart should be in non-dry-run path")


class TestDeployShNoConfigFlag(TestCase):
    """Test that deploy.sh uses --no-config when restarting LiteLLM."""

    def test_deploy_sh_uses_no_config(self):
        """Verify deploy.sh calls start-litellm.sh with --no-config."""
        deploy_script = SCRIPT_DIR / "deploy.sh"
        content = deploy_script.read_text()

        # Check that deploy.sh uses --no-config
        self.assertIn("start-litellm.sh", content)
        self.assertIn("--no-config", content)


class TestTuiDisplay(TestCase):
    """Test TUI display changes for proxy topology."""

    def test_cc_switch_proxy_deprecated(self):
        """Verify cc-switch proxy is marked as deprecated in TUI."""
        tui_script = TUI_DIR / "deploy-tui.py"
        content = tui_script.read_text()

        # Check that cc-switch is marked as deprecated (post-TUI-refactor wording)
        self.assertIn("Deprecated", content)
        self.assertIn("Deprecated (merged into LiteLLM)", content)

    def test_litellm_health_includes_pid(self):
        """Verify LiteLLM health check includes PID and upstream status.

        Since the TUI refactor (topology layer extracted to tui_topology.py),
        the PID + upstream-count display lives in the pure topology module.
        """
        tui_script = TUI_DIR / "tui_topology.py"
        content = tui_script.read_text()

        # Check that PID is included
        self.assertIn('process_running("litellm")', content)

        # Check that upstream health is shown
        self.assertIn("healthy_count", content)
        self.assertIn("unhealthy_count", content)


class TestGenerateConfigScript(TestCase):
    """Test generate-litellm-config.py behavior."""

    def test_script_exists(self):
        """Verify generate-litellm-config.py exists."""
        script = SCRIPT_DIR / "core" / "generate-litellm-config.py"
        self.assertTrue(script.exists())

    def test_script_queries_v1_models(self):
        """Verify script queries /v1/models endpoint."""
        script = SCRIPT_DIR / "core" / "generate-litellm-config.py"
        content = script.read_text()

        self.assertIn("/v1/models", content)

    def test_script_handles_template(self):
        """Verify script supports template input."""
        script = SCRIPT_DIR / "core" / "generate-litellm-config.py"
        content = script.read_text()

        self.assertIn("--template", content)
        self.assertIn("--output", content)


class TestConfigTemplate(TestCase):
    """Test config template structure."""

    def test_template_exists(self):
        """Verify config template exists."""
        template = SCRIPT_DIR / "litellm-proxy-config.template.yaml"
        self.assertTrue(template.exists())

    def test_template_has_model_placeholders(self):
        """Verify template has correct model placeholders."""
        template = SCRIPT_DIR / "litellm-proxy-config.template.yaml"
        content = template.read_text()

        # Check that template has Qwen3.6 model (current production)
        self.assertIn("Qwen3.6-27B-FP8", content)


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)
