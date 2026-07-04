"""Seam 10: backend_detect.detect() — probe port → BackendInfo."""
import sys
import os
import json
from unittest.mock import patch, MagicMock

import pytest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core.backend_detect import detect, BackendInfo, detect_all, print_detection_results


def _make_http_response(status_code=200, body=""):
    """Create a mock HTTPResponse."""
    resp = MagicMock()
    resp.read.return_value = body.encode()
    resp.status = status_code
    return resp


def _mock_http_get_side_effect(url, timeout=5):
    """Helper for patching urllib.request.urlopen."""
    return None


class TestDetect:
    """detect() probes port and returns BackendInfo."""

    def test_vllm_metrics_path_returns_vllm_engine(self, monkeypatch):
        """When /metrics contains vllm:kv_cache_usage_perc, engine=vllm."""
        metrics_body = (
            "# HELP vllm:kv_cache_usage_perc KV cache usage\n"
            "# TYPE vllm:kv_cache_usage_perc gauge\n"
            "vllm:kv_cache_usage_perc 45.2\n"
            "vllm:num_requests_running 3\n"
        )
        models_body = json.dumps({
            "data": [{"id": "my-model", "owned_by": "vllm"}]
        })

        def fake_get(url, timeout=5):
            if "metrics" in url:
                return metrics_body
            elif "models" in url:
                return models_body
            return None

        monkeypatch.setattr("core.backend_detect._http_get", fake_get)
        info = detect(port=9070)

        assert info.engine == "vllm"
        assert info.model == "my-model"
        assert info.supports_openai_api is True
        assert info.has_metrics is True
        assert info.api_base == "http://localhost:9070/v1"

    def test_vllm_metrics_without_models_endpoint(self, monkeypatch):
        """Metrics present but /v1/models fails — still vllm, model=None."""
        metrics_body = "vllm:kv_cache_usage_perc 10.0\n"

        def fake_get(url, timeout=5):
            if "metrics" in url:
                return metrics_body
            return None

        monkeypatch.setattr("core.backend_detect._http_get", fake_get)
        info = detect(port=9070)

        assert info.engine == "vllm"
        assert info.model is None
        assert info.has_metrics is True

    def test_v1_models_returns_llama_server(self, monkeypatch):
        """/v1/models with llamacpp owned_by → llama-server."""
        models_body = json.dumps({
            "data": [{"id": "model.gguf", "owned_by": "llamacpp"}]
        })

        def fake_get(url, timeout=5):
            if "metrics" in url:
                return None
            if "models" in url:
                return models_body
            return None

        monkeypatch.setattr("core.backend_detect._http_get", fake_get)
        info = detect(port=9070)

        assert info.engine == "llama-server"
        assert info.model == "model.gguf"
        assert info.supports_openai_api is True

    def test_v1_models_returns_vllm_openai(self, monkeypatch):
        """/v1/models with non-llamacpp owned_by → vllm-openai."""
        models_body = json.dumps({
            "data": [{"id": "my-model", "owned_by": "organization"}]
        })

        def fake_get(url, timeout=5):
            if "metrics" in url:
                return None
            if "models" in url:
                return models_body
            return None

        monkeypatch.setattr("core.backend_detect._http_get", fake_get)
        info = detect(port=9070)

        assert info.engine == "vllm-openai"
        assert info.model == "my-model"
        assert info.supports_openai_api is True

    def test_health_only_returns_unknown_engine(self, monkeypatch):
        """Only /health responds — engine stays 'unknown'."""
        health_body = json.dumps({"status": "ok"})

        def fake_get(url, timeout=5):
            if "metrics" in url:
                return None
            if "v1/models" in url:
                return None
            if "health" in url:
                return health_body
            return None

        monkeypatch.setattr("core.backend_detect._http_get", fake_get)
        info = detect(port=9070)

        assert info.engine == "unknown"
        assert info.model is None
        assert "health" in info.raw

    def test_all_endpoints_unreachable_returns_unknown(self, monkeypatch):
        """All checks fail — engine=unknown, no crash."""
        monkeypatch.setattr("core.backend_detect._http_get", lambda *a, **kw: None)
        info = detect(port=9999)

        assert info.engine == "unknown"
        assert info.model is None
        assert isinstance(info, BackendInfo)

    def test_model_name_ending_gguf(self, monkeypatch):
        """Model ID ending in .gguf → llama-server."""
        models_body = json.dumps({
            "data": [{"id": "some-model.gguf", "owned_by": "other"}]
        })

        def fake_get(url, timeout=5):
            if "models" in url:
                return models_body
            return None

        monkeypatch.setattr("core.backend_detect._http_get", fake_get)
        info = detect(port=9070)

        assert info.engine == "llama-server"
        assert info.model == "some-model.gguf"

    def test_ggerganov_owned_by(self, monkeypatch):
        """owned_by='ggerganov' → llama-server."""
        models_body = json.dumps({
            "data": [{"id": "gguf-model", "owned_by": "ggerganov"}]
        })

        def fake_get(url, timeout=5):
            if "models" in url:
                return models_body
            return None

        monkeypatch.setattr("core.backend_detect._http_get", fake_get)
        info = detect(port=9070)

        assert info.engine == "llama-server"

    def test_v1_models_empty_data_list(self, monkeypatch):
        """/v1/models returns empty data list — engine=unknown."""
        models_body = json.dumps({"data": []})

        def fake_get(url, timeout=5):
            if "models" in url:
                return models_body
            return None

        monkeypatch.setattr("core.backend_detect._http_get", fake_get)
        info = detect(port=9070)

        assert info.engine == "unknown"
        assert info.model is None


class TestExtractMetric:
    """_extract_metric parses a single metric line from Prometheus text."""

    @pytest.fixture(autouse=True)
    def _extract_metric(self):
        from core.backend_detect import _extract_metric as em
        return em

    def test_simple_metric(self, _extract_metric):
        text = "my_metric 42\nother 1"
        assert _extract_metric(text, "my_metric") == "42"

    def test_metric_not_found(self, _extract_metric):
        assert _extract_metric("foo 1", "bar") is None

    def test_metric_with_comment(self, _extract_metric):
        text = "# HELP my_metric help\nmy_metric 99\n"
        assert _extract_metric(text, "my_metric") == "99"

    def test_empty_text(self, _extract_metric):
        assert _extract_metric("", "foo") is None

    def test_metric_with_no_value(self, _extract_metric):
        text = "my_metric\n"
        assert _extract_metric(text, "my_metric") is None

    def test_metric_with_extra_labels(self, _extract_metric):
        text = 'my_metric{job="a"} 42\n'
        assert _extract_metric(text, 'my_metric{job="a"}') == "42"


class TestDetectAll:
    """detect_all() scans profiles dir and probes each port."""

    def test_detect_all_empty_dir(self, tmp_path, monkeypatch):
        """No profiles → empty list."""
        monkeypatch.setattr("core.backend_detect._http_get", lambda *a, **kw: None)
        results = detect_all(profiles_dir=str(tmp_path))
        assert results == []

    def test_detect_all_invalid_json(self, tmp_path, monkeypatch):
        """Corrupt JSON → skip, no crash."""
        (tmp_path / "bad.json").write_text("not json{{{")
        monkeypatch.setattr("core.backend_detect._http_get", lambda *a, **kw: None)
        results = detect_all(profiles_dir=str(tmp_path))
        assert results == []

    def test_detect_all_with_valid_profile(self, tmp_path, monkeypatch):
        """Valid profile JSON → one result per port."""
        (tmp_path / "test.json").write_text(json.dumps({
            "name": "test",
            "engine": "vllm",
            "port": 9070,
        }))

        monkeypatch.setattr("core.backend_detect._http_get", lambda *a, **kw: None)
        results = detect_all(profiles_dir=str(tmp_path))
        assert len(results) == 1
        assert results[0].port == 9070
        assert results[0].raw.get("profile") == "test"

    def test_detect_all_no_port_field(self, tmp_path, monkeypatch):
        """Profile without port → skipped."""
        (tmp_path / "nop.json").write_text(json.dumps({
            "name": "nop",
        }))
        monkeypatch.setattr("core.backend_detect._http_get", lambda *a, **kw: None)
        results = detect_all(profiles_dir=str(tmp_path))
        assert results == []

    def test_detect_all_skips_non_json(self, tmp_path, monkeypatch):
        """Non-.json files → skipped."""
        (tmp_path / "readme.md").write_text("hello")
        monkeypatch.setattr("core.backend_detect._http_get", lambda *a, **kw: None)
        results = detect_all(profiles_dir=str(tmp_path))
        assert results == []


class TestPrintDetectionResults:
    """print_detection_results() prints human-readable output."""

    def test_print_up(self, capsys):
        info = BackendInfo(port=9070, engine="vllm", model="my-model")
        print_detection_results([info])
        captured = capsys.readouterr()
        assert "[UP]" in captured.out

    def test_print_down(self, capsys):
        info = BackendInfo(port=9999, engine="unknown")
        print_detection_results([info])
        captured = capsys.readouterr()
        assert "[DOWN]" in captured.out
