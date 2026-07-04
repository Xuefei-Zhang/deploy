"""Seam 12: health_check — check_vllm_metrics, check_llama_server, check_proxy_health."""
import sys
import os
import json
import urllib.request
from unittest.mock import patch, MagicMock

import pytest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core.health_check import (
    HealthResult,
    check_vllm_metrics,
    check_llama_server,
    check_proxy_health,
    check_vllm_health,
    _extract_metric,
    run_all_checks,
    print_health_result,
)
from dataclasses import asdict


class TestExtractMetric:
    """_extract_metric from health_check — parses Prometheus text."""

    def test_found(self):
        text = "my_metric 42\n"
        assert _extract_metric(text, "my_metric") == "42"

    def test_not_found(self):
        assert _extract_metric("foo 1", "bar") is None

    def test_empty_text(self):
        assert _extract_metric("", "foo") is None


def _make_response_mock(body_str):
    """Create a mock HTTPResponse that works as a context manager."""
    mock_resp = MagicMock()
    mock_resp.read.return_value = body_str.encode()
    # Support `with urllib.request.urlopen(...) as resp:`
    mock_resp.__enter__ = MagicMock(return_value=mock_resp)
    mock_resp.__exit__ = MagicMock(return_value=False)
    return mock_resp


class TestCheckVllmMetrics:
    """check_vllm_metrics queries /metrics and parses Prometheus text."""

    def test_healthy_returns_healthy_true(self):
        metrics_text = (
            "vllm:kv_cache_usage_perc 45.2\n"
            "vllm:num_requests_running 3\n"
            "vllm:num_requests_waiting 1\n"
            "vllm:time_to_first_second_seconds_sum 2.5\n"
        )
        mock_resp = _make_response_mock(metrics_text)
        with patch.object(urllib.request, 'urlopen', return_value=mock_resp):
            result = check_vllm_metrics(port=9070)

        assert result.healthy is True
        assert result.engine == "vllm"
        assert result.metrics["kv_cache_usage"] == "45.2"
        assert result.metrics["running_requests"] == "3"
        assert result.metrics["waiting_requests"] == "1"
        assert result.metrics["ttf_seconds"] == "2.5"

    def test_unreachable_returns_healthy_false(self):
        with patch.object(urllib.request, 'urlopen', side_effect=Exception("Connection refused")):
            result = check_vllm_metrics(port=9070)

        assert result.healthy is False
        assert result.engine == "vllm"
        assert result.metrics == {}
        assert "unreachable" in result.details

    def test_no_running_requests_healthy(self):
        """When endpoint responds (even if running requests absent), it's healthy."""
        # The health check uses `running is not None` to determine health.
        # If num_requests_running metric is present but zero, it's healthy.
        mock_resp = _make_response_mock("vllm:kv_cache_usage_perc 0\nvllm:num_requests_running 0\n")
        with patch.object(urllib.request, 'urlopen', return_value=mock_resp):
            result = check_vllm_metrics(port=9070)
        assert result.healthy is True


class TestCheckLlamaServer:
    """check_llama_server queries /v1/models."""

    def test_healthy(self):
        models_text = '{"data":[{"id":"model.gguf","owned_by":"llamacpp"}]}'
        mock_resp = _make_response_mock(models_text)
        with patch.object(urllib.request, 'urlopen', return_value=mock_resp):
            result = check_llama_server(port=8080)

        assert result.healthy is True
        assert result.engine == "llama-server"
        assert result.metrics["model_count"] == 1
        assert "model.gguf" in result.metrics["models"]

    def test_empty_models(self):
        models_text = '{"data":[]}'
        mock_resp = _make_response_mock(models_text)
        with patch.object(urllib.request, 'urlopen', return_value=mock_resp):
            result = check_llama_server(port=8080)
        assert result.healthy is False

    def test_unreachable(self):
        with patch.object(urllib.request, 'urlopen', side_effect=Exception("Connection refused")):
            result = check_llama_server(port=8080)
        assert result.healthy is False
        assert result.metrics == {}


class TestCheckVllmHealth:
    """check_vllm_health — same as check_vllm_metrics."""

    def test_healthy(self):
        metrics_text = "vllm:kv_cache_usage_perc 10\nvllm:num_requests_running 0\n"
        mock_resp = _make_response_mock(metrics_text)
        with patch.object(urllib.request, 'urlopen', return_value=mock_resp):
            result = check_vllm_health(port=9070)
        assert result.healthy is True
        assert result.engine == "vllm"

    def test_unreachable(self):
        with patch.object(urllib.request, 'urlopen', side_effect=Exception("refused")):
            result = check_vllm_health(port=9070)
        assert result.healthy is False


class TestCheckProxyHealth:
    """check_proxy_health queries proxy /v1/models or /health.

    Note: this function actually talks to the real backend on port 15721
    during tests. If the proxy is running, it will return healthy=True.
    """

    def test_returns_dict(self):
        result = check_proxy_health(15721)
        assert isinstance(result, dict)
        assert "healthy" in result

    def test_unreachable_returns_healthy_false(self):
        with patch.object(urllib.request, 'urlopen', side_effect=Exception("Connection refused")):
            result = check_proxy_health(15721)
        assert result["healthy"] is False


class TestHealthResult:
    """HealthResult is a dataclass, can be converted to dict."""

    def test_dataclass_fields(self):
        result = HealthResult(
            healthy=True,
            engine="vllm",
            metrics={"kv": "10"},
            details="ok",
        )
        d = asdict(result)
        assert d["healthy"] is True
        assert d["engine"] == "vllm"
        assert d["metrics"] == {"kv": "10"}

    def test_healthy_false(self):
        result = HealthResult(healthy=False, engine="vllm", metrics={}, details="bad")
        assert result.healthy is False


class TestPrintHealthResult:
    """print_health_result outputs formatted text."""

    def test_healthy_output(self, capsys):
        result = HealthResult(healthy=True, engine="vllm", metrics={"kv": "10"}, details="ok")
        print_health_result(result)
        captured = capsys.readouterr()
        assert "✓" in captured.out
        assert "vllm" in captured.out

    def test_unhealthy_output(self, capsys):
        result = HealthResult(healthy=False, engine="vllm", metrics={}, details="bad")
        print_health_result(result)
        captured = capsys.readouterr()
        assert "✗" in captured.out


class TestRunAllChecks:
    """run_all_checks loads a profile and runs all health checks."""

    def test_run_all_checks_invalid_profile(self, tmp_dir):
        """Invalid profile name → SystemExit."""
        with pytest.raises(SystemExit):
            run_all_checks("nonexistent-profile")
