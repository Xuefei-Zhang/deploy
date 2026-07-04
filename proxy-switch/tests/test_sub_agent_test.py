"""Seam 5: sub_agent_test — run_sub_agent_test result paths."""
import sys
import os
import subprocess
from unittest.mock import patch, MagicMock

import pytest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core.sub_agent_test import run_sub_agent_test, SubAgentResult


class TestSubAgentResult:
    """SubAgentResult is a dataclass with expected fields."""

    def test_has_expected_fields(self):
        r = SubAgentResult(
            success=True,
            exit_code=0,
            test_dir="/tmp/x",
            output_log="/tmp/y",
        )
        assert r.success is True
        assert r.exit_code == 0
        assert r.test_dir == "/tmp/x"
        assert r.output_log == "/tmp/y"

    def test_optional_error(self):
        r = SubAgentResult(
            success=False,
            exit_code=1,
            test_dir="/tmp/x",
            output_log="",
            error="something broke",
        )
        assert r.error == "something broke"


class TestRunSubAgentTest:
    """run_sub_agent_test — success, failure, timeout, missing claude paths."""

    def test_claude_not_found(self):
        """When 'claude' CLI doesn't exist → FileNotFoundError result."""
        with patch("core.sub_agent_test.subprocess.run") as mock_run:
            mock_run.side_effect = FileNotFoundError("claude")
            result = run_sub_agent_test()
            assert result.success is False
            assert result.exit_code == 127
            assert result.error == "claude CLI not found"

    def test_creates_test_dir(self):
        """Creates a temp directory even when claude is missing."""
        with patch("core.sub_agent_test.subprocess.run") as mock_run:
            mock_run.side_effect = FileNotFoundError("claude")
            result = run_sub_agent_test()
            # mkdtemp prefix is appended after the base temp dir
            assert result.test_dir
            assert os.path.isdir(result.test_dir)
            assert "deploy-guide" in result.test_dir

    def test_timeout(self):
        """TimeoutExpired → success=False, exit_code=124."""
        with patch("core.sub_agent_test.subprocess.run") as mock_run:
            mock_run.side_effect = subprocess.TimeoutExpired("claude", 180)
            result = run_sub_agent_test(timeout=180)
            assert result.success is False
            assert result.exit_code == 124
            assert "Timeout" in result.error

    def test_subprocess_returns_nonzero(self):
        """subprocess exits non-zero → success=False (file not created)."""
        with patch("core.sub_agent_test.subprocess.run") as mock_run:
            mock_proc = MagicMock()
            mock_proc.returncode = 1
            mock_proc.stdout = ""
            mock_proc.stderr = "error output"
            mock_run.return_value = mock_proc
            result = run_sub_agent_test()
            assert result.success is False
            assert result.exit_code == 1

    def test_success_when_file_created(self):
        """If hello_file exists and exit code is not 124 → success."""
        def mock_run_with_file(*args, **kwargs):
            # Extract the hello.cpp path from the command string
            cmd = args[0] if args else kwargs.get("args", [])
            prompt = cmd[2] if len(cmd) > 2 else ""
            # Parse hello.cpp path from: "Write ... to /path/to/hello.cpp, then ..."
            import re
            m = re.search(r"to (.*?/hello\.cpp)", prompt)
            hello_file = m.group(1) if m else None
            if hello_file:
                os.makedirs(os.path.dirname(hello_file), exist_ok=True)
                with open(hello_file, "w") as f:
                    f.write("hello")
            proc = MagicMock()
            proc.returncode = 0
            proc.stdout = "done"
            proc.stderr = ""
            return proc

        with patch("core.sub_agent_test.subprocess.run", side_effect=mock_run_with_file):
            result = run_sub_agent_test()
            assert result.success is True
            assert result.exit_code == 0

    def test_custom_base_url_and_key(self):
        """Custom base_url and api_key are passed through to env."""
        with patch("core.sub_agent_test.subprocess.run") as mock_run:
            mock_proc = MagicMock()
            mock_proc.returncode = 0
            mock_proc.stdout = ""
            mock_proc.stderr = ""
            mock_run.return_value = mock_proc
            result = run_sub_agent_test(
                base_url="http://127.0.0.1:15721",
                api_key="sk-test-123",
            )
            assert mock_run.called
            call_kwargs = mock_run.call_args
            env = call_kwargs.kwargs.get("env", call_kwargs[1].get("env"))
            assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:15721"
            assert env["ANTHROPIC_API_KEY"] == "sk-test-123"

    def test_generic_exception(self):
        """Generic exception during run → success=False with error string."""
        with patch("core.sub_agent_test.subprocess.run") as mock_run:
            mock_run.side_effect = RuntimeError("disk full")
            result = run_sub_agent_test()
            assert result.success is False
            assert result.exit_code == -1
            assert "disk full" in result.error
