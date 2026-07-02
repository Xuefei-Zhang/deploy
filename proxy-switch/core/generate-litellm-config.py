#!/usr/bin/env python3
"""
generate-litellm-config.py — Auto-detect backend model and generate LiteLLM config.

Usage:
    python3 core/generate-litellm-config.py [--port 9070] [--template litellm-proxy-config.yaml] [--output litellm-proxy-config.yaml]

Reads the config file (which uses {{BACKEND_MODEL}} placeholders), detects the actual
model name from the backend, replaces the placeholder, and writes the resolved config.
This decouples LiteLLM from hardcoded model names — change the backend model without
touching LiteLLM config.
"""

import argparse
import os
import re
import sys

# Add parent to path for backend_detect import
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROXY_DIR = os.path.dirname(SCRIPT_DIR)  # proxy-switch/
if PROXY_DIR not in sys.path:
    sys.path.insert(0, PROXY_DIR)

from core.backend_detect import detect


def get_backend_model(port: int = 9070, timeout: int = 5) -> str:
    """Query backend and return the detected model name.

    Returns the model name string, or exits with error if unreachable.
    """
    info = detect(port, timeout)
    if info.model:
        return info.model
    if info.engine != "unknown":
        # Backend responded but no model name — use engine name as fallback
        print(f"[generate] WARNING: backend {info.engine} on port {port} returned no model name", file=sys.stderr)
        return info.engine
    print(f"[generate] ERROR: no backend detected on port {port}", file=sys.stderr)
    sys.exit(1)


def generate_config(template_path: str, output_path: str, backend_model: str) -> None:
    """Read template, replace {{BACKEND_MODEL}}, write output config."""
    with open(template_path, "r") as f:
        content = f.read()

    # Replace {{BACKEND_MODEL}} with the detected model name
    # Only replace the placeholder, not other {{...}} patterns
    resolved = content.replace("{{BACKEND_MODEL}}", backend_model)

    # Verify all placeholders were replaced (warn if any remain)
    remaining = re.findall(r"\{\{(\w+)\}\}", resolved)
    if remaining:
        print(f"[generate] WARNING: unresolved placeholders remain: {remaining}", file=sys.stderr)

    with open(output_path, "w") as f:
        f.write(resolved)

    print(f"[generate] ✓ Generated {output_path} with model={backend_model}")


def main():
    parser = argparse.ArgumentParser(description="Generate LiteLLM config from template")
    parser.add_argument("--port", type=int, default=9070, help="Backend port to detect model from")
    parser.add_argument("--template",
                        default=os.path.join(PROXY_DIR, "litellm-proxy-config.template.yaml"),
                        help="Path to config template (with {{BACKEND_MODEL}} placeholders)")
    parser.add_argument("--output",
                        default=os.path.join(PROXY_DIR, "litellm-proxy-config.yaml"),
                        help="Output path for generated config")
    args = parser.parse_args()

    backend_model = get_backend_model(args.port)
    generate_config(args.template, args.output, backend_model)


if __name__ == "__main__":
    main()
