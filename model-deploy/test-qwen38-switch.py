#!/usr/bin/env python3
"""
Qwen3.8 Switch Test — Stop 3.6, load 3.8, test, rollback, report.
Hard timeout: 10 minutes. Guaranteed rollback.
"""

import subprocess, json, time, signal, sys, os, atexit, urllib.request, urllib.error
from datetime import datetime

# ── Config ──────────────────────────────────────────────────────
HOST = "http://localhost"
BACKEND = f"{HOST}:9070"
PROXY   = f"{HOST}:15721"
PROXY_KEY = "sk-litellm-proxy"
TOTAL_TIMEOUT = 600  # 10 min hard limit
LOAD_TIMEOUT = 240   # max wait for model load
VENV_ACTIVATE = "source ~/deploy/vllm-prod/.venv/bin/activate"

# ── State ───────────────────────────────────────────────────────
log = []
tests = []
gpu_before = {}
gpu_during = {}
gpu_after = {}
start_time = time.time()

def say(msg):
    elapsed = time.time() - start_time
    line = f"[{elapsed:6.0f}s] {msg}"
    print(line, flush=True)
    log.append(line)

def check_timeout():
    if time.time() - start_time >= TOTAL_TIMEOUT - 15:
        say("!! 接近10分钟时限，强制回滚")
        do_rollback()
        sys.exit(2)

def run(cmd, check=False, timeout=120):
    """Run a shell command, return (returncode, stdout)."""
    say(f"  $ {cmd}")
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        out = r.stdout.strip()
        if r.returncode != 0 and r.stderr.strip():
            out += "\n" + r.stderr.strip()[:500]
        if check and r.returncode != 0:
            say(f"  FAIL (rc={r.returncode})")
        else:
            say(f"  rc={r.returncode}")
        return r.returncode, out
    except subprocess.TimeoutExpired:
        say("  TIMEOUT")
        return -1, "timeout"

def http_get(url, max_time=10):
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=max_time) as resp:
            return resp.status, json.loads(resp.read())
    except Exception as e:
        return 0, str(e)

def get_gpu():
    try:
        r = subprocess.run(
            "nvidia-smi --query-gpu=name,memory.used,memory.free,utilization.gpu,temperature.gpu "
            "--format=csv,nounits,noheader",
            shell=True, capture_output=True, text=True, timeout=10
        )
        parts = r.stdout.strip().split(",")
        return {
            "name": parts[0].strip() if len(parts) > 0 else "?",
            "used_mb": float(parts[1].strip()) if len(parts) > 1 else 0,
            "free_mb": float(parts[2].strip()) if len(parts) > 2 else 0,
            "util": parts[3].strip() if len(parts) > 3 else "?",
            "temp": parts[4].strip() if len(parts) > 4 else "?",
        }
    except Exception:
        return {}

def register_litellm():
    """Register the backend with LiteLLM proxy."""
    rc, out = run(
        f"cd ~/deploy && bash deploy-lib/litellm-register.sh {BACKEND} true",
        timeout=60
    )
    return rc == 0

def wait_backend(timeout=LOAD_TIMEOUT):
    """Wait for vLLM /v1/models to respond."""
    say(f"等待后端就绪 (最多{timeout}s)...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        code, data = http_get(f"{BACKEND}/v1/models")
        if code == 200:
            return True
        time.sleep(2)
    return False

def wait_proxy(timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        code, _ = http_get_proxy(f"{PROXY}/health")
        if code == 200:
            return True
        time.sleep(2)
    return False

def http_get_proxy(url, max_time=10):
    """HTTP GET with proxy auth header."""
    try:
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"Bearer {PROXY_KEY}")
        with urllib.request.urlopen(req, timeout=max_time) as resp:
            return resp.status, json.loads(resp.read())
    except Exception as e:
        return 0, str(e)

# ── Tests ───────────────────────────────────────────────────────
def test(name, fn):
    check_timeout()
    say(f"测试: {name}")
    try:
        t0 = time.time()
        result = fn()
        elapsed = time.time() - t0
        status = "PASS" if result else "FAIL"
        tests.append({"name": name, "status": status, "elapsed_ms": int(elapsed * 1000)})
        say(f"  → {status} ({elapsed:.1f}s)")
    except Exception as e:
        tests.append({"name": name, "status": "ERROR", "error": str(e)})
        say(f"  → ERROR: {e}")

def t_backend_models():
    code, data = http_get(f"{BACKEND}/v1/models")
    if code != 200:
        return False
    names = [m["id"] for m in data.get("data", [])]
    say(f"  模型列表: {names}")
    return "Qwen3.6-27B-FP8" in names

def t_backend_metrics():
    try:
        req = urllib.request.Request(f"{BACKEND}/metrics")
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read()
            return resp.status == 200 and len(body) > 0
    except Exception:
        return False

def t_proxy_health():
    code, _ = http_get_proxy(f"{PROXY}/health")
    return code == 200

def t_proxy_models():
    code, data = http_get_proxy(f"{PROXY}/v1/models")
    if code != 200:
        return False
    names = [m["id"] for m in data.get("data", [])]
    say(f"  代理模型: {names}")
    return len(names) > 0

def t_inference():
    payload = json.dumps({
        "model": "Qwen3.6-27B-FP8",
        "messages": [{"role": "user", "content": "用一句话回答：1+1等于几？"}],
        "max_tokens": 30,
    }).encode()
    req = urllib.request.Request(f"{BACKEND}/v1/chat/completions", data=payload,
                                  headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
            content = data["choices"][0]["message"]["content"]
            say(f"  回复: {content[:100]}")
            return "2" in content
    except Exception as e:
        say(f"  错误: {e}")
        return False

def t_proxy_inference():
    payload = json.dumps({
        "model": "Qwen3.6-27B-FP8",
        "messages": [{"role": "user", "content": "Say 'ok'"}],
        "max_tokens": 10,
    }).encode()
    req = urllib.request.Request(f"{PROXY}/v1/chat/completions", data=payload,
                                  headers={"Content-Type": "application/json",
                                           "Authorization": f"Bearer {PROXY_KEY}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
            return "choices" in data
    except Exception as e:
        say(f"  错误: {e}")
        return False

def t_streaming():
    payload = json.dumps({
        "model": "Qwen3.6-27B-FP8",
        "messages": [{"role": "user", "content": "Count 1 to 3"}],
        "max_tokens": 30,
        "stream": True,
    }).encode()
    req = urllib.request.Request(f"{BACKEND}/v1/chat/completions", data=payload,
                                  headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            chunks = []
            for line in resp:
                line = line.decode().strip()
                if line.startswith("data: ") and line != "data: [DONE]":
                    chunks.append(line)
            say(f"  收到 {len(chunks)} 个流式块")
            return len(chunks) >= 2
    except Exception as e:
        say(f"  错误: {e}")
        return False

def t_anthropic_format():
    """Test via proxy with anthropic model name (what agents use)."""
    payload = json.dumps({
        "model": "anthropic/Qwen3.6-27B-FP8",
        "messages": [{"role": "user", "content": "Say 'hello'"}],
        "max_tokens": 15,
    }).encode()
    req = urllib.request.Request(f"{PROXY}/v1/messages", data=payload,
                                  headers={"Content-Type": "application/json",
                                           "Authorization": f"Bearer {PROXY_KEY}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
            content = data.get("content", [{}])[0].get("text", "")
            say(f"  回复: {content[:80]}")
            return len(content) > 0
    except Exception as e:
        say(f"  错误: {e}")
        return False

ALL_TESTS = [
    ("后端 /v1/models", t_backend_models),
    ("后端 /metrics", t_backend_metrics),
    ("代理 /health", t_proxy_health),
    ("代理 /v1/models", t_proxy_models),
    ("推理 (后端)", t_inference),
    ("推理 (代理)", t_proxy_inference),
    ("流式输出", t_streaming),
    ("Anthropic 格式", t_anthropic_format),
]

# ── Phases ──────────────────────────────────────────────────────
def phase_stop_current():
    say("=" * 60)
    say("Phase 1: 停止当前模型 (Qwen3.6-27B-FP8)")
    say("=" * 60)
    run("vllm_fp8 stop", timeout=30)
    # Also kill anything on port 9070
    run("fuser -k 9070/tcp 2>/dev/null || true", timeout=10)
    time.sleep(3)
    # Verify port is free
    code, _ = http_get(f"{BACKEND}/v1/models")
    if code == 200:
        say("警告: 端口9070仍被占用，强制清理")
        run("fuser -k -9 9070/tcp 2>/dev/null || true", timeout=10)
        time.sleep(2)
    say("当前模型已停止")

def phase_start_qwen38():
    say("=" * 60)
    say("Phase 2: 启动 Qwen3.8-27B")
    say("=" * 60)
    rc, out = run("qwen38 start", timeout=300)
    if rc != 0:
        say("!! Qwen3.8 启动失败")
        say(f"  输出: {out[:1000]}")
        return False
    if not wait_backend(LOAD_TIMEOUT):
        say("!! Qwen3.8 后端未在时限内就绪")
        return False
    say("Qwen3.8 后端就绪")
    # Register LiteLLM
    if register_litellm():
        say("LiteLLM 注册成功")
    else:
        say("LiteLLM 注册失败（非致命）")
    if not wait_proxy(60):
        say("警告: 代理未在时限内就绪")
    return True

def phase_test(model_loaded):
    say("=" * 60)
    say("Phase 3: 运行测试")
    say("=" * 60)
    if not model_loaded:
        say("模型未加载，跳过测试")
        return
    for name, fn in ALL_TESTS:
        test(name, fn)

def do_rollback():
    """Rollback to Qwen3.6-27B-FP8."""
    say("=" * 60)
    say("Phase 4: 回滚到 Qwen3.6-27B-FP8")
    say("=" * 60)
    # Stop Qwen3.8
    run("qwen38 stop", timeout=30)
    run("fuser -k 9070/tcp 2>/dev/null || true", timeout=10)
    time.sleep(3)
    # Kill anything lingering on 9070
    run("fuser -k -9 9070/tcp 2>/dev/null || true", timeout=10)
    time.sleep(2)
    # Start Qwen3.6
    run("vllm_fp8 start", timeout=300)
    if wait_backend(240):
        say("Qwen3.6 后端恢复成功")
        if register_litellm():
            say("LiteLLM 重新注册成功")
        if wait_proxy():
            say("代理恢复成功")
        # Quick verify
        code, data = http_get(f"{BACKEND}/v1/models")
        if code == 200:
            names = [m["id"] for m in data.get("data", [])]
            say(f"验证: 后端模型 = {names}")
    else:
        say("!! 后端恢复失败")

def gen_report(qwen38_ok):
    elapsed = time.time() - start_time
    passed = sum(1 for t in tests if t["status"] == "PASS")
    failed = sum(1 for t in tests if t["status"] != "PASS")

    rows = ""
    for t in tests:
        icon = "✅" if t["status"] == "PASS" else "❌"
        rows += f'<tr><td>{icon}</td><td>{t["name"]}</td>'
        rows += f'<td>{t["status"]}</td><td>{t.get("elapsed_ms",0)}ms</td></tr>\n'

    gpu_b = gpu_before
    gpu_d = gpu_during
    gpu_a = gpu_after

    html = f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<title>Qwen3.8 切换测试报告</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:800px;margin:40px auto;padding:0 20px;background:#faf9f7;color:#333}}
h1{{color:#2c3e50;border-bottom:2px solid #e8e4df;padding-bottom:10px}}
h2{{color:#555;margin-top:30px}}
table{{width:100%;border-collapse:collapse;margin:15px 0}}
th,td{{padding:8px 12px;text-align:left;border-bottom:1px solid #e8e4df}}
th{{background:#f0ece6;font-weight:600}}
.pass{{color:#27ae60}}.fail{{color:#e74c3c}}
.gpu{{display:grid;grid-template-columns:1fr 1fr 1fr;gap:15px;margin:15px 0}}
.gpu-card{{background:#f0ece6;padding:15px;border-radius:8px}}
.gpu-card h3{{margin:0 0 10px;font-size:14px;color:#666}}
.gpu-card .val{{font-size:20px;font-weight:700;color:#2c3e50}}
pre{{background:#f0ece6;padding:15px;border-radius:8px;overflow-x:auto;font-size:13px;line-height:1.5}}
.verdict{{font-size:24px;font-weight:700;padding:15px;border-radius:8px;margin:15px 0}}
.verdict.ok{{background:#d4edda;color:#155724}}
.verdict.bad{{background:#f8d7da;color:#721c24}}
</style></head><body>
<h1>Qwen3.8-27B 切换测试报告</h1>
<p>时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | 总耗时: {elapsed:.0f}s</p>
<div class="verdict {'ok' if qwen38_ok else 'bad'}">
{'✅ Qwen3.8 加载成功' if qwen38_ok else '❌ Qwen3.8 加载失败'}
</div>

<h2>测试结果 ({passed}通过 / {failed}失败)</h2>
<table><tr><th></th><th>测试项</th><th>状态</th><th>耗时</th></tr>
{rows}</table>

<h2>GPU 状态</h2>
<div class="gpu">
<div class="gpu-card"><h3>切换前 (Qwen3.6)</h3>
<p class="val">{gpu_b.get('used_mb',0):.0f} MB</p>已用
<p>{gpu_b.get('free_mb',0):.0f} MB 空闲</p></div>
<div class="gpu-card"><h3>测试中 (Qwen3.8)</h3>
<p class="val">{gpu_d.get('used_mb',0):.0f} MB</p>已用
<p>{gpu_d.get('free_mb',0):.0f} MB 空闲</p></div>
<div class="gpu-card"><h3>回滚后 (Qwen3.6)</h3>
<p class="val">{gpu_a.get('used_mb',0):.0f} MB</p>已用
<p>{gpu_a.get('free_mb',0):.0f} MB 空闲</p></div>
</div>

<h2>执行日志</h2>
<pre>{chr(10).join(log)}</pre>
</body></html>"""

    report_path = f"~/deploy/docs/qwen38-test-report-{datetime.now().strftime('%Y%m%d-%H%M%S')}.html"
    abs_path = os.path.expanduser(report_path)
    with open(abs_path, "w") as f:
        f.write(html)
    say(f"报告已保存: {report_path}")
    return report_path

# ── Main ────────────────────────────────────────────────────────
def main():
    # Hard timeout via alarm
    signal.alarm(TOTAL_TIMEOUT)
    atexit.register(do_rollback_if_needed)

    say("=" * 60)
    say("Qwen3.8 切换测试 — 开始")
    say("=" * 60)

    # Record initial GPU state
    gpu_before.update(get_gpu())
    say(f"初始 GPU: {gpu_before.get('used_mb',0):.0f}MB 已用 / {gpu_before.get('free_mb',0):.0f}MB 空闲")

    # Phase 1: Stop current
    phase_stop_current()

    # Phase 2: Start Qwen3.8
    qwen38_ok = phase_start_qwen38()

    # Capture GPU during
    gpu_during.update(get_gpu())
    if gpu_during:
        say(f"Qwen3.8 GPU: {gpu_during.get('used_mb',0):.0f}MB 已用 / {gpu_during.get('free_mb',0):.0f}MB 空闲")

    # Phase 3: Test
    phase_test(qwen38_ok)

    # Phase 4: Rollback (also called by atexit if we crash)
    main.rollback_done = True  # Set BEFORE rollback so atexit is a no-op
    do_rollback()

    # Capture final GPU
    gpu_after.update(get_gpu())

    # Report
    report = gen_report(qwen38_ok)
    say("=" * 60)
    say(f"完成 — 报告: {report}")
    say("=" * 60)

    passed = sum(1 for t in tests if t["status"] == "PASS")
    total = len(tests)
    say(f"总计: {passed}/{total} 通过")
    sys.exit(0 if (qwen38_ok and passed == total) else 1)

main.rollback_done = False

def do_rollback_if_needed():
    if getattr(main, "rollback_done", False):
        return
    say("!! atexit 触发回滚")
    do_rollback()

if __name__ == "__main__":
    main()
