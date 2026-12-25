#!/usr/bin/env python3
"""
model_litellm_e2e_test.py — 逐个模型测试 LiteLLM 整条链路，生成 Markdown 报告

用法:
  # 测试所有模型（逐个串行）
  python3 model_litellm_e2e_test.py --all

  # 测试单个模型
  python3 model_litellm_e2e_test.py --profile vllm-prod

  # 跳过模型启动（用于已经在运行的情况）
  python3 model_litellm_e2e_test.py --profile vllm-prod --skip-start

输出: /home/xuefeiz2/deploy/vllm-next/e2e-reports/<profile>-<timestamp>.md
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

# ─── 常量 ──────────────────────────────────────────────────────
DEPLOY_DIR = Path.home() / "deploy"
LLM_PORT = 9070  # default backend port; profiles can override with "port"
LITELLM_PORT = 15721
API_KEY = "sk-litellm-proxy"
REPORT_DIR = DEPLOY_DIR / "vllm-next" / "e2e-reports"
PROFILES = [
    # RETIRED 2026-12-06: Qwen3.6-27B-FP8 权重已删除；此项会因
    # skip_if_missing_model 自动跳过，保留仅作历史记录。
    {
        "name": "vllm-prod",
        "desc": "Qwen3.6-27B-FP8 (FP8, vLLM 0.21.0, ~27 GB) [RETIRED 2026-12-06]",
        "engine": "vllm",
        "start_script": "vllm-prod/start.sh",
        "systemd_service": "vllm-fp8",
        "port": 9070,
        "served_model": "Qwen3.6-27B-FP8",
        "test_model": "Qwen3.6-27B-FP8",
        "gpu_gb": 27,
        "skip_if_missing_model": "/home/xuefeiz2/models/Qwen3.6-27B-FP8",
    },
    {
        "name": "qwen35b-prod",
        "desc": "Qwen3.6-35B-A3B-GGUF (Q4_K_XL, llama.cpp, ~28 GB)",
        "engine": "llama-server",
        "start_script": "qwen35b-prod/start.sh",
        "systemd_service": None,
        "port": 9070,
        "served_model": "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf",
        "test_model": "claude-opus-4-8",
        "gpu_gb": 28,
        "skip_if_missing_model": "/home/xuefeiz2/models/Qwen3.6-35B-A3B-GGUF/Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf",
    },
    {
        "name": "qwen35-9b-prod",
        "desc": "Qwen3.5-9B (BF16, vLLM 0.21.0, ~18 GB)",
        "engine": "vllm",
        "start_script": "qwen35-9b-prod/start.sh",
        "systemd_service": None,
        "served_model": "Qwen3.5-9B",
        "test_model": "claude-opus-4-8",
        "gpu_gb": 18,
        "skip_if_missing_model": "/home/xuefeiz2/models/Qwen3.5-9B",
    },
    {
        "name": "qwen35-9b-deepseek-prod",
        "desc": "Qwen3.5-9B-DeepSeek-V4-Flash (BF16, vLLM, ~18 GB)",
        "engine": "vllm",
        "start_script": "qwen35-9b-deepseek-prod/start.sh",
        "systemd_service": None,
        "served_model": "Qwen3.5-9B-DeepSeek-V4-Flash",
        "test_model": "claude-opus-4-8",
        "gpu_gb": 18,
        "skip_if_missing_model": "/home/xuefeiz2/models/Qwen3.5-9B-DeepSeek-V4-Flash",
    },
    {
        "name": "qwopus-prod",
        "desc": "Qwopus3.6-27B-v2-FP8 (FP8, vLLM 0.21.0, ~27 GB)",
        "engine": "vllm",
        "start_script": "qwopus-prod/start.sh",
        "systemd_service": None,
        "served_model": "Qwen3.6-27B-FP8",
        "test_model": "claude-opus-4-8",
        "gpu_gb": 27,
        "skip_if_missing_model": "/home/xuefeiz2/models/Qwopus3.6-27B-v2-FP8",
    },
    {
        "name": "qwen25-14b-1m-prod",
        "desc": "Qwen2.5-14B-Instruct-1M (BF16, vLLM 0.21.0, ~28 GB)",
        "engine": "vllm",
        "start_script": "qwen25-14b-1m-prod/start.sh",
        "systemd_service": None,
        "served_model": "Qwen2.5-14B-Instruct-1M",
        "test_model": "claude-opus-4-8",
        "gpu_gb": 28,
        "skip_if_missing_model": "/home/xuefeiz2/models/Qwen2.5-14B-Instruct-1M",
    },
]


# ─── 工具函数 ──────────────────────────────────────────────────

def log(msg: str):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")

def run_cmd(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(cmd, -1, e.stdout or "", f"Timeout after {timeout}s")

def http_get(url: str, timeout: int = 10, headers: dict = None) -> tuple[int, str]:
    try:
        req = urllib.request.Request(url, method="GET", headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8") if hasattr(e, 'read') else str(e)
    except Exception as e:
        return 0, str(e)

def http_post(url: str, data: dict, headers: dict, timeout: int = 60) -> tuple[int, str]:
    try:
        req = urllib.request.Request(url, data=json.dumps(data).encode("utf-8"),
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8") if hasattr(e, 'read') else str(e)
        return e.code, body
    except Exception as e:
        return 0, str(e)

def wait_for_port(port: int, timeout: int = 180, desc: str = "model") -> bool:
    start = time.time()
    while (time.time() - start) < timeout:
        status, _ = http_get(f"http://localhost:{port}/v1/models", timeout=3)
        if status == 200:
            elapsed = int(time.time() - start)
            log(f"  {desc} ready on :{port} in {elapsed}s")
            return True
        time.sleep(5)
    log(f"  ✗ {desc} NOT ready after {timeout}s")
    return False

def kill_process_on_port(port: int):
    """Kill process listening on given port."""
    run_cmd(["fuser", "-k", f"{port}/tcp"], timeout=10)
    time.sleep(2)

def restart_litellm(backend_port: int = 0) -> bool:
    """Restart LiteLLM: kill old, regenerate config, start fresh.

    Uses start-litellm.sh --force which handles:
    - Kill existing processes on port 15721
    - Stop systemd service to avoid conflict
    - Regenerate config from /v1/models (auto-detect)
    - Start LiteLLM directly
    """
    log("  Stopping old LiteLLM...")
    kill_process_on_port(LITELLM_PORT)
    time.sleep(2)

    log("  Restarting LiteLLM (start-litellm.sh --force)...")
    r = run_cmd(
        ["bash", str(DEPLOY_DIR / "proxy-switch" / "start-litellm.sh"), "--force"],
        timeout=120,
    )
    if r.returncode == 0 and wait_for_port(LITELLM_PORT, timeout=30, desc="LiteLLM"):
        log("  ✅ LiteLLM restarted")
        return True
    log(f"  ✗ LiteLLM restart failed (exit={r.returncode})")
    return False


# ─── 测试函数 ──────────────────────────────────────────────────

def test_litellm_models() -> dict:
    """Test that LiteLLM exposes expected models via /v1/models."""
    status, body = http_get(f"http://localhost:{LITELLM_PORT}/v1/models",
                            headers={"Authorization": f"Bearer {API_KEY}"})
    if status != 200:
        return {"test": "litellm-models", "status": status, "error": body[:200]}

    try:
        data = json.loads(body)
        models = [m.get("id", "") for m in data.get("data", [])]
        return {
            "test": "litellm-models",
            "status": status,
            "models": models,
            "count": len(models),
        }
    except json.JSONDecodeError as e:
        return {"test": "litellm-models", "status": status, "error": str(e)}


def test_openai_chat(model_name: str) -> dict:
    """Test OpenAI-format chat completion through LiteLLM."""
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": "Say hello in one word"}],
        "max_tokens": 10,
        "temperature": 0.1,
    }
    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }
    start = time.time()
    status, body = http_post(f"http://localhost:{LITELLM_PORT}/v1/chat/completions",
                              payload, headers, timeout=30)
    elapsed = time.time() - start

    result = {
        "test": f"openai-chat-{model_name}",
        "model": model_name,
        "http_status": status,
        "duration_s": round(elapsed, 1),
    }

    if status == 200:
        try:
            data = json.loads(body)
            choice = data.get("choices", [{}])[0]
            content = choice.get("message", {}).get("content", "")
            finish_reason = choice.get("finish_reason", "")
            result["content"] = content[:100] if content else "(empty)"
            result["finish_reason"] = finish_reason
            result["backend_model"] = data.get("model", "?")
        except json.JSONDecodeError as e:
            result["error"] = str(e)
    else:
        result["error"] = body[:200]

    return result


def test_anthropic_messages(model_name: str) -> dict:
    """Test Anthropic-format /v1/messages through LiteLLM."""
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": "Say hello in one word"}],
        "max_tokens": 10,
    }
    headers = {
        "x-api-key": API_KEY,
        "Content-Type": "application/json",
    }
    start = time.time()
    status, body = http_post(f"http://localhost:{LITELLM_PORT}/v1/messages",
                              payload, headers, timeout=30)
    elapsed = time.time() - start

    result = {
        "test": f"anthropic-{model_name}",
        "model": model_name,
        "http_status": status,
        "duration_s": round(elapsed, 1),
    }

    if status == 200:
        try:
            data = json.loads(body)
            content_blocks = data.get("content", [])
            text = ""
            for b in content_blocks:
                if b.get("type") == "text":
                    text = b.get("text", "")
            result["content"] = text[:100] if text else "(empty)"
            result["stop_reason"] = data.get("stop_reason", "?")
            result["backend_model"] = data.get("model", "?")
            result["has_content_field"] = "content" in data
            result["has_stop_reason_field"] = "stop_reason" in data
        except json.JSONDecodeError as e:
            result["error"] = str(e)
    else:
        result["error"] = body[:200]

    return result


# ─── 模型启动 ──────────────────────────────────────────────────

def start_model(profile: dict, skip_start: bool = False) -> bool:
    """Kill current model on the profile's port, start the target model."""
    if skip_start:
        log("  Skipping model start (--skip-start)")
        return True

    backend_port = profile.get("port", LLM_PORT)
    log(f"  Killing current process on port {backend_port}...")
    kill_process_on_port(backend_port)
    time.sleep(3)

    # Check model path exists
    model_path = profile.get("skip_if_missing_model", "")
    if model_path and not os.path.exists(model_path):
        log(f"  ✗ Model path not found: {model_path}")
        return False

    start_script = str(DEPLOY_DIR / profile["start_script"])
    if not os.path.exists(start_script):
        log(f"  ✗ Start script not found: {start_script}")
        return False

    log(f"  Starting {profile['name']}: bash {start_script}")
    # Start in background
    log_file = Path(f"/tmp/e2e-{profile['name']}.log")
    try:
        with open(log_file, "w") as f:
            proc = subprocess.Popen(
                ["bash", start_script],
                stdout=f, stderr=subprocess.STDOUT,
                preexec_fn=os.setsid,
            )
        log(f"  Model process started (PID {proc.pid})")
        return True
    except Exception as e:
        log(f"  ✗ Failed to start: {e}")
        return False


# ─── 报告生成 ──────────────────────────────────────────────────

def generate_report(profile: dict, results: dict) -> str:
    """Generate a markdown report string."""
    name = profile["name"]
    desc = profile["desc"]
    served = profile["served_model"]
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    lines = []
    lines.append(f"# E2E 测试报告: {name}")
    lines.append(f"")
    lines.append(f"**时间**: {now}")
    lines.append(f"**描述**: {desc}")
    lines.append(f"**引擎**: {profile['engine']}")
    lines.append(f"**Served Model Name**: {served}")
    lines.append(f"**链路**: Agent → LiteLLM (:{LITELLM_PORT}) → Backend (:{profile.get('port', LLM_PORT)})")
    lines.append(f"")
    lines.append(f"---")
    lines.append(f"")

    # Overall
    ok_count = results.get("ok_count", 0)
    total_count = results.get("total_count", 0)
    overall = "✅ 全部通过" if ok_count == total_count else "❌ 部分失败"
    lines.append(f"## 总体结果: {overall}")
    lines.append(f"")
    lines.append(f"| 结果 | 数量 |")
    lines.append(f"|:----:|:----:|")
    lines.append(f"| ✅ 通过 | {ok_count}/{total_count} |")
    lines.append(f"| ❌ 失败 | {total_count - ok_count}/{total_count} |")
    lines.append(f"")

    # LiteLLM models
    models_result = results.get("litellm_models", {})
    if models_result.get("models"):
        lines.append(f"## LiteLLM 暴露的模型")
        lines.append(f"")
        for m in models_result["models"]:
            lines.append(f"- `{m}`")
        lines.append(f"")

    # Test results
    lines.append(f"## 测试详情")
    lines.append(f"")
    for test_name, test_data in results.items():
        if test_name in ("ok_count", "total_count", "litellm_models", "startup_time"):
            continue
        if not isinstance(test_data, dict):
            continue

        passed = test_data.get("http_status") == 200 and not test_data.get("error")
        icon = "✅" if passed else "❌"
        lines.append(f"### {icon} {test_data.get('test', test_name)}")
        lines.append(f"")
        lines.append(f"| 字段 | 值 |")
        lines.append(f"|:-----|:---|")
        lines.append(f"| Model | `{test_data.get('model', '?')}` |")
        lines.append(f"| HTTP Status | {test_data.get('http_status', '?')} |")
        lines.append(f"| Duration | {test_data.get('duration_s', '?')}s |")

        if test_data.get("content") is not None:
            lines.append(f"| Response | `{test_data['content']}` |")
        if test_data.get("finish_reason"):
            lines.append(f"| Finish Reason | `{test_data['finish_reason']}` |")
        if test_data.get("stop_reason"):
            lines.append(f"| Stop Reason | `{test_data['stop_reason']}` |")
        if test_data.get("backend_model"):
            lines.append(f"| Backend Model Used | `{test_data['backend_model']}` |")
        if test_data.get("has_content_field") is not None:
            lines.append(f"| Has content field | {test_data['has_content_field']} |")
        if test_data.get("has_stop_reason_field") is not None:
            lines.append(f"| Has stop_reason | {test_data['has_stop_reason_field']} |")
        if test_data.get("error"):
            lines.append(f"| Error | `{test_data['error'][:200]}` |")
        lines.append(f"")

    # GPU
    gpu_info = ""
    try:
        r = run_cmd(["nvidia-smi", "--query-gpu=name,memory.used,memory.total",
                      "--format=csv,noheader", "-i", "0"], timeout=10)
        gpu_info = r.stdout.strip()
    except Exception:
        gpu_info = "N/A"

    lines.append(f"## GPU 状态")
    lines.append(f"")
    lines.append(f"```")
    lines.append(f"{gpu_info}")
    lines.append(f"```")
    lines.append(f"")

    lines.append(f"---")
    lines.append(f"*报告由 model_litellm_e2e_test.py 自动生成*")
    return "\n".join(lines)


# ─── 主流程 ────────────────────────────────────────────────────

def stop_production_model() -> bool:
    """停止生产模型服务，为测试让出资源。"""
    log("  [FAIL-SAFE] 停止生产服务 vllm-fp8...")
    run_cmd(["systemctl", "--user", "stop", "vllm-fp8"], timeout=30)
    time.sleep(2)
    # 等待端口释放
    for _ in range(30):
        r = run_cmd(["fuser", "9070/tcp"], timeout=5)
        if r.returncode != 0:
            break
        time.sleep(1)
    log("  [FAIL-SAFE] 生产服务已停止")
    return True


def restore_production_model() -> bool:
    """恢复生产模型服务。"""
    log("  [FAIL-SAFE] 恢复生产服务 vllm-fp8...")
    # 确保测试模型已停止
    run_cmd(["fuser", "-k", "9070/tcp"], timeout=10)
    time.sleep(2)
    # 启动生产服务
    r = run_cmd(["systemctl", "--user", "start", "vllm-fp8"], timeout=10)
    if r.returncode != 0:
        log(f"  [FAIL-SAFE] ✗ 启动生产服务失败: {r.stderr[:100]}")
        return False
    # 等待就绪
    if wait_for_port(9070, timeout=180, desc="production"):
        log("  [FAIL-SAFE] ✓ 生产服务已恢复")
        return True
    log("  [FAIL-SAFE] ✗ 生产服务恢复超时")
    return False


def run_single_test(profile: dict, skip_start: bool = False) -> dict:
    """Run full test for a single model profile with fail-safe wrapper."""
    name = profile["name"]
    log(f"\n{'='*60}")
    log(f"  测试: {name} — {profile['desc']}")
    log(f"{'='*60}")

    results = {}
    total = 0
    ok = 0

    # Check if this profile needs fail-safe (not the production model itself)
    is_prod = profile.get("systemd_service") == "vllm-fp8"
    should_restore = not is_prod and not skip_start

    if should_restore:
        stop_production_model()

    try:
        log("")
        log("Step 1/5: 启动模型")
        if not start_model(profile, skip_start):
            results["startup"] = "FAILED"
            results["ok_count"] = 0
            results["total_count"] = 0
            return results

        log("")
        log("Step 2/5: 等待模型就绪")
        backend_port = profile.get("port", LLM_PORT)
        if not skip_start:
            ready = wait_for_port(backend_port, timeout=300, desc=profile["name"])
            if not ready:
                results["startup"] = "TIMEOUT"
                results["ok_count"] = 0
                results["total_count"] = 0
                return results
        else:
            log("  (跳过等待，模型已运行)")

        # Step 3: Restart LiteLLM
        log("")
        log("Step 3/5: 重启 LiteLLM")
        if not restart_litellm(backend_port):
            results["litellm_restart"] = "FAILED"

        # Step 4: Test LiteLLM models endpoint
        log("")
        log("Step 4/5: 测试 LiteLLM 暴露模型")
        models_result = test_litellm_models()
        results["litellm_models"] = models_result
        if models_result.get("status") == 200:
            ok += 1
        total += 1

        # Step 5: Test through LiteLLM
        log("")
        log("Step 5/5: 测试推理请求")

        # Test with model name patterns
        test_models = list(set([
            profile["served_model"],      # Backend model name
            "claude-opus-4-8",            # Claude wildcard
            "Qwen3.6-27B-FP8",           # Static alias
            "fast",                       # Fast alias
        ]))

        for tm in test_models:
            log(f"  Testing model={tm} (OpenAI format)...")
            r = test_openai_chat(tm)
            total += 1
            if r.get("http_status") == 200 and not r.get("error"):
                ok += 1
                log(f"    ✅ {r.get('content', '?')[:60]}")
            else:
                log(f"    ❌ HTTP {r.get('http_status')}: {r.get('error', '?')[:80]}")
            results[f"openai-{tm}"] = r

            # Also test Anthropic format (only for claude-* models)
            if tm.startswith("claude-"):
                log(f"  Testing model={tm} (Anthropic format)...")
                r2 = test_anthropic_messages(tm)
                total += 1
                if r2.get("http_status") == 200 and not r2.get("error"):
                    ok += 1
                    log(f"    ✅ Anthropic OK")
                else:
                    log(f"    ❌ HTTP {r2.get('http_status')}: {r2.get('error', '?')[:80]}")
                results[f"anthropic-{tm}"] = r2
    finally:
        # Always restore production, regardless of test result
        if should_restore:
            log("")
            restore_production_model()

    results["ok_count"] = ok
    results["total_count"] = total
    return results


def print_summary(results: dict):
    ok = results.get("ok_count", 0)
    total = results.get("total_count", 0)
    log(f"\n{'='*60}")
    log(f"  结果: {ok}/{total} 通过 ({'✅' if ok == total else '❌'})")
    log(f"{'='*60}")
    for k, v in results.items():
        if isinstance(v, dict) and v.get("http_status"):
            icon = "✅" if v.get("http_status") == 200 else "❌"
            log(f"  {icon} {v.get('test', k)}: HTTP {v.get('http_status')}")


def main():
    parser = argparse.ArgumentParser(description="LiteLLM E2E 测试")
    parser.add_argument("--profile", help="测试单个 profile")
    parser.add_argument("--all", action="store_true", help="测试所有模型")
    parser.add_argument("--skip-start", action="store_true", help="跳过模型启动")
    parser.add_argument("--save", action="store_true", default=True, help="保存报告到文件")
    args = parser.parse_args()

    if args.profile:
        profiles = [p for p in PROFILES if p["name"] == args.profile]
        if not profiles:
            log(f"未知 profile: {args.profile}")
            sys.exit(1)
    elif args.all:
        profiles = PROFILES
    else:
        parser.print_help()
        sys.exit(1)

    # Ensure report dir
    REPORT_DIR.mkdir(parents=True, exist_ok=True)

    for i, profile in enumerate(profiles):
        name = profile["name"]
        skip = (i == 0) and args.skip_start  # only skip start for the first model (already running)
        results = run_single_test(profile, skip_start=skip)

        print_summary(results)

        # Generate and save report
        report = generate_report(profile, results)
        report_file = REPORT_DIR / f"{name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
        report_file.write_text(report)
        log(f"报告已保存: {report_file}")

        # After last model, don't restore; let user decide
        if i < len(profiles) - 1:
            log(f"\n  === 准备测试下一个模型 ===")

    log(f"\n✅ 全部测试完成！报告目录: {REPORT_DIR}")


if __name__ == "__main__":
    main()
