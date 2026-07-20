#!/usr/bin/env bash
# proxy-switch - Proxy 切换与验证框架
# 用法: ./deploy.sh [--profile PROFILE] [--sub-agent] [--json]
#
# 用于验证 LLM 推理引擎 + proxy 层的健康状态
# 支持 profile: vllm-prod, qwopus-prod, qwen35b-prod
# 自动从 profiles/*.json 发现可用 profile

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROFILE="vllm-prod"
RUN_SUB_AGENT=false
OUTPUT_FORMAT="text"

# Parse arguments
while [[ $# -gt 0 ]]; do
    case "$1" in
        --profile|-p)
            PROFILE="$2"
            shift 2
            ;;
        --sub-agent|-s)
            RUN_SUB_AGENT=true
            shift
            ;;
        --json)
            OUTPUT_FORMAT="json"
            shift
            ;;
        --help|-h)
            cat <<EOF
Usage: deploy.sh [options]

通用部署验证框架

Options:
  --profile <name>  Profile 名称 (默认: vllm-prod)
                    可用: $(ls "$SCRIPT_DIR/profiles/"*.json 2>/dev/null | xargs -I{} basename {} .json | tr '\n' ' ')
  --sub-agent       运行 sub-agent 端到端测试
  --json            JSON 输出格式
  --help            显示帮助

Examples:
  deploy.sh                          # 默认 vllm-prod
  deploy.sh --profile qwopus-prod    # qwopus 配置
  deploy.sh --sub-agent              # 默认 + sub-agent 测试
  deploy.sh --profile qwen35b-prod --json
EOF
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

# Run health check via Python
python3 - "$SCRIPT_DIR" "$PROFILE" "$RUN_SUB_AGENT" "$OUTPUT_FORMAT" <<'PYEOF'
import sys
import os
import json
import subprocess

script_dir = sys.argv[1]
profile = sys.argv[2]
run_sub_agent = sys.argv[3] == "true"
output_format = sys.argv[4]

# Import from our package
sys.path.insert(0, script_dir)
from profiles.loader import load_profile, list_available_profiles
from core.health_check import (
    check_vllm_metrics,
    check_llama_server,
    check_proxy_health,
    check_backend,
    print_health_result,
)
from core.sub_agent_test import run_sub_agent_test, SubAgentResult


def check_profile(profile_name: str) -> dict:
    """根据 profile 运行所有健康检查"""
    config = load_profile(profile_name)
    results = {}

    # 推理引擎检查 — auto-detect first, then fall back to profile config
    engine = config.get("engine", "vllm")
    port = config.get("port", 9070)
    model_path = config.get("model_path", "")
    model = config.get("model", "?")

    # Auto-detect engine on port (no hard-coding)
    auto_result = check_backend(port)
    detected_engine = auto_result.engine

    if detected_engine != "unknown" and auto_result.healthy:
        # Use auto-detected engine info (handles mismatch between profile config and reality)
        results["engine"] = {
            "healthy": auto_result.healthy,
            "engine": detected_engine,
            "metrics": auto_result.metrics,
            "details": auto_result.details,
        }
    elif engine == "vllm":
        result = check_vllm_metrics(port)
        results["engine"] = {
            "healthy": result.healthy,
            "engine": "vllm",
            "metrics": result.metrics,
            "details": result.details,
        }
    elif engine == "llama-server":
        result = check_llama_server(port)
        results["engine"] = {
            "healthy": result.healthy,
            "engine": "llama-server",
            "metrics": result.metrics,
            "details": result.details,
        }

    # 代理层检查
    proxy_port = config.get("proxy_port")
    if proxy_port:
        proxy_result = check_proxy_health(proxy_port)
        results["proxy"] = {
            "healthy": proxy_result.get("healthy", False),
            "port": proxy_port,
            "details": proxy_result.get("error", "ok"),
        }
    else:
        results["proxy"] = {"healthy": True, "no_proxy": True, "details": "No proxy layer"}

    # 模型路径检查 (支持文件类型和目录类型)
    model_type = config.get("model_type", "file")
    if model_type == "directory":
        exists = os.path.isdir(model_path) and len(os.listdir(model_path)) > 0
    else:
        exists = os.path.isfile(model_path)
    results["model"] = {
        "exists": exists,
        "model_type": model_type,
        "path": model_path,
        "model": model,
    }

    # Sub-agent 测试
    if run_sub_agent:
        base_url = f"http://localhost:{port}"
        proxy_port = config.get("proxy_port")
        if proxy_port:
            base_url = f"http://localhost:{proxy_port}"

        sa_result = run_sub_agent_test(base_url=base_url)
        results["sub_agent"] = {
            "success": sa_result.success,
            "exit_code": sa_result.exit_code,
            "test_dir": sa_result.test_dir,
            "error": sa_result.error,
        }

    return results


def print_summary(profile: str, results: dict) -> bool:
    """打印总结报告"""
    config = load_profile(profile)
    overall_healthy = True

    print("=" * 70)
    print(f"  Deploy Verification: {config.get('name', profile)}")
    print("=" * 70)
    print(f"  Engine:    {config.get('engine', '?')}")
    print(f"  Port:      {config.get('port', '?')}")
    print(f"  Model:     {config.get('model', '?')}")
    print(f"  Model Path:{config.get('model_path', '?')}")
    if config.get("proxy_port"):
        print(f"  Proxy:     {config.get('proxy_type', '?')} (port {config['proxy_port']})")
    print("=" * 70)
    print()

    # 引擎检查
    engine = results.get("engine", {})
    status = "✓" if engine.get("healthy") else "✗"
    print(f"[{status}] Engine ({engine.get('engine', '?')}):")
    print(f"       {engine.get('details', '?')}")
    if not engine.get("healthy"):
        overall_healthy = False

    # 模型检查
    model = results.get("model", {})
    status = "✓" if model.get("exists") else "✗"
    print(f"[{status}] Model file ({model.get('model', '?')}):")
    print(f"       {'exists' if model.get('exists') else 'MISSING'}: {model.get('path', '?')}")
    if not model.get("exists"):
        overall_healthy = False

    # 代理检查
    proxy = results.get("proxy", {})
    if proxy.get("no_proxy"):
        print("[✓] Proxy: None (direct connection)")
    else:
        status = "✓" if proxy.get("healthy") else "✗"
        print(f"[{status}] Proxy (port {proxy.get('port', '?')}):")
        print(f"       {proxy.get('details', '?')}")
        if not proxy.get("healthy"):
            overall_healthy = False

    # Sub-agent 检查
    sa = results.get("sub_agent")
    if sa:
        status = "✓" if sa.get("success") else "✗"
        print(f"[{status}] Sub-agent (claude --print):")
        print(f"       {'SUCCESS' if sa.get('success') else 'FAILED'} (exit {sa.get('exit_code', '?')})")
        if sa.get("test_dir"):
            print(f"       Test dir: {sa.get('test_dir')}")
        if sa.get("error"):
            print(f"       Error: {sa.get('error')}")
        if not sa.get("success"):
            overall_healthy = False

    print()
    print("=" * 70)
    status = "✓ ALL PASSED" if overall_healthy else "✗ FAILURES DETECTED"
    print(f"  {status}")
    print("=" * 70)

    return overall_healthy


def output_json(profile: str, results: dict) -> None:
    """输出 JSON 格式"""
    config = load_profile(profile)
    report = {
        "profile": config.get("name", profile),
        "engine": config.get("engine", "?"),
        "port": config.get("port", 0),
        "model": config.get("model", "?"),
        "model_path": config.get("model_path", ""),
        "checks": {
            "engine": results.get("engine", {}),
            "model": results.get("model", {}),
            "proxy": results.get("proxy", {}),
            "sub_agent": results.get("sub_agent", {}),
        },
    }
    overall = all([
        results.get("engine", {}).get("healthy", False),
        results.get("model", {}).get("exists", False),
    ])
    if results.get("proxy") and not results.get("proxy", {}).get("no_proxy"):
        overall = overall and results.get("proxy", {}).get("healthy", False)
    report["overall_healthy"] = overall
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    try:
        results = check_profile(profile)
    except Exception as e:
        print(f"Error loading profile '{profile}': {e}", file=sys.stderr)
        available = list_available_profiles()
        print(f"Available profiles: {available}", file=sys.stderr)
        sys.exit(1)

    if output_format == "json":
        output_json(profile, results)
    else:
        ok = print_summary(profile, results)
        sys.exit(0 if ok else 1)
PYEOF
# ── Restart LiteLLM proxy to pick up config changes ────────────
info "Restarting LiteLLM proxy (--no-config: config already generated by register_litellm)..."
bash "${SCRIPT_DIR}/start-litellm.sh" --force --no-config
ok "Proxy restart complete"
