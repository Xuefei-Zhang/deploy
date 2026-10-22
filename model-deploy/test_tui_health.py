#!/usr/bin/env python3
"""Unit tests for deploy-tui.py health check functions.

Tests:
- check_http_health(): basic HTTP endpoint check
- wait_for_health(): polling health check with timeout (the new fix)
- check_litellm_health(): LiteLLM proxy health check
- check_vllm_health(): vLLM backend health check
- gather_topology(): full topology aggregation

Run: python3 -m pytest model-deploy/test_tui_health.py -v
"""

import json
import time
import importlib.util
import sys
import os
from unittest.mock import patch, MagicMock
from pathlib import Path

import pytest


# ── Mock helpers ──

def _make_mock_response(body_bytes):
    """Create a mock HTTPResponse that works as context manager."""
    mock_resp = MagicMock()
    mock_resp.read.return_value = body_bytes
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = False
    return mock_resp


def _urlopen_router(handlers):
    """Fake urlopen that dispatches on the URL instead of call order.

    The older tests queued responses positionally (side_effect=[a, b, c]),
    which silently encoded *the order in which gather_topology() happened to
    probe*. When the backend probe was de-duplicated (2026-10-22: the backend
    is now checked once and its result handed to the proxy check) those tests
    broke even though behaviour was identical. Dispatch by URL: assert what
    the code asks for, not when it asks.
    """
    def _urlopen(req, *args, **kwargs):
        url = getattr(req, "full_url", str(req))
        for needle, response in handlers.items():
            if needle in url:
                if isinstance(response, Exception):
                    raise response
                return response
        raise Exception(f"unexpected urlopen: {url}")
    return _urlopen


# ── Load deploy-tui.py (has a dash, so use importlib) ──

TUI_PATH = str(Path(__file__).parent / "deploy-tui.py")


@pytest.fixture(scope="module")
def tui():
    """Load deploy-tui.py as a module via importlib."""
    spec = importlib.util.spec_from_file_location("deploy_tui_test", TUI_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ==============================================================================
# Tests: check_http_health
# ==============================================================================


class TestCheckHttpHealth:
    """check_http_health — basic HTTP endpoint health check."""

    def test_success_returns_true_with_data(self, tui):
        """200 response returns (True, data, None)."""
        mock_resp = _make_mock_response(b'{"healthy_count": 3, "unhealthy_count": 0}')
        with patch.object(tui.urllib.request, 'urlopen', return_value=mock_resp):
            ok, data, err = tui.check_http_health("http://localhost:15721/health", timeout=3)

        assert ok is True
        assert data == {"healthy_count": 3, "unhealthy_count": 0}
        assert err is None

    def test_auth_header_passed(self, tui):
        """Headers like Authorization should be added to request."""
        mock_resp = _make_mock_response(b'{"ok": true}')
        mock_urlopen = MagicMock(return_value=mock_resp)

        with patch.object(tui.urllib.request, 'urlopen', mock_urlopen):
            ok, data, err = tui.check_http_health(
                "http://localhost:15721/health",
                timeout=3,
                headers={"Authorization": "Bearer sk-litellm-proxy"}
            )

        assert ok is True
        args, kwargs = mock_urlopen.call_args
        req = args[0]
        assert req.get_header("Authorization") == "Bearer sk-litellm-proxy"

    def test_connection_refused_returns_false(self, tui):
        """Connection refused returns (False, None, error)."""
        with patch.object(tui.urllib.request, 'urlopen',
                          side_effect=Exception("Connection refused")):
            ok, data, err = tui.check_http_health("http://localhost:15721/health", timeout=1)

        assert ok is False
        assert data is None
        assert err is not None

    def test_timeout_returns_false(self, tui):
        """Request timeout returns (False, None, error)."""
        with patch.object(tui.urllib.request, 'urlopen',
                          side_effect=Exception("timed out")):
            ok, data, err = tui.check_http_health("http://localhost:15721/health", timeout=1)

        assert ok is False
        assert data is None
        assert "timed out" in (err or "").lower()

    def test_non_json_response(self, tui):
        """Non-JSON body causes json.loads to fail, returns (False, None, error)."""
        mock_resp = _make_mock_response(b"OK")
        with patch.object(tui.urllib.request, 'urlopen', return_value=mock_resp):
            ok, data, err = tui.check_http_health("http://localhost:9070/health", timeout=3)

        assert ok is False
        assert err is not None


# ==============================================================================
# Tests: wait_for_health (the new polling function)
# ==============================================================================


class TestWaitForHealth:
    """wait_for_health — polling health check with timeout."""

    def test_first_attempt_succeeds(self, tui):
        """Endpoint responds immediately, returns True on first attempt."""
        mock_resp = _make_mock_response(b'{"ok": true}')
        with patch.object(tui.urllib.request, 'urlopen', return_value=mock_resp) as mock_urlopen:
            t0 = time.time()
            ok, data, err = tui.wait_for_health(
                "http://localhost:15721/health",
                max_wait=5, interval=1
            )
            duration = time.time() - t0

        assert ok is True
        assert duration < 2
        assert mock_urlopen.call_count == 1

    def test_retries_until_success(self, tui):
        """First 2 attempts fail, 3rd succeeds, returns after 3rd call."""
        mock_resp = _make_mock_response(b'{"healthy_count": 3}')

        call_count = [0]

        def side_effect(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] < 3:
                raise Exception("not ready")
            return mock_resp

        with patch.object(tui.urllib.request, 'urlopen', side_effect=side_effect):
            t0 = time.time()
            ok, data, err = tui.wait_for_health(
                "http://localhost:15721/health",
                max_wait=5, interval=0.1
            )
            duration = time.time() - t0

        assert ok is True
        assert call_count[0] == 3
        assert duration < 2

    def test_timeout_returns_false(self, tui):
        """Always fails, after max_wait returns False."""
        call_count = [0]

        def always_fail(*args, **kwargs):
            call_count[0] += 1
            raise Exception("Connection refused")

        with patch.object(tui.urllib.request, 'urlopen', side_effect=always_fail):
            t0 = time.time()
            ok, data, err = tui.wait_for_health(
                "http://localhost:15721/health",
                max_wait=2, interval=0.2
            )
            duration = time.time() - t0

        assert ok is False
        assert data is None
        assert "Not healthy" in (err or "")
        assert 1.5 <= duration <= 3.0

    def test_headers_passed_through(self, tui):
        """Headers from wait_for_health reach check_http_health then urlopen."""
        mock_resp = _make_mock_response(b'{"ok": true}')
        mock_urlopen = MagicMock(return_value=mock_resp)

        with patch.object(tui.urllib.request, 'urlopen', mock_urlopen):
            ok, data, err = tui.wait_for_health(
                "http://localhost:15721/health",
                headers={"Authorization": "Bearer sk-litellm-proxy"},
                max_wait=3, interval=1
            )

        assert ok is True
        args, kwargs = mock_urlopen.call_args
        req = args[0]
        assert req.get_header("Authorization") == "Bearer sk-litellm-proxy"

    def test_zero_max_wait_no_retry(self, tui):
        """max_wait=0 means no time to retry, returns False without calling urlopen."""
        mock_resp = _make_mock_response(b'{"ok": true}')
        with patch.object(tui.urllib.request, 'urlopen', return_value=mock_resp) as mock_urlopen:
            ok, data, err = tui.wait_for_health(
                "http://localhost:15721/health",
                max_wait=0, interval=1
            )
        assert ok is False
        assert "Not healthy after 0s" in (err or "")
        assert mock_urlopen.call_count == 0


# ==============================================================================
# Tests: check_litellm_health
# ==============================================================================


class TestCheckLitellmHealth:
    """check_litellm_health — LiteLLM proxy health check."""

    def test_healthy_response(self, tui):
        """/health returns healthy_count, ok=True, models populated."""
        router = _urlopen_router({
            "/health": _make_mock_response(b'{"healthy_count": 3, "unhealthy_count": 0}'),
            "/v1/models": _make_mock_response(b'{"data": [{"id": "Qwen3.6-27B-FP8"}]}'),
        })

        with patch.object(tui.urllib.request, 'urlopen', router):
            result = tui.check_litellm_health()

        assert result["ok"] is True
        assert result["routing_ok"] is True
        assert "Qwen3.6-27B-FP8" in result["models"]

    def test_connection_refused(self, tui):
        """/health fails, ok=False, error set."""
        with patch.object(tui.urllib.request, 'urlopen',
                          side_effect=Exception("Connection refused")):
            result = tui.check_litellm_health()

        assert result["ok"] is False
        assert result["error"] is not None
        assert result["models"] == []
        assert result["routing_ok"] is False

    def test_empty_models_list(self, tui):
        """/health OK but /v1/models empty, models=[]."""
        router = _urlopen_router({
            "/health": _make_mock_response(b'{"healthy_count": 3, "unhealthy_count": 0}'),
            "/v1/models": _make_mock_response(b'{"data": []}'),
        })

        with patch.object(tui.urllib.request, 'urlopen', router):
            result = tui.check_litellm_health()

        assert result["ok"] is True
        assert result["models"] == []

    def test_health_returns_unhealthy_count(self, tui):
        """/health has unhealthy_count > 0, detail shows upstream counts."""
        router = _urlopen_router({
            "/health": _make_mock_response(b'{"healthy_count": 2, "unhealthy_count": 1}'),
            "/v1/models": _make_mock_response(b'{"data": [{"id": "model-1"}]}'),
        })

        with patch.object(tui.urllib.request, 'urlopen', router):
            result = tui.check_litellm_health()

        assert result["ok"] is True
        assert "upstream 2up/1down" in result["detail"] or "upstream 2" in result["detail"]


# ==============================================================================
# Tests: check_vllm_health
# ==============================================================================


class TestCheckVllmHealth:
    """check_vllm_health — vLLM backend health check."""

    def test_healthy_response(self, tui):
        """/v1/models with data, ok=True, model detail set."""
        mock_resp = _make_mock_response(b'{"data": [{"id": "Qwen3.6-27B-FP8", "object": "model"}]}')
        with patch.object(tui.urllib.request, 'urlopen', return_value=mock_resp):
            result = tui.check_vllm_health()

        assert result["ok"] is True
        assert "Qwen3.6-27B-FP8" in result["models"]
        assert "vLLM serving" in result["detail"]

    def test_connection_refused(self, tui):
        """/v1/models fails, ok=False, error set."""
        with patch.object(tui.urllib.request, 'urlopen',
                          side_effect=Exception("Connection refused")):
            result = tui.check_vllm_health()

        assert result["ok"] is False
        assert result["error"] is not None


# ==============================================================================
# Tests: gather_topology
# ==============================================================================


class TestGatherTopology:
    """gather_topology — full topology aggregation."""

    def test_all_healthy_chain_ok(self, tui):
        """All components healthy, chain_ok=True."""
        router = _urlopen_router({
            "/health": _make_mock_response(b'{"healthy_count": 3, "unhealthy_count": 0}'),
            "/v1/models": _make_mock_response(b'{"data": [{"id": "Qwen3.6-27B-FP8"}]}'),
        })

        with patch.object(tui.urllib.request, 'urlopen', router):
            topology = tui.gather_topology()

        assert topology["litellm"]["ok"] is True
        assert topology["vllm"]["ok"] is True
        assert topology["chain_ok"] is True
        assert "Deprecated" in topology["cc_switch"]["error"]

    def test_litellm_down_chain_broken(self, tui):
        """LiteLLM down, chain_ok=False."""
        router = _urlopen_router({
            # proxy down, backend still up: the chain is broken at the proxy
            "15721": Exception("Connection refused"),
            "/v1/models": _make_mock_response(b'{"data": [{"id": "Qwen3.6-27B-FP8"}]}'),
        })

        with patch.object(tui.urllib.request, 'urlopen', router):
            topology = tui.gather_topology()

        assert topology["litellm"]["ok"] is False
        assert topology["vllm"]["ok"] is True
        assert topology["chain_ok"] is False

    def test_vllm_down_chain_broken(self, tui):
        """vLLM down, chain_ok=False."""
        # 后端在 9070，代理在 15721：按端口分派，不依赖探测顺序
        def router(req, *a, **k):
            url = getattr(req, "full_url", str(req))
            if ":9070" in url:
                raise Exception("Connection refused")
            if "/health" in url:
                return _make_mock_response(b'{"healthy_count": 3, "unhealthy_count": 0}')
            return _make_mock_response(b'{"data": [{"id": "Qwen3.6-27B-FP8"}]}')

        with patch.object(tui.urllib.request, 'urlopen', router):
            topology = tui.gather_topology()

        assert topology["litellm"]["ok"] is True
        assert topology["vllm"]["ok"] is False
        assert topology["chain_ok"] is False

    def test_agents_checked(self, tui):
        """Topology reports every agent in AGENTS (count follows the config)."""
        with patch.object(tui.urllib.request, 'urlopen',
                          side_effect=Exception("not needed")):
            topology = tui.gather_topology()

        assert len(topology["agents"]) == len(tui.AGENTS)
        assert all("name" in a for a in topology["agents"])


# ==============================================================================
# Integration tests: end-to-end health check with real proxy
# ==============================================================================


@pytest.mark.skipif(
    not os.environ.get("DEPLOY_E2E_TEST"),
    reason="Set DEPLOY_E2E_TEST=1 to run end-to-end tests against real services"
)
class TestIntegration:
    """End-to-end tests against the actual running services.

    Requires LiteLLM proxy on port 15721 and vLLM on port 9070.
    Run with: DEPLOY_E2E_TEST=1 python3 -m pytest model-deploy/test_tui_health.py -v
    """

    def test_proxy_health_reachable(self, tui):
        ok, data, err = tui.check_http_health(
            "http://localhost:15721/health",
            timeout=5,
            headers={"Authorization": "Bearer sk-litellm-proxy"}
        )
        assert ok, f"Proxy /health unreachable: {err}"
        assert data is not None

    def test_proxy_models_reachable(self, tui):
        ok, data, err = tui.check_http_health(
            "http://localhost:15721/v1/models",
            timeout=5,
            headers={"Authorization": "Bearer sk-litellm-proxy"}
        )
        assert ok, f"Proxy /v1/models unreachable: {err}"
        assert data is not None
        assert len(data.get("data", [])) > 0

    def test_vllm_models_reachable(self, tui):
        ok, data, err = tui.check_http_health("http://localhost:9070/v1/models", timeout=5)
        assert ok, f"vLLM /v1/models unreachable: {err}"
        assert data is not None
        assert len(data.get("data", [])) > 0

    def test_litellm_health_function(self, tui):
        result = tui.check_litellm_health()
        assert result["ok"], f"LiteLLM health check failed: {result.get('error')}"
        assert len(result["models"]) > 0

    def test_vllm_health_function(self, tui):
        result = tui.check_vllm_health()
        assert result["ok"], f"vLLM health check failed: {result.get('error')}"
        assert len(result["models"]) > 0

    def test_wait_for_health_against_real_proxy(self, tui):
        ok, data, err = tui.wait_for_health(
            "http://localhost:15721/health",
            headers={"Authorization": "Bearer sk-litellm-proxy"},
            max_wait=5, interval=1
        )
        assert ok, f"Proxy health polling failed: {err}"

    def test_topology_chain_ok(self, tui):
        topology = tui.gather_topology()
        assert topology.get("chain_ok", False), (
            f"Chain degraded: litellm={topology['litellm']['ok']}, "
            f"vllm={topology['vllm']['ok']}"
        )


# ==============================================================================
# Tests: 加载中 (loading) 不是 degraded —— 2026-10-20 误报回归
# ==============================================================================


class TestLoadingVsDegraded:
    """生产刚起来时 /v1/models 还没响应，TUI 曾亮黄色 [!]（degraded），
    用户以为部署失败。判据改为「进程年龄 < LOADING_GRACE ⇒ loading」。"""

    def test_process_age_of_self_is_small(self, tui):
        age = tui.process_age_seconds(os.getpid())
        assert age is not None and 0 <= age < 60

    def test_process_age_invalid_pid_is_none(self, tui):
        assert tui.process_age_seconds(":9070") is None
        assert tui.process_age_seconds("999999999") is None

    def test_young_unhealthy_profile_is_loading(self, tui, monkeypatch):
        monkeypatch.setattr(tui, "process_running", lambda pat: str(os.getpid()))
        monkeypatch.setattr(tui, "check_http_health",
                            lambda *a, **k: (False, None, "Connection refused"))
        profiles = {"fake-chain": {"pgrep_pattern": "x", "port": 9070}}
        st = tui.refresh_status(profiles, {})["fake-chain"]
        assert st["running"] is True
        assert st["healthy"] is False
        assert st.get("loading") is True, "刚起的进程应判 loading，不是 degraded"
        assert st["error"].startswith("loading")

    def test_old_unhealthy_profile_is_degraded(self, tui, monkeypatch):
        monkeypatch.setattr(tui, "process_running", lambda pat: str(os.getpid()))
        monkeypatch.setattr(tui, "process_age_seconds", lambda pid: tui.LOADING_GRACE + 60)
        monkeypatch.setattr(tui, "check_http_health",
                            lambda *a, **k: (False, None, "Connection refused"))
        profiles = {"fake-chain": {"pgrep_pattern": "x", "port": 9070}}
        st = tui.refresh_status(profiles, {})["fake-chain"]
        assert st["healthy"] is False
        assert not st.get("loading"), "超过就绪门仍不可用 = 真 degraded"
