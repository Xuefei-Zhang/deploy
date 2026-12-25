#!/usr/bin/env python3
"""Auto-detect the inference engine running on a given port.

Returns a structured dict with engine type, model info, and API capabilities.
This is the single source of truth — nothing hard-codes engine names.
"""

import json
import os
import sys
import urllib.request
from dataclasses import dataclass, field, asdict
from typing import Optional


@dataclass
class BackendInfo:
    port: int
    engine: str = "unknown"  # "vllm" | "llama-server" | "vllm-openai" | "unknown"
    model: Optional[str] = None
    api_base: str = ""
    supports_openai_api: bool = False
    supports_anthropic_api: bool = False
    has_metrics: bool = False
    raw: dict = field(default_factory=dict)


def _http_get(url: str, timeout: int = 5) -> Optional[str]:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8")
    except Exception:
        return None


def _extract_metric(text: str, name: str) -> Optional[str]:
    if not text:
        return None
    for line in text.split("\n"):
        if line.startswith(name) and not line.startswith("#"):
            parts = line.strip().split()
            if len(parts) >= 2:
                return parts[1]
    return None


def detect(port: int = 9070, timeout: int = 5) -> BackendInfo:
    """Probe the given port and return detected engine info.

    Detection order (heuristic, non-exhaustive):
    1. /metrics (vLLM Prometheus text format)
    2. /v1/models (llama-server / vLLM OpenAI API)
    3. /health
    """
    info = BackendInfo(port=port)

    # Check 1: vLLM metrics endpoint
    metrics_text = _http_get(f"http://localhost:{port}/metrics", timeout)
    if metrics_text:
        kv = _extract_metric(metrics_text, "vllm:kv_cache_usage_perc")
        if kv is not None:
            info.engine = "vllm"
            info.has_metrics = True
            info.api_base = f"http://localhost:{port}/v1"
            info.supports_openai_api = True
            # Try to get model name from models endpoint
            models_text = _http_get(f"http://localhost:{port}/v1/models", timeout)
            if models_text:
                try:
                    models_data = json.loads(models_text)
                    for m in models_data.get("data", []):
                        info.model = m.get("id")
                        break
                except (json.JSONDecodeError, KeyError):
                    pass
            return info

    # Check 2: /v1/models (OpenAI-compatible — covers llama-server and vLLM)
    models_text = _http_get(f"http://localhost:{port}/v1/models", timeout)
    if models_text:
        try:
            models_data = json.loads(models_text)
            for m in models_data.get("data", []):
                mid = m.get("id", "")
                owned = m.get("owned_by", "")
                info.model = mid
                # Heuristic: owned_by contains "llamacpp" or ".gguf" → llama-server
                if owned == "basalt":
                    info.engine = "basalt"
                    info.supports_anthropic_api = True
                elif "llamacpp" in owned or mid.endswith(".gguf") or owned == "ggerganov":
                    info.engine = "llama-server"
                else:
                    info.engine = "vllm-openai"
                info.supports_openai_api = True
                info.api_base = f"http://localhost:{port}/v1"
            return info
        except (json.JSONDecodeError, KeyError):
            pass

    # Check 3: /health (generic)
    health_text = _http_get(f"http://localhost:{port}/health", timeout)
    if health_text:
        try:
            health_data = json.loads(health_text)
            info.raw["health"] = health_data
            # If we still don't know, record it as unknown with a health endpoint
            if info.engine == "unknown":
                info.engine = "unknown"
            return info
        except (json.JSONDecodeError, KeyError):
            pass

    return info


def detect_all(profiles_dir: str = None) -> list[BackendInfo]:
    """Detect backend for every known profile.

    Reads profile JSONs, extracts the engine port, and probes each.
    """
    if profiles_dir is None:
        profiles_dir = os.path.join(os.path.dirname(__file__), "..", "profiles")

    results = []
    if not profiles_dir or not os.path.isdir(profiles_dir):
        return results

    for fname in sorted(os.listdir(profiles_dir)):
        if not fname.endswith(".json"):
            continue
        fpath = os.path.join(profiles_dir, fname)
        try:
            with open(fpath) as f:
                cfg = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue

        port = cfg.get("port")
        name = cfg.get("name", fname[:-5])
        if port:
            info = detect(port)
            info.raw["profile"] = name
            results.append(info)

    return results


def print_detection_results(results: list[BackendInfo]) -> None:
    """Pretty-print detection results."""
    for info in results:
        status = "UP" if (info.engine != "unknown") else "DOWN"
        print(f"[{status}] port {info.port}: engine={info.engine}, model={info.model}")
        print(f"       OpenAI API: {info.supports_openai_api}, Metrics: {info.has_metrics}")
        if info.raw.get("profile"):
            print(f"       Profile: {info.raw['profile']}")


def scan_active_ports(port_range: range = range(9070, 9091),
                       timeout: int = 3) -> Optional[BackendInfo]:
    """Scan a range of ports and return the first active backend found.

    Probes each port in order, returns the first one that responds.
    Returns None if no active port is found.
    """
    for port in port_range:
        info = detect(port, timeout)
        if info.engine != "unknown":
            print(f"[scan] Active backend on port {port}: engine={info.engine}, model={info.model}",
                  file=sys.stderr)
            return info
    print(f"[scan] No active backend found in ports {port_range.start}-{port_range.stop-1}",
          file=sys.stderr)
    return None


if __name__ == "__main__":
    import os
    script_dir = os.path.dirname(os.path.abspath(__file__))
    profiles_dir = os.path.join(script_dir, "..", "profiles")

    # Scan for active ports first, fall back to profile-based detection
    active = scan_active_ports()
    if active:
        print_detection_results([active])
    else:
        results = detect_all(profiles_dir)
        if results:
            print_detection_results(results)
        else:
            # Fallback: just detect the default port
            info = detect(9070)
            print(f"Port 9070: engine={info.engine}, model={info.model}, openai={info.supports_openai_api}")
