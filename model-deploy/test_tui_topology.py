"""Unit tests for tui_topology — the proxy-chain health logic.

These are the regression tests for the "all-green but broken" class documented
in AGENTS.md: /health returning 200 does NOT mean routing works. The checks
here assert END-TO-END routing (a backend model must be registered with the
proxy) and the REAL running model (the vLLM `root` field), not just liveness.

No live proxy / GPU / TTY needed: check_http_health is monkeypatched with a URL
dispatcher, and process_running is stubbed so no /proc scan happens.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tui_topology as tt

VLLM_MODELS_URL = f"http://localhost:{tt.VLLM_PORT}/v1/models"
LITELLM_HEALTH_URL = f"http://localhost:{tt.LITELLM_PORT}/health"
LITELLM_MODELS_URL = f"http://localhost:{tt.LITELLM_PORT}/v1/models"


def _dispatcher(vllm_models, litellm_models, litellm_healthy=(2, 0)):
    """Build a check_http_health(url, ...) stand-in returning canned payloads."""
    def fake(url, timeout=3, headers=None):
        if url == VLLM_MODELS_URL:
            return True, {"data": vllm_models}, None
        if url == LITELLM_HEALTH_URL:
            return True, {"healthy_count": litellm_healthy[0],
                          "unhealthy_count": litellm_healthy[1]}, None
        if url == LITELLM_MODELS_URL:
            return True, {"data": litellm_models}, None
        return False, None, f"unexpected url {url}"
    return fake


def _stub_process(monkeypatch):
    monkeypatch.setattr(tt, "process_running", lambda pat, **kw: None)


# ── check_vllm_health: real-model extraction ─────────────────────────

def test_vllm_real_model_from_root(monkeypatch):
    _stub_process(monkeypatch)
    # alias is fixed (Qwen3.6-27B-FP8); root is the ACTUAL on-disk model
    monkeypatch.setattr(tt, "check_http_health",
                        _dispatcher([{"id": "Qwen3.6-27B-FP8",
                                      "root": "/home/xuefeiz2/models/Qwen3.8-27B-FP8"}], []))
    r = tt.check_vllm_health()
    assert r["ok"] is True
    assert r["models"] == ["Qwen3.6-27B-FP8"]          # alias kept
    assert r["real_model"] == "Qwen3.8-27B-FP8"         # true model surfaced
    assert "Qwen3.8-27B-FP8" in r["detail"]
    assert "alias" in r["detail"]


def test_vllm_alias_equals_real(monkeypatch):
    _stub_process(monkeypatch)
    monkeypatch.setattr(tt, "check_http_health",
                        _dispatcher([{"id": "Qwen3.6-27B-FP8",
                                      "root": "/home/xuefeiz2/models/Qwen3.6-27B-FP8"}], []))
    r = tt.check_vllm_health()
    assert r["real_model"] == "Qwen3.6-27B-FP8"
    assert "alias" not in r["detail"]  # no alias annotation when they match


def test_vllm_down_reports_error(monkeypatch):
    _stub_process(monkeypatch)
    def down(url, timeout=3, headers=None):
        return False, None, "Connection refused"
    monkeypatch.setattr(tt, "check_http_health", down)
    r = tt.check_vllm_health()
    assert r["ok"] is False
    assert "Connection refused" in r["error"]


# ── check_litellm_health: the routing sanity check ───────────────────

def test_routing_ok_when_backend_model_registered(monkeypatch):
    _stub_process(monkeypatch)
    vllm = [{"id": "Qwen3.6-27B-FP8", "root": "/home/xuefeiz2/models/Qwen3.8-27B-FP8"}]
    proxy = [{"id": "anthropic/Qwen3.6-27B-FP8"}, {"id": "claude-*"}, {"id": "*"}]
    monkeypatch.setattr(tt, "check_http_health", _dispatcher(vllm, proxy))
    r = tt.check_litellm_health()
    assert r["ok"] is True
    assert r["models"] == ["anthropic/Qwen3.6-27B-FP8", "claude-*", "*"]
    assert r["routing_ok"] is True, "backend model Qwen3.6-27B-FP8 is in proxy list"


def test_routing_broken_when_proxy_serves_wrong_model(monkeypatch):
    """The AGENTS.md regression: proxy is 'up' (health 200, models 200) but its
    only model is the WRONG one (Qwen3.5-9B) — routing must be flagged broken."""
    _stub_process(monkeypatch)
    vllm = [{"id": "Qwen3.6-27B-FP8", "root": "/home/xuefeiz2/models/Qwen3.8-27B-FP8"}]
    proxy = [{"id": "anthropic/Qwen3.5-9B"}]   # stale proxy, wrong model
    monkeypatch.setattr(tt, "check_http_health", _dispatcher(vllm, proxy))
    r = tt.check_litellm_health()
    assert r["ok"] is True, "process is alive (health 200)"
    assert r["routing_ok"] is False, "but routing is broken — wrong model"


def test_routing_broken_when_proxy_has_no_models(monkeypatch):
    _stub_process(monkeypatch)
    vllm = [{"id": "Qwen3.6-27B-FP8", "root": "/home/xuefeiz2/models/Qwen3.8-27B-FP8"}]
    proxy = []  # proxy up but registered nothing
    monkeypatch.setattr(tt, "check_http_health", _dispatcher(vllm, proxy))
    r = tt.check_litellm_health()
    assert r["ok"] is True
    assert r["routing_ok"] is False
    assert "no models" in r["error"]


# ── gather_topology: chain_ok is the AND of liveness AND routing ─────

def test_chain_ok_when_all_good(monkeypatch):
    _stub_process(monkeypatch)
    monkeypatch.setattr(tt, "AGENTS", [])  # hermetic: skip real agent /proc scan
    vllm = [{"id": "Qwen3.6-27B-FP8", "root": "/home/xuefeiz2/models/Qwen3.8-27B-FP8"}]
    proxy = [{"id": "anthropic/Qwen3.6-27B-FP8"}]
    monkeypatch.setattr(tt, "check_http_health", _dispatcher(vllm, proxy))
    t = tt.gather_topology()
    assert t["chain_ok"] is True
    assert t["litellm"]["ok"] and t["vllm"]["ok"] and t["litellm"]["routing_ok"]


def test_chain_not_ok_when_routing_broken_despite_green(monkeypatch):
    """'All green but broken': litellm health OK + vllm OK, but routing serves
    the wrong model. chain_ok MUST be False — this is the whole point of the
    routing sanity check."""
    _stub_process(monkeypatch)
    monkeypatch.setattr(tt, "AGENTS", [])
    vllm = [{"id": "Qwen3.6-27B-FP8", "root": "/home/xuefeiz2/models/Qwen3.8-27B-FP8"}]
    proxy = [{"id": "anthropic/Qwen3.5-9B"}]  # wrong model
    monkeypatch.setattr(tt, "check_http_health", _dispatcher(vllm, proxy))
    t = tt.gather_topology()
    # both processes are up...
    assert t["litellm"]["ok"] is True
    assert t["vllm"]["ok"] is True
    # ...but the chain is NOT ok because routing is broken
    assert t["chain_ok"] is False


def test_chain_not_ok_when_vllm_down(monkeypatch):
    _stub_process(monkeypatch)
    monkeypatch.setattr(tt, "AGENTS", [])
    def partial(url, timeout=3, headers=None):
        if url == VLLM_MODELS_URL:
            return False, None, "down"
        if url == LITELLM_HEALTH_URL:
            return True, {"healthy_count": 1, "unhealthy_count": 1}, None
        if url == LITELLM_MODELS_URL:
            return True, {"data": []}, None
        return False, None, "?"
    monkeypatch.setattr(tt, "check_http_health", partial)
    t = tt.gather_topology()
    assert t["chain_ok"] is False
    assert t["vllm"]["ok"] is False
