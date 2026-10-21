#!/usr/bin/env python3
"""
generate-litellm-config.py — 从后端 /v1/models 动态发现模型，生成 LiteLLM 配置。

不再需要硬编码模型名。脚本会：
1. 检测后端端口（支持 auto-scan）
2. 查询 /v1/models 获取后端模型列表
3. 生成 model_list 条目，包含固定别名 + 动态发现的模型

Usage:
    python3 core/generate-litellm-config.py [--port PORT] [--template ...] [--output ...]

Default: --port 0 (auto-scan 9070-9090).
"""

import argparse
import json
import os
import sys
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROXY_DIR = os.path.dirname(SCRIPT_DIR)  # proxy-switch/
if PROXY_DIR not in sys.path:
    sys.path.insert(0, PROXY_DIR)

from core.backend_detect import detect, scan_active_ports


def http_get_json(url: str, timeout: int = 5) -> dict:
    """Simple HTTP GET returning parsed JSON."""
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def embedding_block() -> str:
    """Render LiteLLM entries for every `kind: embedding` sidecar profile.

    Source of truth is model-deploy/models/*.yaml — NOT a live probe. Two
    reasons:
      · 名字必须稳定。agent 侧写死 'qwen3-embedding-8b'，它不能因为「生成
        配置时 sidecar 恰好没起」就消失 —— 那会让 RAG 客户端随机 400。
      · 生成配置不该依赖运行时状态。否则 sidecar 每次起落都要重启 15721，
        每次都拿聊天链路去赌一次。
    sidecar 没跑时，请求会在 LiteLLM 侧得到连接错误（明确），而不是
    「model not found」（含混）。
    """
    models_dir = os.path.join(PROXY_DIR, "..", "model-deploy", "models")
    if not os.path.isdir(models_dir):
        return ""
    try:
        import yaml
    except ImportError:
        print("[generate] PyYAML missing — cannot read embedding profiles", file=sys.stderr)
        return ""

    blocks = []
    for fname in sorted(os.listdir(models_dir)):
        if not fname.endswith(".yaml"):
            continue
        try:
            with open(os.path.join(models_dir, fname)) as f:
                prof = yaml.safe_load(f) or {}
        except Exception:
            continue
        if prof.get("kind") != "embedding":
            continue
        name = (prof.get("model") or {}).get("served_name")
        eport = (prof.get("network") or {}).get("port")
        if not name or not eport:
            continue
        blocks.append(
            f"  - model_name: '{name}'\n"
            f"    litellm_params:\n"
            f"      model: openai/{name}\n"
            f"      api_base: http://127.0.0.1:{eport}/v1\n"
            f"      api_key: sk-vllm-local\n"
            f"      timeout: 120\n"
            f"      max_retries: 1\n"
            f"    model_info:\n"
            f"      mode: embedding\n"
        )
    return "".join(blocks)


def get_backend_info(port: int = 0, timeout: int = 5) -> tuple[int, list[str]]:
    """Detect backend port and discover model names from /v1/models.

    Returns (port, [model_names]).
    """
    if port == 0:
        active = scan_active_ports(timeout=timeout)
        if active is None:
            print("[generate] ERROR: no active backend found on ports 9070-9090", file=sys.stderr)
            sys.exit(1)
        port = active.port
    else:
        info = detect(port, timeout)
        if info.engine == "unknown":
            print(f"[generate] ERROR: no backend detected on port {port}", file=sys.stderr)
            sys.exit(1)

    # Query /v1/models to discover model names
    try:
        data = http_get_json(f"http://localhost:{port}/v1/models", timeout)
        model_names = [m["id"] for m in data.get("data", [])]
    except Exception as e:
        print(f"[generate] ERROR: failed to query /v1/models on port {port}: {e}", file=sys.stderr)
        sys.exit(1)

    if not model_names:
        print(f"[generate] WARNING: /v1/models returned empty list on port {port}", file=sys.stderr)
        sys.exit(1)

    print(f"[generate] Detected port={port}, models={model_names}")
    return port, model_names


def generate_config(template_path: str, output_path: str,
                    backend_port: int, model_names: list[str]) -> None:
    """Read template, replace placeholders, and write config.
    With wildcard routing, we only need to replace __CURRENT_MODEL__,
    {{BACKEND_PORT}} and __EMBEDDING_BLOCK__ — no dynamic model_list entries.
    """
    with open(template_path, "r") as f:
        content = f.read()
    # Replace port
    content = content.replace("{{BACKEND_PORT}}", str(backend_port))
    # Use the first discovered model as the current model
    primary_model = model_names[0]
    content = content.replace("__CURRENT_MODEL__", primary_model)
    # Embedding sidecar: injected only when the port actually answers
    emb = embedding_block()
    if not emb:
        emb = "  # （没有 kind: embedding 的 profile：本次配置不含嵌入路由）\n"
    content = content.replace("__EMBEDDING_BLOCK__", emb)
    with open(output_path, "w") as f:
        f.write(content)
    print(f"[generate] ✓ Generated {output_path} with port={backend_port} models={model_names}")


def main():
    parser = argparse.ArgumentParser(description="Generate LiteLLM config from backend discovery")
    parser.add_argument("--port", type=int, default=0, help="Backend port (0 = auto-scan)")
    parser.add_argument("--template", default=os.path.join(PROXY_DIR, "litellm-proxy-config.template.yaml"),
                        help="Template file path")
    parser.add_argument("--output", default=os.path.join(PROXY_DIR, "litellm-proxy-config.yaml"),
                        help="Output file path")
    parser.add_argument("--timeout", type=int, default=5, help="Detection timeout in seconds")
    args = parser.parse_args()

    backend_port, model_names = get_backend_info(args.port, args.timeout)
    generate_config(args.template, args.output, backend_port, model_names)


if __name__ == "__main__":
    main()
