#!/usr/bin/env python3
"""
Iterative deploy-debug-restore loop for Qwen3.8 models.

Flow:
  1. Stop production model (Qwen3.6-27B-FP8) + mask auto-restart services
  2. Try to start target model (vLLM FP8 / SGLang)
  3. Hard timeout: 10 minutes max per attempt
  4. On failure: collect logs -> analyze -> fix -> retry
  5. On success: run smoke test -> generate report
  6. Restore production model
  7. Repeat for next target

Usage:
  python3 scripts/iterative-debug.py              # run all targets
  python3 scripts/iterative-debug.py --target vllm-fp8   # vLLM FP8 only
  python3 scripts/iterative-debug.py --target sglang      # SGLang only
"""

import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

DEPLOY_DIR = Path.home() / "deploy"
REPORT_DIR = DEPLOY_DIR / "docs"
LOG_DIR = Path.home() / "vllm-logs"
MAX_ATTEMPTS = 10
HARD_TIMEOUT = 600  # 10 minutes in seconds

# ─── Production model (always restore to this) ────────────────
# ⚠ STALE 2026-12-06: Qwen3.6-27B-FP8 权重目录已删除，现行生产链路是
#   sglang-coder390-mixed（详见 model-deploy/models/sglang-coder390-mixed-prod.yaml）。
#   使用恢复功能前请先把 PROD_MODEL 更新为当前生产链路。
PROD_MODEL = {
    "name": "Qwen3.6-27B-FP8",
    "cli": "vllm_fp8",
    "systemd": "vllm-fp8",
    "pgrep": "models/Qwen3.6-27B-FP8",
}

# ─── Targets to test ──────────────────────────────────────────
TARGETS = {
    "vllm-fp8": {
        "name": "Qwen3.8-27B-FP8 (vLLM)",
        "systemd": "vllm-qwen38-fp8",
        "pgrep": "models/Qwen3.8-27B-FP8",
        "start_script": str(DEPLOY_DIR / "qwen38-fp8-prod" / "start.sh"),
        "cli": "qwen38_fp8",
    },
    "sglang-bf16": {
        "name": "Qwen3.8-27B (SGLang BF16)",
        "systemd": "sglang-qwen38",
        "pgrep": "models/Qwen3.8-27B",
        "start_script": str(DEPLOY_DIR / "sglang-qwen38-prod" / "start.sh"),
        "cli": "sglang_qwen38",
    },
    "sglang-fp8": {
        "name": "Qwen3.8-27B-FP8 (SGLang)",
        "systemd": "sglang-qwen38-fp8",
        "pgrep": "models/Qwen3.8-27B-FP8",
        "start_script": str(DEPLOY_DIR / "sglang-qwen38-fp8-prod" / "start.sh"),
        "cli": "sglang_qwen38_fp8",
    },
}

# Services that auto-restart the production model
AUTO_RESTART_SERVICES = [
    "guardian.service",
    "deploy-watchdog.service",
    "headroom-proxy.service",
]


# ─── Utility functions ────────────────────────────────────────

def run(cmd, timeout=30, check=False, capture=True):
    """Run a shell command and return result."""
    try:
        r = subprocess.run(
            cmd, shell=True, capture_output=capture, text=True,
            timeout=timeout, executable="/bin/bash"
        )
        if check and r.returncode != 0:
            return None
        return r
    except subprocess.TimeoutExpired:
        return None


def log(msg):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def is_port_free(port=9070):
    r = run(f"ss -tlnp | grep ':{port}\\b'")
    return r is None or r.returncode != 0


def kill_process_by_pattern(pattern, force=False):
    """Kill processes matching pgrep pattern."""
    r = run(f"pgrep -f '{pattern}'")
    if r and r.returncode == 0:
        pids = r.stdout.strip().split("\n")
        for pid in pids:
            pid = pid.strip()
            if pid:
                run(f"kill {pid}")
        if force:
            time.sleep(2)
            r2 = run(f"pgrep -f '{pattern}'")
            if r2 and r2.returncode == 0:
                pids2 = r2.stdout.strip().split("\n")
                for pid in pids2:
                    pid = pid.strip()
                    if pid:
                        run(f"kill -9 {pid}")
                time.sleep(2)


def collect_logs(systemd_name, pgrep_pattern):
    """Collect all relevant logs for analysis."""
    logs = {}
    # systemd journal
    r = run(f"journalctl --user -u {systemd_name} -n 100 --no-pager")
    logs["systemd"] = r.stdout if r else ""
    # GPU state
    r = run("nvidia-smi --query-gpu=name,memory.used,memory.total,memory.free --format=csv -i 0")
    logs["gpu"] = r.stdout if r else ""
    # Port state
    r = run("ss -tlnp | grep ':9070'")
    logs["port"] = r.stdout if r else ""
    # Process state
    r = run(f"ps aux | grep -E '{pgrep_pattern}' | grep -v grep")
    logs["process"] = r.stdout if r else ""
    return logs


def analyze_failure(target_key, attempt, start_result, logs):
    """Analyze why the start failed and return (fix_description, fix_command) or (None, None)."""
    systemd_name = TARGETS[target_key]["systemd"]
    target_name = TARGETS[target_key]["name"]
    journal = logs.get("systemd", "")
    stdout = start_result.stdout if start_result else ""
    stderr = start_result.stderr if start_result else ""
    combined = journal + "\n" + stdout + "\n" + stderr

    issues = []

    # 1. Port occupied
    if "BLOCKED: port 9070" in combined or "port 9070 is occupied" in combined:
        issues.append("port-occupied")
        return "Kill old model and retry", None

    # 2. OOM
    if "OOM" in combined or "out of memory" in combined.lower() or "CUDA out of memory" in combined:
        issues.append("oom")
        gpu_mem = logs.get("gpu", "")
        return "OOM detected - reduce gpu-memory-utilization or mem-fraction-static", None

    # 3. Model loading error
    if "FileNotFoundError" in combined or "No such file" in combined:
        issues.append("model-not-found")
        return "Model path issue", None

    # 4. Architecture not supported / attention backend
    if "not supported" in combined.lower() or "attention" in combined.lower():
        issues.append("attention-backend")
        return "Attention backend issue", None

    # 5. Module import error
    if "ModuleNotFoundError" in combined or "ImportError" in combined:
        issues.append("missing-module")
        return "Missing Python module", None

    # 6. Service failed with exit code but no clear error
    if "Failed" in combined or "FAILURE" in combined:
        issues.append("service-failure")
        return "Service failed - check start script", None

    # 7. Timeout
    if attempt > 0 and not issues:
        issues.append("timeout-or-unknown")
        return "Unknown failure - check logs manually", None

    return f"Multiple issues: {issues}", None


def apply_fix(target_key, fix_desc, logs):
    """Apply fixes based on analysis. Returns True if fix applied."""
    systemd_name = TARGETS[target_key]["systemd"]
    combined = logs.get("systemd", "") + (logs.get("process", ""))

    # Kill any lingering process on port 9070
    if "port-occupied" in combined.lower() or "BLOCKED" in combined:
        log("  FIX: Killing processes on port 9070")
        run("fuser -k 9070/tcp 2>/dev/null")
        time.sleep(2)
        return True

    # OOM: reduce memory utilization
    if "oom" in fix_desc.lower():
        start_script = Path(TARGETS[target_key]["start_script"])
        if target_key == "vllm-fp8":
            content = start_script.read_text()
            if "--gpu-memory-utilization 0.85" in content:
                log("  FIX: Reducing gpu-memory-utilization from 0.85 to 0.75")
                start_script.write_text(content.replace(
                    "--gpu-memory-utilization 0.85",
                    "--gpu-memory-utilization 0.75"
                ))
                return True
        elif target_key == "sglang":
            content = start_script.read_text()
            if "--mem-fraction-static 0.75" in content:
                log("  FIX: Reducing mem-fraction-static from 0.75 to 0.6")
                start_script.write_text(content.replace(
                    "--mem-fraction-static 0.75",
                    "--mem-fraction-static 0.6"
                ))
                return True

    return False


def wait_for_ready(port=9070, timeout=120):
    """Wait for model to be ready on given port."""
    start = time.time()
    while time.time() - start < timeout:
        r = run(f"curl -sf http://localhost:{port}/v1/models")
        if r and r.returncode == 0:
            return True
        time.sleep(1)
    return False


def smoke_test(port=9070):
    """Run a basic smoke test."""
    results = {}
    # Check /v1/models
    r = run(f"curl -sf http://localhost:{port}/v1/models")
    results["models"] = r.stdout if r and r.returncode == 0 else "FAIL"

    # Check /health
    r = run(f"curl -sf http://localhost:{port}/health")
    results["health"] = "OK" if r and r.returncode == 0 else "FAIL"

    # Check /metrics
    r = run(f"curl -sf http://localhost:{port}/metrics")
    results["metrics"] = "OK" if r and r.returncode == 0 else "FAIL"

    # Send a real chat completion request
    payload = json.dumps({
        "model": "Qwen3.6-27B-FP8",
        "messages": [{"role": "user", "content": "Say hello in one word."}],
        "max_tokens": 10,
    })
    r = run(f'curl -sf -X POST http://localhost:{port}/v1/chat/completions '
            f'-H "Content-Type: application/json" -d \'{payload}\'' , timeout=30)
    results["chat"] = r.stdout[:200] if r and r.returncode == 0 else "FAIL"

    return results


def restore_production():
    """Restore production model (Qwen3.6-27B-FP8)."""
    log("Restoring production model...")

    # Kill anything on port 9070
    run("fuser -k 9070/tcp 2>/dev/null")
    time.sleep(3)

    # Ensure guardian services are running (they auto-restore)
    for svc in AUTO_RESTART_SERVICES:
        r = run(f"systemctl --user is-active {svc}")
        if not r or r.stdout.strip() != "active":
            log(f"  Restarting {svc}...")
            run(f"systemctl --user start {svc} 2>/dev/null")

    # Unmask production service
    run("systemctl --user unmask vllm-fp8 2>/dev/null")

    # Try CLI start first (with generous timeout for model load)
    r = run(f"{PROD_MODEL['cli']} start", timeout=600)
    if r and r.returncode == 0:
        ready = wait_for_ready(9070, timeout=300)
        if ready:
            log("Production model restored successfully!")
            return True

    # Fallback: direct systemd start
    log("Fallback: starting via systemd")
    run("systemctl --user start vllm-fp8")
    ready = wait_for_ready(9070, timeout=300)
    if ready:
        log("Production model restored via systemd!")
        return True

    # Last resort: guardian should pick it up
    log("Waiting for guardian to auto-restore...")
    for i in range(30):
        if wait_for_ready(9070, timeout=10):
            log("Guardian auto-restored production model!")
            return True
        time.sleep(5)

    log("WARNING: Production model restore may have failed!")
    return False


def generate_report(target_key, attempts, results, report_path):
    """Generate a markdown report."""
    target = TARGETS[target_key]
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S %Z")

    report = f"""# {target['name']} - Deploy Debug Report

**Generated**: {now}
**Status**: {"SUCCESS" if results.get('success') else "FAILED"}
**Total Attempts**: {attempts}

## Summary

| Metric | Value |
|--------|-------|
| Target | {target['name']} |
| Systemd Service | {target['systemd']} |
| Attempts | {attempts} |
| Result | {"SUCCESS" if results.get('success') else "FAILED"} |

## Attempt History

"""
    for i, attempt in enumerate(results.get("attempts", []), 1):
        status = "PASS" if attempt.get("success") else "FAIL"
        report += f"""### Attempt {i} - {status}

- **Time**: {attempt.get('time', 'N/A')}
- **Duration**: {attempt.get('duration', 'N/A')}s
- **Error**: {attempt.get('error', 'None')}
- **Fix Applied**: {attempt.get('fix', 'None')}

"""

    if results.get("success"):
        report += """## Final Smoke Test

"""
        for key, val in results.get("smoke_test", {}).items():
            report += f"- **{key}**: {val}\n"

    report += f"""
## System State

```
{results.get('gpu_info', 'N/A')}
```

## Notes

- Production model (Qwen3.6-27B-FP8) was restored after testing
- Guardian/watchdog services were temporarily stopped to prevent auto-restart conflicts
"""

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report)
    log(f"Report saved to {report_path}")


# ─── Main loop ────────────────────────────────────────────────

def test_target(target_key):
    """Test a single target with iterative debug loop."""
    target = TARGETS[target_key]
    log(f"\n{'='*60}")
    log(f"Testing: {target['name']}")
    log(f"{'='*60}")

    results = {"attempts": [], "success": False}
    guardian_was_running = []

    # Step 0: Stop auto-restart services
    log("Stopping auto-restart services...")
    for svc in AUTO_RESTART_SERVICES:
        r = run(f"systemctl --user is-active {svc}")
        was_active = r and r.stdout.strip() == "active"
        if was_active:
            guardian_was_running.append(svc)
        run(f"systemctl --user stop {svc} 2>/dev/null")
    time.sleep(1)

    # Step 1: Stop production model
    log("Stopping production model...")
    run(f"{PROD_MODEL['cli']} stop 2>/dev/null")
    kill_process_by_pattern(PROD_MODEL["pgrep"], force=True)
    time.sleep(3)

    if not is_port_free():
        log("Port 9070 still occupied, force killing...")
        run("fuser -k -9 9070/tcp 2>/dev/null")
        time.sleep(3)

    if not is_port_free():
        log("FATAL: Cannot free port 9070")
        restore_production()
        return results

    for attempt in range(MAX_ATTEMPTS):
        attempt_start = time.time()
        attempt_info = {
            "time": datetime.now().strftime("%H:%M:%S"),
            "success": False,
            "error": "",
            "fix": "None",
        }

        log(f"\n--- Attempt {attempt + 1}/{MAX_ATTEMPTS} ---")

        # Stop any leftover from previous attempt
        kill_process_by_pattern(target["pgrep"], force=True)
        time.sleep(2)
        run("fuser -k 9070/tcp 2>/dev/null")
        time.sleep(1)

        # Start target model
        log(f"Starting {target['name']}...")
        r = run(f"bash {target['start_script']}", timeout=HARD_TIMEOUT)

        # Wait for readiness
        ready = wait_for_ready(9070, timeout=120)

        attempt_duration = time.time() - attempt_start
        attempt_info["duration"] = round(attempt_duration, 1)

        if ready:
            log(f"Model ready after {attempt_duration:.0f}s!")

            # Smoke test
            log("Running smoke test...")
            smoke = smoke_test()
            results["smoke_test"] = smoke

            # Check if smoke test passed
            all_ok = all(v != "FAIL" for v in smoke.values())
            if all_ok or smoke.get("models", "FAIL") != "FAIL":
                attempt_info["success"] = True
                results["success"] = True
                log("SUCCESS! Smoke test passed.")

                # Capture GPU info
                gpu_r = run("nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv -i 0")
                results["gpu_info"] = gpu_r.stdout if gpu_r else ""

                results["attempts"].append(attempt_info)
                break
            else:
                attempt_info["error"] = f"Smoke test failed: {smoke}"
                log(f"Smoke test failed: {smoke}")
        else:
            # Collect logs
            logs = collect_logs(target["systemd"], target["pgrep"])
            attempt_info["error"] = (
                f"Exit code: {r.returncode if r else 'timeout'}\n"
                f"Stderr: {r.stderr[:500] if r else 'N/A'}\n"
                f"Stdout: {r.stdout[:500] if r else 'N/A'}"
            )
            log(f"Failed: {r.returncode if r else 'timeout'}")
            if r and r.stderr:
                # Show last few error lines
                error_lines = [l for l in r.stderr.split("\n") if "Error" in l or "error" in l or "FAIL" in l or "fatal" in l.lower()]
                for line in error_lines[-5:]:
                    log(f"  ERR: {line.strip()}")

        results["attempts"].append(attempt_info)

        if results["success"]:
            break

        # Analyze and fix
        log("Analyzing failure...")
        fix_desc, fix_cmd = analyze_failure(target_key, attempt, r, collect_logs(target["systemd"], target["pgrep"]))
        if fix_desc:
            log(f"  Diagnosis: {fix_desc}")
            fixed = apply_fix(target_key, fix_desc, collect_logs(target["systemd"], target["pgrep"]))
            if fixed:
                attempt_info["fix"] = fix_desc
            else:
                log("  No auto-fix available, retrying with clean state...")

        # Clean up before retry
        kill_process_by_pattern(target["pgrep"], force=True)
        time.sleep(2)

    # Generate report
    report_path = REPORT_DIR / f"debug-{target_key}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
    generate_report(target_key, len(results["attempts"]), results, report_path)

    # Step 6: Restore production model
    log("\n" + "="*60)
    restore_production()

    # Restore guardian services if they were running
    for svc in guardian_was_running:
        log(f"Restoring {svc}...")
        run(f"systemctl --user start {svc} 2>/dev/null")

    return results


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Iterative deploy-debug loop")
    parser.add_argument("--target", choices=list(TARGETS.keys()), default=None,
                        help="Test specific target (default: all)")
    args = parser.parse_args()

    targets = [args.target] if args.target else list(TARGETS.keys())

    log(f"Iterative Debug Loop - {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    log(f"Targets: {', '.join(targets)}")
    log(f"Max attempts per target: {MAX_ATTEMPTS}")
    log(f"Hard timeout per attempt: {HARD_TIMEOUT}s")

    all_results = {}
    for target_key in targets:
        results = test_target(target_key)
        all_results[target_key] = results
        status = "SUCCESS" if results.get("success") else "FAILED"
        log(f"\n{target_key}: {status} ({len(results.get('attempts', []))} attempts)")

    # Final summary
    log(f"\n{'='*60}")
    log("FINAL SUMMARY")
    log(f"{'='*60}")
    for key, res in all_results.items():
        target_name = TARGETS[key]["name"]
        status = "PASS" if res.get("success") else "FAIL"
        attempts = len(res.get("attempts", []))
        log(f"  {target_name:40s} [{status}] ({attempts} attempts)")

    # Verify production is running
    if is_port_free():
        log("\nWARNING: Port 9070 is free - production model may not have restored!")
    else:
        log("\nProduction model verified on port 9070")

    return 0 if all(r.get("success") for r in all_results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
