#!/usr/bin/env python3
"""通用健康检查模块 - 支持 vLLM metrics 和 llama-server 端口响应两种模式"""

import json
import urllib.request
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional


@dataclass
class HealthResult:
    healthy: bool
    engine: str  # "vllm" | "llama-server"
    metrics: dict
    details: str


def check_basalt(port: int = 9070, timeout: int = 5) -> HealthResult:
    """Basalt starts HTTP before the model is loaded."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as resp:
            data = json.load(resp)
        loaded = (data.get("service") == "basalt" and data.get("status") == "ok"
                  and data.get("loaded") is True and not data.get("loading"))
        detail = "loaded" if loaded else "not ready"
        return HealthResult(loaded, "basalt", data, f"Basalt :{port} {detail}")
    except (OSError, ValueError) as exc:
        return HealthResult(False, "basalt", {}, f"Basalt :{port} unreachable: {exc}")


def check_vllm_metrics(port: int = 9070, timeout: int = 5) -> HealthResult:
    """通过 /metrics 端点验证 vLLM 健康状态"""
    url = f"http://localhost:{port}/metrics"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            metrics_text = resp.read().decode("utf-8")

        # Parse key metrics
        kv_usage = _extract_metric(metrics_text, "vllm:kv_cache_usage_perc")
        running = _extract_metric(metrics_text, "vllm:num_requests_running")
        waiting = _extract_metric(metrics_text, "vllm:num_requests_waiting")
        gen_time = _extract_metric(metrics_text, "vllm:time_to_first_second_seconds_sum")

        healthy = running is not None  # Can reach endpoint at least
        metrics = {
            "kv_cache_usage": kv_usage,
            "running_requests": running,
            "waiting_requests": waiting,
            "ttf_seconds": gen_time,
        }
        details = f"vLLM healthy (port {port}): KV={kv_usage}, running={running}, waiting={waiting}"
        return HealthResult(healthy=healthy, engine="vllm", metrics=metrics, details=details)
    except Exception as e:
        return HealthResult(healthy=False, engine="vllm", metrics={}, details=f"vLLM unreachable: {e}")


# Alias: auto-detect engine and health-check it (replaces hard-coded paths)
def check_backend(port: int = 9070, timeout: int = 5) -> HealthResult:
    """Auto-detect engine type and health-check accordingly."""
    from core.backend_detect import detect
    info = detect(port, timeout)
    if info.engine == "basalt":
        return check_basalt(port, timeout)
    # Probe the right endpoint based on detected engine
    url = None
    try:
        if info.has_metrics:
            url = f"http://localhost:{port}/metrics"
        elif info.supports_openai_api:
            url = f"http://localhost:{port}/v1/models"
        else:
            url = f"http://localhost:{port}/health"
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return HealthResult(healthy=True, engine=info.engine, metrics={"model": info.model, "api_base": info.api_base}, details=f"{info.engine} healthy on port {port}, model={info.model}")
    except Exception as e:
        return HealthResult(healthy=False, engine=info.engine or "unknown", metrics={"model": info.model}, details=f"{info.engine or 'unknown'} port {port} unhealthy: {e}")


def check_llama_server(port: int = 9070, timeout: int = 5) -> HealthResult:
    """通过 /v1/models 端点验证 llama-server 健康状态"""
    url = f"http://localhost:{port}/v1/models"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        model_count = len(data.get("data", []))
        models = [m.get("id", "?") for m in data.get("data", [])]
        healthy = model_count > 0
        metrics = {
            "model_count": model_count,
            "models": models,
        }
        details = f"llama-server healthy (port {port}): {model_count} model(s): {', '.join(models)}"
        return HealthResult(healthy=healthy, engine="llama-server", metrics=metrics, details=details)
    except Exception as e:
        return HealthResult(healthy=False, engine="llama-server", metrics={}, details=f"llama-server unreachable: {e}")


def check_vllm_health(port: int = 9070, timeout: int = 5) -> HealthResult:
    """尝试通过 vLLM metrics 端点检查健康"""
    url = f"http://localhost:{port}/metrics"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            metrics_text = resp.read().decode("utf-8")

        kv = _extract_metric(metrics_text, "vllm:kv_cache_usage_perc")
        running = _extract_metric(metrics_text, "vllm:num_requests_running")
        waiting = _extract_metric(metrics_text, "vllm:num_requests_waiting")

        healthy = running is not None
        metrics = {"kv_cache_usage": kv, "running": running, "waiting": waiting}
        details = f"vLLM healthy (port {port}): KV={kv}, running={running}, waiting={waiting}"
        return HealthResult(healthy=healthy, engine="vllm", metrics=metrics, details=details)
    except Exception as e:
        return HealthResult(healthy=False, engine="vllm", metrics={}, details=f"vLLM unreachable: {e}")


def check_llama_server(port: int = 9070, timeout: int = 5) -> HealthResult:
    """尝试通过 /v1/models 端点验证 llama-server 健康"""
    url = f"http://localhost:{port}/v1/models"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        models = [m.get("id", "?") for m in data.get("data", [])]
        healthy = len(models) > 0
        metrics = {"model_count": len(models), "models": models}
        details = f"llama-server healthy (port {port}): {models}"
        return HealthResult(healthy=healthy, engine="llama-server", metrics=metrics, details=details)
    except Exception as e:
        return HealthResult(healthy=False, engine="llama-server", metrics={}, details=f"llama-server unreachable: {e}")


def check_proxy_health(port: int = 15721, timeout: int = 5) -> dict:
    """检查代理层健康状态（cc-switch 或 LiteLLM）"""
    # Try with auth header first (LiteLLM), then without (cc-switch)
    for headers in [
        {"Authorization": "Bearer sk-litellm-proxy"},
        {},  # No auth fallback for cc-switch
    ]:
        try:
            req = urllib.request.Request(f"http://localhost:{port}/v1/models", method="GET")
            for k, v in headers.items():
                req.add_header(k, v)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return {
                "healthy": True,
                "port": port,
                "models": [m.get("id", "?") for m in data.get("data", [])],
            }
        except Exception:
            continue
    return {"healthy": False, "port": port, "error": "all auth attempts failed"}


def _extract_metric(metrics_text: str, metric_name: str) -> Optional[str]:
    """从 vLLM metrics 文本中提取指标值"""
    for line in metrics_text.split("\n"):
        if line.startswith(metric_name) and not line.startswith("#"):
            parts = line.strip().split()
            if len(parts) >= 2:
                return parts[1]
    return None


def print_health_result(result: HealthResult) -> None:
    """格式化输出健康检查结果"""
    status = "✓" if result.healthy else "✗"
    print(f"[{status}] {result.engine}: {result.details}")
    if result.metrics:
        for k, v in result.metrics.items():
            print(f"       {k}: {v}")


def run_all_checks(profile: str) -> list[HealthResult]:
    """根据 profile 运行所有健康检查"""
    from profiles.loader import load_profile

    config = load_profile(profile)
    results = []

    # 推理引擎检查
    engine = config.get("engine", "vllm")
    port = config.get("port", 9070)

    if engine == "vllm":
        results.append(check_vllm_metrics(port))
    elif engine == "basalt":
        results.append(check_basalt(port))
    elif engine == "llama-server":
        results.append(check_llama_server(port))

    # 代理层检查（如果有）
    proxy_port = config.get("proxy_port")
    if proxy_port:
        proxy_result = check_proxy_health(proxy_port)
        status = "✓" if proxy_result["healthy"] else "✗"
        print(f"[{status}] Proxy (port {proxy_port}): {proxy_result.get('error', 'ok')}")
        results.append(HealthResult(
            healthy=proxy_result["healthy"],
            engine="proxy",
            metrics=proxy_result,
            details=f"Proxy (port {proxy_port}): {proxy_result.get('error', 'ok')}",
        ))

    return results


if __name__ == "__main__":
    import sys
    profile = sys.argv[1] if len(sys.argv) > 1 else "vllm-prod"
    results = run_all_checks(profile)
    for r in results:
        print_health_result(r)
    sys.exit(0 if all(r.healthy for r in results) else 1)
