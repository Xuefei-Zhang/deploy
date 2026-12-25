#!/usr/bin/env python3
"""
nvfp4-test-loop.py — SGLang Qwen3.8-27B-NVFP4 切换测试循环
==========================================================

流程（每轮完整执行）:

  Phase 0  预检：识别 9070 当前占用者（恢复目标）、proxy 状态，停 watchdog
  Phase 1  offload 生产模型（qwen38_fp8），等端口释放
  Phase 2  启动 NVFP4（sglang_qwen38_nvfp4 start，含 ready-wait + proxy 注册）
  Phase 3  测试套件（硬预算 --budget 秒，默认 600s=10 分钟）
           每个测试有独立超时（--per-test-timeout，默认 90s），
           超时/失败时保存已收到的原始 SSE/JSON trace —— 不管成功与否
  Phase 4  恢复：停 NVFP4 → 启动生产模型 → 端到端路由验证（真实请求）
  Phase 5  报告：report.json + ANALYSIS.md（含重复输出检测证据）

用法:
  python3 scripts/nvfp4-test-loop.py                 # 完整循环
  python3 scripts/nvfp4-test-loop.py --only-tests    # NVFP4 已在跑，只测+恢复
  python3 scripts/nvfp4-test-loop.py --keep-nvfp4    # 测完不恢复（调试用，危险）
  python3 scripts/nvfp4-test-loop.py --budget 600 --per-test-timeout 90

退出码: 0=全过且恢复成功  1=有测试失败(恢复成功)  2=恢复失败(必须人工处理)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# 复用 e2e_streaming 的 SSE 解析/分析基础设施
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from e2e_streaming.sse import (  # noqa: E402
    analyze_anthropic_stream,
    analyze_openai_stream,
    parse_anthropic_sse,
    parse_openai_sse,
)

REPO = Path.home() / "deploy"
PRODUCTION_CLI = REPO / "qwen38-fp8-prod" / "qwen38_fp8"
# ── 可切换的测试目标（--target）─────────────────────────────
# nvfp4: 被测对象（SGLang + NVFP4 量化）
# sglang-fp8: 控制实验（SGLang + FP8，同引擎/同架构/同 parser，
#             唯一变量是量化权重 → 区分"引擎问题" vs "量化损伤"）
# 注意：两个 profile 均已在服务端关闭 thinking
# （models/*.yaml 的 default_chat_template_kwargs），测试条件天然对齐。
TARGETS = {
    "nvfp4": dict(
        cli=REPO / "sglang-qwen38-nvfp4-prod" / "sglang_qwen38_nvfp4",
        model_path="Qwen3.8-27B-NVFP4",
        log_dir="sglang-qwen38-nvfp4",
    ),
    "sglang-fp8": dict(
        cli=REPO / "sglang-qwen38-fp8-prod" / "sglang_qwen38_fp8",
        model_path="Qwen3.8-27B-FP8",
        log_dir="sglang-qwen38-fp8",
    ),
}

BACKEND = "http://localhost:9070"
PROXY = "http://localhost:15721"
PROXY_KEY = "sk-litellm-proxy"
MODEL = "Qwen3.6-27B-FP8"  # 固定别名（vLLM 与 SGLang 均以此名服务）

import httpx  # noqa: E402


# ═══════════════════════════════════════════════════════════════
#  基础工具
# ═══════════════════════════════════════════════════════════════

def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def sh(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, -1, "", f"timeout {timeout}s")
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, -1, "", "command not found")


def find_on_port(port: int) -> tuple[str, str] | None:
    """返回 (pid, cmdline) 或 None。"""
    r = sh(["ss", "-tlnp", f"sport = :{port}"])
    m = re.search(r"pid=(\d+)", r.stdout)
    if not m:
        return None
    pid = m.group(1)
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    except OSError:
        cmd = "?"
    return pid, cmd


def backend_model() -> str | None:
    try:
        with httpx.Client(timeout=5) as c:
            data = c.get(f"{BACKEND}/v1/models").json()
        return data["data"][0]["id"]
    except Exception:
        return None


def wait_port_free(port: int, timeout: int = 90) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if find_on_port(port) is None:
            return True
        time.sleep(2)
    return False


def wait_backend_ready(timeout: int = 60) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if backend_model() is not None:
            return True
        time.sleep(2)
    return False


def gpu_snap() -> dict:
    r = sh(["nvidia-smi", "--query-gpu=memory.used,memory.free,utilization.gpu",
            "--format=csv,noheader,nounits"])
    out = {}
    for line in r.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 3:
            out = {"mem_used_mb": int(parts[0]), "mem_free_mb": int(parts[1]),
                   "util_pct": int(parts[2])}
    return out


def run_cli(cli: Path, args: list[str], timeout: int, log_path: Path) -> int:
    """运行模型 CLI，输出落盘。返回退出码。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w") as f:
        f.write(f"$ {cli.name} {' '.join(args)}  (timeout={timeout}s)\n")
        f.flush()
        try:
            rc = subprocess.run([str(cli), *args], stdout=f, stderr=subprocess.STDOUT,
                                timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            f.write(f"\nHARNESS TIMEOUT after {timeout}s — killing\n")
            rc = -1
        except Exception as e:
            f.write(f"\nHARNESS ERROR: {e}\n")
            rc = -1
    log(f"  CLI {cli.name} {' '.join(args)} -> rc={rc} (log: {log_path.name})")
    return rc


def verify_routing(timeout: int = 60) -> tuple[bool, str]:
    """端到端路由验证：真实 chat/completions 请求穿过 proxy → backend。

    思考模型（thinking on）会把 token 先花在 reasoning 上 —— max_tokens 太小
    会 content 为空，因此用 256 且把 reasoning 也视为"数据通路活着"的证据。
    """
    try:
        with httpx.Client(timeout=timeout) as c:
            resp = c.post(
                f"{PROXY}/v1/chat/completions",
                headers={"Authorization": f"Bearer {PROXY_KEY}"},
                json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}],
                      "max_tokens": 256},
            )
        if resp.status_code != 200:
            return False, f"proxy HTTP {resp.status_code}: {resp.text[:200]}"
        msg = resp.json()["choices"][0]["message"]
        content = msg.get("content") or ""
        reasoning = msg.get("reasoning") or msg.get("reasoning_content") or ""
        if not content.strip() and not reasoning.strip():
            return False, "proxy returned empty content and reasoning"
        return True, f"OK (content={len(content)} chars {content[:30]!r}, reasoning={len(reasoning)} chars)"
    except Exception as e:
        return False, str(e)


# ═══════════════════════════════════════════════════════════════
#  重复输出（degeneration loop）检测
# ═══════════════════════════════════════════════════════════════

def detect_repetition(text: str, min_repeats: int = 4, max_period: int = 256) -> dict:
    """检测文本尾部是否陷入周期性重复（如 'user user user ...'）。

    返回 {"detected", "period", "unit", "repeats", "tail_preview"}。
    """
    result = {"detected": False, "period": 0, "unit": None, "repeats": 0,
              "tail_preview": (text[-120:] if text else None)}
    if not text or len(text) < min_repeats * 2:
        return result
    t = text
    for p in range(1, max_period + 1):
        tail_len = p * min_repeats
        if len(t) < tail_len:
            break
        tail = t[-tail_len:]
        unit = tail[:p]
        if not unit.strip():
            continue
        if any(tail[i] != unit[i % p] for i in range(tail_len)):
            continue
        # 周期性成立 —— 向前扩展统计重复次数
        count = 0
        i = len(t)
        while i >= p and t[i - p:i] == unit:
            count += 1
            i -= p
        if count >= min_repeats:
            result.update(detected=True, period=p, unit=unit, repeats=count)
            return result
    return result


# ═══════════════════════════════════════════════════════════════
#  测试执行（每个测试独立超时，原始响应全部落盘）
# ═══════════════════════════════════════════════════════════════

def _anthropic_headers() -> dict:
    return {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}


def _openai_headers() -> dict:
    return {"Content-Type": "application/json"}


def run_openai_test(spec: dict, trace_dir: Path, per_test_timeout: int) -> dict:
    """OpenAI /v1/chat/completions 测试（直连 9070）。"""
    name = spec["name"]
    stream = spec.get("stream", False)
    url = f"{BACKEND}/v1/chat/completions"
    payload = {
        "model": MODEL,
        "messages": spec["messages"],
        "max_tokens": spec.get("max_tokens", 256),
        "stream": stream,
        "temperature": spec.get("temperature", 0.1),
    }
    if "tools" in spec:
        payload["tools"] = spec["tools"]
    # 额外采样参数透传（如 repetition_penalty 探针）
    for k in ("repetition_penalty", "frequency_penalty", "presence_penalty"):
        if k in spec:
            payload[k] = spec[k]

    trace_file = trace_dir / f"{name}.{'sse' if stream else 'json'}"
    (trace_dir / f"{name}.req.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2))

    res = {"name": name, "api": "openai", "url": url, "stream": stream,
           "passed": False, "error": None, "http_status": None,
           "duration": 0.0, "analysis": None, "repetition": None,
           "content_tail": None, "trace_file": str(trace_file)}
    start = time.time()
    timeout = httpx.Timeout(per_test_timeout, connect=10)
    try:
        with httpx.Client(timeout=timeout) as c:
            if stream:
                raw = b""
                with c.stream("POST", url, json=payload, headers=_openai_headers()) as resp:
                    res["http_status"] = resp.status_code
                    if resp.status_code != 200:
                        body = resp.read()
                        trace_file.write_bytes(body)
                        res["error"] = f"HTTP {resp.status_code}: {body[:300].decode('utf-8', 'replace')}"
                        res["duration"] = time.time() - start
                        return res
                    with open(trace_file, "wb") as f:
                        for chunk in resp.iter_raw():
                            f.write(chunk)
                            f.flush()
                            raw += chunk
                chunks = parse_openai_sse(raw)
                analysis = analyze_openai_stream(chunks)
                res["analysis"] = analysis.to_dict()
                text = analysis.text_content or ""
                res["content_tail"] = text[-300:] if text else None
                res["repetition"] = detect_repetition(text)
                errors = []
                if not chunks or not chunks[-1].get("done"):
                    errors.append("stream ended without [DONE]")
                if not text.strip():
                    errors.append("empty content")
                if res["repetition"]["detected"]:
                    r = res["repetition"]
                    errors.append(f"REPETITION LOOP: unit={r['unit']!r} x{r['repeats']}")
                if spec.get("expect_tool_call") and not analysis.has_tool_use:
                    errors.append("NO TOOL CALL: 模型未发出 tool_calls（文本作答/退化）")
                res["passed"] = not errors
                res["error"] = "; ".join(errors) or None
            else:
                resp = c.post(url, json=payload, headers=_openai_headers())
                res["http_status"] = resp.status_code
                trace_file.write_text(resp.text)
                if resp.status_code != 200:
                    res["error"] = f"HTTP {resp.status_code}: {resp.text[:300]}"
                    res["duration"] = time.time() - start
                    return res
                data = resp.json()
                msg = data["choices"][0]["message"]
                text = msg.get("content") or ""
                reasoning = msg.get("reasoning") or msg.get("reasoning_content") or ""
                finish = data["choices"][0].get("finish_reason")
                res["finish_reason"] = finish
                res["reasoning_tail"] = reasoning[-200:] if reasoning else None
                res["content_tail"] = text[-300:] if text else None
                res["repetition"] = detect_repetition(text + reasoning)
                errors = []
                if not text.strip() and not msg.get("tool_calls"):
                    if reasoning.strip() and finish == "length":
                        errors.append(
                            f"THINKING ATE BUDGET: content empty, reasoning={len(reasoning)} chars, "
                            f"finish_reason=length — 模型陷入思考循环/思考吃光 max_tokens")
                    else:
                        errors.append("empty content")
                if res["repetition"]["detected"]:
                    r = res["repetition"]
                    errors.append(f"REPETITION LOOP: unit={r['unit']!r} x{r['repeats']}")
                if spec.get("expect_tool_call") and not msg.get("tool_calls"):
                    errors.append("NO TOOL CALL: 模型未发出 tool_calls（文本作答/退化）")
                res["passed"] = not errors
                res["error"] = "; ".join(errors) or None
    except httpx.TimeoutException as e:
        res["error"] = f"TIMEOUT mid-request ({type(e).__name__}) — partial trace saved"
        partial = trace_file.read_bytes() if trace_file.exists() else b""
        if stream and partial:
            text = analyze_openai_stream(parse_openai_sse(partial)).text_content or ""
            res["content_tail"] = text[-300:] if text else None
            res["repetition"] = detect_repetition(text)
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"
    res["duration"] = time.time() - start
    return res


def run_anthropic_test(spec: dict, trace_dir: Path, per_test_timeout: int) -> dict:
    """Anthropic /v1/messages 测试（直连 9070 或经 proxy 15721）。"""
    name = spec["name"]
    stream = spec.get("stream", True)
    via_proxy = spec.get("via_proxy", False)
    base = PROXY if via_proxy else BACKEND
    url = f"{base}/v1/messages"

    payload = {
        "model": MODEL,
        "messages": spec["messages"],
        "max_tokens": spec.get("max_tokens", 256),
        "stream": stream,
        "temperature": spec.get("temperature", 0.1),
    }
    if "system" in spec:
        payload["system"] = spec["system"]
    if "tools" in spec:
        payload["tools"] = spec["tools"]

    headers = _anthropic_headers()
    if via_proxy:
        headers["x-api-key"] = PROXY_KEY

    trace_file = trace_dir / f"{name}.{'sse' if stream else 'json'}"
    (trace_dir / f"{name}.req.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2))

    res = {"name": name, "api": "anthropic", "url": url, "stream": stream,
           "via_proxy": via_proxy, "passed": False, "error": None,
           "http_status": None, "duration": 0.0, "analysis": None,
           "repetition": None, "content_tail": None, "trace_file": str(trace_file)}
    start = time.time()
    timeout = httpx.Timeout(per_test_timeout, connect=10)
    try:
        with httpx.Client(timeout=timeout) as c:
            if stream:
                raw = b""
                with c.stream("POST", url, json=payload, headers=headers) as resp:
                    res["http_status"] = resp.status_code
                    if resp.status_code != 200:
                        body = resp.read()
                        trace_file.write_bytes(body)
                        res["error"] = f"HTTP {resp.status_code}: {body[:300].decode('utf-8', 'replace')}"
                        res["duration"] = time.time() - start
                        return res
                    with open(trace_file, "wb") as f:
                        for chunk in resp.iter_raw():
                            f.write(chunk)
                            f.flush()
                            raw += chunk
                events = parse_anthropic_sse(raw)
                analysis = analyze_anthropic_stream(events)
                res["analysis"] = analysis.to_dict()
                text = analysis.text_content or ""
                thinking = "".join(ev.get("delta", {}).get("thinking", "")
                                   for ev in events
                                   if ev.get("type") == "content_block_delta"
                                   and ev.get("delta", {}).get("type") == "thinking_delta")
                res["reasoning_tail"] = thinking[-200:] if thinking else None
                res["content_tail"] = text[-300:] if text else None
                res["repetition"] = detect_repetition(text + thinking)
                errors = []
                if not analysis.has_start:
                    errors.append("no message_start event")
                elif analysis.start_event_count != 1:
                    errors.append(f"duplicate message_start x{analysis.start_event_count}")
                if not analysis.has_stop:
                    errors.append("no message_stop event (stream hung or truncated)")
                if not text.strip() and not analysis.has_tool_use:
                    if thinking.strip() and analysis.stop_reason == "max_tokens":
                        errors.append(
                            f"THINKING ATE BUDGET: content empty, thinking={len(thinking)} chars, "
                            f"stop_reason=max_tokens — 模型陷入思考循环/思考吃光 max_tokens")
                    else:
                        errors.append("empty content")
                if res["repetition"]["detected"]:
                    r = res["repetition"]
                    errors.append(f"REPETITION LOOP: unit={r['unit']!r} x{r['repeats']}")
                if spec.get("expect_tool_call") and not analysis.has_tool_use:
                    errors.append("NO TOOL USE: 模型未发出 tool_use block（文本作答/退化）")
                res["passed"] = not errors
                res["error"] = "; ".join(errors) or None
            else:
                resp = c.post(url, json=payload, headers=headers)
                res["http_status"] = resp.status_code
                trace_file.write_text(resp.text)
                if resp.status_code != 200:
                    res["error"] = f"HTTP {resp.status_code}: {resp.text[:300]}"
                    res["duration"] = time.time() - start
                    return res
                data = resp.json()
                text = "".join(b.get("text", "") for b in data.get("content", [])
                               if b.get("type") == "text")
                thinking = "".join(b.get("thinking", "") for b in data.get("content", [])
                                   if b.get("type") == "thinking")
                has_tool = any(b.get("type") == "tool_use" for b in data.get("content", []))
                res["stop_reason"] = data.get("stop_reason")
                res["reasoning_tail"] = thinking[-200:] if thinking else None
                res["content_tail"] = text[-300:] if text else None
                res["repetition"] = detect_repetition(text + thinking)
                errors = []
                if not text.strip() and not has_tool:
                    if thinking.strip() and data.get("stop_reason") == "max_tokens":
                        errors.append(
                            f"THINKING ATE BUDGET: content empty, thinking={len(thinking)} chars, "
                            f"stop_reason=max_tokens — 模型陷入思考循环/思考吃光 max_tokens")
                    else:
                        errors.append("empty content")
                if res["repetition"]["detected"]:
                    r = res["repetition"]
                    errors.append(f"REPETITION LOOP: unit={r['unit']!r} x{r['repeats']}")
                if spec.get("expect_tool_call") and not has_tool:
                    errors.append("NO TOOL USE: 模型未发出 tool_use block（文本作答/退化）")
                res["passed"] = not errors
                res["error"] = "; ".join(errors) or None
    except httpx.TimeoutException as e:
        res["error"] = f"TIMEOUT mid-request ({type(e).__name__}) — partial trace saved"
        partial = trace_file.read_bytes() if trace_file.exists() else b""
        if stream and partial:
            text = analyze_anthropic_stream(parse_anthropic_sse(partial)).text_content or ""
            res["content_tail"] = text[-300:] if text else None
            res["repetition"] = detect_repetition(text)
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"
    res["duration"] = time.time() - start
    return res


# ═══════════════════════════════════════════════════════════════
#  测试套件定义
# ═══════════════════════════════════════════════════════════════

# OpenAI 格式工具（/v1/chat/completions 用）
TOOL_ECHO_OPENAI = [{
    "type": "function",
    "function": {
        "name": "execute_command",
        "description": "Execute a shell command and return its output",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
}]

# Anthropic 格式工具（/v1/messages 用）
TOOL_ECHO_ANTHROPIC = [{
    "name": "execute_command",
    "description": "Execute a shell command and return its output",
    "input_schema": {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    },
}]

SYSTEM_CC = ("You are a helpful coding assistant. You can run shell commands "
             "with the execute_command tool. Be concise.")

# 注意：思考模型需要足够大的 max_tokens，否则 thinking 会吃光预算导致 content 为空
TESTS: list[dict] = [
    # ── 用户复现 1：Aider 发 "嗨" → 前两句对，之后死循环 "user" ──
    dict(name="openai-hello-nostream", api="openai",
         messages=[{"role": "user", "content": "嗨"}], max_tokens=2048),
    dict(name="openai-hello-stream", api="openai", stream=True,
         messages=[{"role": "user", "content": "嗨"}], max_tokens=1024),
    # ── 原 e2e 用例 ──
    dict(name="openai-count-stream", api="openai", stream=True,
         messages=[{"role": "user", "content": "Count from 1 to 5"}], max_tokens=1024),
    # ── OpenAI 路径 tool call（qwen3_coder parser）──
    dict(name="openai-tools-nostream", api="openai",
         messages=[
             {"role": "system", "content": SYSTEM_CC},
             {"role": "user", "content": "Run the shell command `echo hello` and tell me the output."},
         ], max_tokens=2048, tools=TOOL_ECHO_OPENAI, expect_tool_call=True),
    # ── Anthropic 直连（SGLang 原生 /v1/messages）──
    dict(name="anthropic-hello-nostream", api="anthropic", stream=False,
         messages=[{"role": "user", "content": "嗨"}], max_tokens=2048),
    dict(name="anthropic-hello-stream", api="anthropic", stream=True,
         messages=[{"role": "user", "content": "嗨"}], max_tokens=1024),
    # ── 用户复现 2：Claude Code 场景（system + tools + 流式）──
    dict(name="anthropic-tools-stream", api="anthropic", stream=True,
         system=SYSTEM_CC,
         messages=[{"role": "user", "content": "Run the shell command `echo hello` and tell me the output."}],
         max_tokens=2048, tools=TOOL_ECHO_ANTHROPIC, expect_tool_call=True),
    # ── 经 proxy（Claude Code 真实路径：proxy 15721 → 9070）──
    dict(name="anthropic-proxy-top-system", api="anthropic", stream=True, via_proxy=True,
         system=SYSTEM_CC,
         messages=[{"role": "user", "content": "Run the shell command `echo hello` and tell me the output."}],
         max_tokens=2048, tools=TOOL_ECHO_ANTHROPIC, expect_tool_call=True),
    dict(name="anthropic-proxy-system-in-array", api="anthropic", stream=True, via_proxy=True,
         messages=[
             {"role": "system", "content": SYSTEM_CC},
             {"role": "user", "content": "Run the shell command `echo hello` and tell me the output."},
         ], max_tokens=2048, tools=TOOL_ECHO_ANTHROPIC, expect_tool_call=True),
    # ── 多轮（assistant 回复回传）──
    dict(name="anthropic-multiturn-proxy", api="anthropic", stream=True, via_proxy=True,
         messages=[
             {"role": "user", "content": "My name is Alice. Remember it."},
             {"role": "assistant", "content": "Got it, Alice!"},
             {"role": "user", "content": "What is my name?"},
         ], max_tokens=1024),
    # ── 探针：repetition_penalty 能否压制退化（仅 OpenAI 端点接受该参数）──
    # 若 penalty 版通过而基线失败 → 采样问题，可服务端/客户端缓解；
    # 若两者都失败 → 量化权重损伤，采样参数救不了。
    dict(name="probe-count-rp105", api="openai", stream=True,
         messages=[{"role": "user", "content": "Count from 1 to 5"}],
         max_tokens=1024, repetition_penalty=1.05),
    dict(name="probe-count-rp110", api="openai", stream=True,
         messages=[{"role": "user", "content": "Count from 1 to 5"}],
         max_tokens=1024, repetition_penalty=1.10),
    dict(name="probe-tools-rp105", api="openai", stream=False,
         messages=[
             {"role": "system", "content": SYSTEM_CC},
             {"role": "user", "content": "Run the shell command `echo hello` and tell me the output."},
         ], max_tokens=2048, tools=TOOL_ECHO_OPENAI, expect_tool_call=True,
         repetition_penalty=1.05),
    dict(name="probe-tools-rp110", api="openai", stream=False,
         messages=[
             {"role": "system", "content": SYSTEM_CC},
             {"role": "user", "content": "Run the shell command `echo hello` and tell me the output."},
         ], max_tokens=2048, tools=TOOL_ECHO_OPENAI, expect_tool_call=True,
         repetition_penalty=1.10),
]


def run_suite(run_dir: Path, budget: int, per_test: int) -> list[dict]:
    trace_dir = run_dir / "traces"
    trace_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    deadline = time.time() + budget
    log(f"  测试套件: {len(TESTS)} 个用例, 总预算 {budget}s, 单测超时 {per_test}s")
    for spec in TESTS:
        if time.time() > deadline:
            results.append({"name": spec["name"], "passed": False, "skipped": True,
                            "error": "budget exhausted — not run"})
            log(f"  [SKIP] {spec['name']} (预算耗尽)")
            continue
        log(f"  [RUN ] {spec['name']} ...")
        if spec["api"] == "openai":
            r = run_openai_test(spec, trace_dir, per_test)
        else:
            r = run_anthropic_test(spec, trace_dir, per_test)
        results.append(r)
        mark = "PASS" if r["passed"] else "FAIL"
        log(f"  [{mark}] {spec['name']} ({r['duration']:.1f}s)"
            + (f"  — {r['error']}" if r["error"] else ""))
    return results


def snapshot_logs(run_dir: Path, serve_log: Path) -> None:
    """抓取服务端日志/metrics 快照（trace 的配套证据）。"""
    try:
        if serve_log.exists():
            lines = serve_log.read_text(errors="replace").splitlines()
            (run_dir / "serve.log.tail").write_text("\n".join(lines[-300:]))
    except Exception as e:
        log(f"  serve.log snapshot failed: {e}")
    try:
        r = sh(["journalctl", "--user", "-u", "cc-switch-proxy", "-n", "150", "--no-pager"])
        (run_dir / "litellm.log.tail").write_text(r.stdout)
    except Exception:
        pass
    try:
        with httpx.Client(timeout=5) as c:
            (run_dir / "metrics.txt").write_text(c.get(f"{BACKEND}/metrics").text)
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════
#  报告
# ═══════════════════════════════════════════════════════════════

def write_report(run_dir: Path, results: list[dict], phases: dict, restore_ok: bool) -> None:
    report = {
        "timestamp": datetime.now().isoformat(),
        "phases": phases,
        "tests": results,
        "passed": sum(1 for r in results if r["passed"]),
        "failed": sum(1 for r in results if not r["passed"]),
        "restore_ok": restore_ok,
    }
    (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))

    lines = [f"# NVFP4 切换测试报告 — {report['timestamp']}", ""]
    lines.append(f"**总体**: {'✅ 全部通过' if report['passed'] == len(results) and restore_ok else '❌ 存在失败'}"
                 f"  ({report['passed']}/{len(results)} 通过, 恢复生产: {'✅' if restore_ok else '❌'})")
    lines.append("")
    lines.append("| 测试 | 结果 | 耗时 | 问题 |")
    lines.append("|------|------|------|------|")
    for r in results:
        mark = "✅" if r["passed"] else ("⚠️" if r.get("skipped") else "❌")
        lines.append(f"| {r['name']} | {mark} | {r.get('duration', 0):.1f}s | {r.get('error') or r.get('warning') or '-'} |")
    lines.append("")
    lines.append("## 失败证据")
    for r in results:
        if r["passed"] or r.get("skipped"):
            continue
        lines.append(f"### {r['name']}")
        rep = r.get("repetition") or {}
        if rep.get("detected"):
            lines.append(f"- **重复循环**: 单元 `{rep['unit']!r}` 重复 {rep['repeats']} 次 (period={rep['period']})")
        if r.get("analysis"):
            a = r["analysis"]
            lines.append(f"- 事件数: {a.get('event_count')}, "
                         f"message_start x{a.get('start_event_count')}, "
                         f"stop: {a.get('stop_reason') or 'missing'}")
        if r.get("stop_reason"):
            lines.append(f"- stop_reason: {r['stop_reason']}")
        if r.get("reasoning_tail"):
            tail = r["reasoning_tail"][-200:].replace("\n", "\\n")
            lines.append(f"- 思考尾部: `{tail}`")
        if r.get("content_tail"):
            tail = r["content_tail"][-200:].replace("\n", "\\n")
            lines.append(f"- 输出尾部: `{tail}`")
        lines.append(f"- trace: `{r.get('trace_file')}`")
        lines.append("")
    (run_dir / "ANALYSIS.md").write_text("\n".join(lines))
    log(f"  报告: {run_dir / 'ANALYSIS.md'}")


# ═══════════════════════════════════════════════════════════════
#  主流程
# ═══════════════════════════════════════════════════════════════

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only-tests", action="store_true",
                    help="NVFP4 已在 9070 运行时跳过 offload/启动，只跑测试")
    ap.add_argument("--keep-nvfp4", action="store_true",
                    help="测试后不恢复生产模型（调试用！系统会停留在 NVFP4）")
    ap.add_argument("--budget", type=int, default=600, help="测试总预算秒数 (默认 600=10min)")
    ap.add_argument("--per-test-timeout", type=int, default=90, help="单测超时秒数 (默认 90)")
    ap.add_argument("--run-dir", default=None, help="输出目录 (默认 logs/nvfp4-test-runs/<ts>)")
    ap.add_argument("--target", choices=list(TARGETS), default="nvfp4",
                    help="测试目标 profile (默认 nvfp4; sglang-fp8=控制实验)")
    args = ap.parse_args()

    target = TARGETS[args.target]
    target_cli: Path = target["cli"]
    target_model: str = target["model_path"]
    target_log: Path = REPO / "logs" / target["log_dir"] / "serve.log"

    run_dir = Path(args.run_dir) if args.run_dir else \
        REPO / "logs" / "nvfp4-test-runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    log(f"运行目录: {run_dir}")
    log(f"测试目标: {args.target} ({target_model})")

    phases: dict = {}
    restore_ok = False
    results: list[dict] = []
    watchdog_was_running = sh(["systemctl", "--user", "is-active", "deploy-watchdog"]).stdout.strip() == "active"
    prod_cli = PRODUCTION_CLI
    exit_code = 1

    try:
        # ── Phase 0: 预检 ─────────────────────────────────────
        log("Phase 0: 预检")
        occ = find_on_port(9070)
        state = {"occupant": occ, "gpu": gpu_snap(),
                 "proxy": find_on_port(15721), "timestamp": datetime.now().isoformat()}
        (run_dir / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2, default=str))

        # 识别 9070 当前占用者（引擎 + 模型路径，因为控制目标与生产模型
        # 共用同一模型路径 Qwen3.8-27B-FP8，仅引擎不同）
        def classify(cmd: str) -> str:
            if "sglang" in cmd and target_model in cmd:
                return "target"
            if "vllm" in cmd and "Qwen3.8-27B-FP8" in cmd:
                return "prod-vllm"
            if "vllm" in cmd:
                return "other-vllm"
            return "unknown"

        occ_kind = classify(occ[1]) if occ else "free"
        state["occupant_kind"] = occ_kind
        if occ is None:
            log("  9070 空闲（生产模型未运行）")
            state["restore_target"] = "qwen38_fp8 (default)"
        elif occ_kind == "target":
            state["restore_target"] = "qwen38_fp8"
            log(f"  9070 已被测试目标 {args.target} 占用 (PID {occ[0]}) — 将直接进入测试")
        elif occ_kind == "prod-vllm":
            state["restore_target"] = "qwen38_fp8"
            log(f"  9070 = vllm-qwen38-fp8 生产 (PID {occ[0]}) — 恢复目标: qwen38_fp8")
        elif occ_kind == "other-vllm":
            # 其他 vLLM 模型（如 qwopus）：offload 后仍恢复到它，避免误伤
            state["restore_target"] = "other-vllm (restore via detect)"
            log(f"  9070 = 其他 vLLM 模型 (PID {occ[0]}) — 测试后尝试恢复同一模型")
        else:
            log(f"  FATAL: 9070 被未知进程占用: {occ[1][:120]} — 中止（不碰未知状态）")
            (run_dir / "ABORT.txt").write_text(occ[1])
            return 2

        # 停 watchdog，避免测试期间它干扰 9070/15721
        if watchdog_was_running:
            sh(["systemctl", "--user", "stop", "deploy-watchdog"])
            log("  watchdog 已暂停")
        phases["preflight"] = "ok"

        # ── Phase 1+2: 切换到测试目标 ─────────────────────────
        if args.only_tests:
            if not wait_backend_ready(30):
                log("FATAL: --only-tests 但 9070 无响应")
                return 2
            log(f"Phase 1+2: 跳过（--only-tests，{args.target} 已在运行）")
        else:
            occ = find_on_port(9070)
            occ_kind = classify(occ[1]) if occ else "free"
            if occ_kind in ("prod-vllm", "other-vllm"):
                log(f"Phase 1: offload 当前 vLLM 模型 (kind={occ_kind})")
                rc = run_cli(prod_cli, ["stop"], 180, run_dir / "cli-stop-prod.log")
                if not wait_port_free(9070, 90):
                    log("FATAL: 停生产后 9070 未释放")
                    return 2
                log("  9070 已释放")
            elif occ_kind == "target":
                log(f"Phase 1: {args.target} 已在运行，跳过 offload")
            else:
                log("Phase 1: 9070 空闲，无需 offload")

            log(f"Phase 2: 启动测试目标 ({target_cli.name} start)")
            rc = run_cli(target_cli, ["start"], 420, run_dir / "cli-start-target.log")
            if rc != 0 or not wait_backend_ready(30):
                log(f"FATAL: {args.target} 启动失败")
                phases["start_target"] = f"failed rc={rc}"
                return 1
            ok, msg = verify_routing(60)
            log(f"  路由验证: {'OK' if ok else 'FAIL'} — {msg}")
            phases["start_target"] = "ok"
            phases["routing_after_start"] = msg

        # ── Phase 3: 测试（硬预算）────────────────────────────
        log(f"Phase 3: 测试套件 (budget={args.budget}s)")
        phases["gpu_before"] = gpu_snap()

        # 预热：冷启动后首个请求会触发 FlashInfer FP4 GEMM 内核编译（可达 5min+），
        # 不预热会让第一个测试用例撞上超时、污染结果。独立预算，不计入测试预算。
        # 目的只是触发内核编译 —— HTTP 200 即算成功（思考模型可能 content 为空）。
        if not args.only_tests:
            log("  预热请求 (warmup, 独立 600s 预算) ...")
            wstart = time.time()
            try:
                with httpx.Client(timeout=httpx.Timeout(600, connect=10)) as c:
                    wr = c.post(f"{BACKEND}/v1/chat/completions",
                                json={"model": MODEL,
                                      "messages": [{"role": "user", "content": "hi"}],
                                      "max_tokens": 256},
                                headers=_openai_headers())
                wtext = ""
                if wr.status_code == 200:
                    m = wr.json()["choices"][0]["message"]
                    wtext = (m.get("content") or m.get("reasoning") or "")[:40]
                phases["warmup"] = f"ok {time.time() - wstart:.0f}s HTTP {wr.status_code} {wtext!r}"
            except Exception as e:
                phases["warmup"] = f"FAIL {time.time() - wstart:.0f}s {type(e).__name__}: {e}"
            log(f"  预热: {phases['warmup']}")

        results = run_suite(run_dir, args.budget, args.per_test_timeout)
        snapshot_logs(run_dir, target_log)
        phases["gpu_after"] = gpu_snap()

        # ── Phase 4: 恢复生产 ─────────────────────────────────
        if args.keep_nvfp4:
            log(f"Phase 4: 跳过（--keep-nvfp4）⚠️ 系统停留在 {args.target}，请手动恢复: qwen38_fp8 start")
            phases["restore"] = "skipped (--keep-nvfp4)"
            restore_ok = False
        else:
            log("Phase 4: 恢复生产模型")
            run_cli(target_cli, ["stop"], 180, run_dir / "cli-stop-target.log")
            if not wait_port_free(9070, 90):
                log("FATAL: 停测试目标后 9070 未释放 — 手动检查: fuser -k 9070/tcp")
                phases["restore"] = "FAILED: port not freed"
                restore_ok = False
                exit_code = 2
            else:
                log(f"  {args.target} 已 offload, 9070 空闲")
                rc = run_cli(prod_cli, ["start"], 420, run_dir / "cli-start-prod.log")
                if rc != 0 or not wait_backend_ready(60):
                    log("FATAL: 生产模型恢复失败 — 手动: qwen38_fp8 start")
                    phases["restore"] = f"FAILED rc={rc}"
                    restore_ok = False
                    exit_code = 2
                else:
                    ok, msg = verify_routing(90)
                    restore_ok = ok
                    phases["restore"] = "ok" if ok else f"routing FAIL: {msg}"
                    log(f"  生产模型已恢复, 路由验证: {'OK' if ok else 'FAIL'} — {msg}")

        # ── Phase 5: 报告 ─────────────────────────────────────
        write_report(run_dir, results, phases, restore_ok)

        failed = [r["name"] for r in results if not r["passed"]]
        log("=" * 60)
        log(f"完成: {len(results) - len(failed)}/{len(results)} 通过, "
            f"失败={failed or '无'}, 恢复生产={'✅' if restore_ok else '❌'}")
        log(f"trace 目录: {run_dir}")
        log("=" * 60)

        if not restore_ok:
            exit_code = 2
        elif failed:
            exit_code = 1
        else:
            exit_code = 0
        return exit_code

    finally:
        # 无论如何恢复 watchdog
        if watchdog_was_running:
            sh(["systemctl", "--user", "start", "deploy-watchdog"])
            log("watchdog 已恢复")
        (run_dir / "final-status.json").write_text(json.dumps(
            {"exit_code": exit_code, "restore_ok": restore_ok,
             "ts": datetime.now().isoformat()}, indent=2))


if __name__ == "__main__":
    sys.exit(main())
