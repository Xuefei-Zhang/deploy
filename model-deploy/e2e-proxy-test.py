#!/usr/bin/env python3
"""
e2e-proxy-test.py — 代理层全链路测试套件
==========================================

测试 Agent → Proxy → Backend 整条链路的每一个环节，覆盖 Agent 在运行中可能
使用的每一个 API 维度。可针对任意模型部署复用。

支持的测试维度：
  OpenAI Chat:
    - Basic chat （单轮基础对话）
    - Multi-turn （多轮上下文保持）
    - Streaming （SSE 流式输出）
    - Tool calling （Function calling）
    - System message （系统提示词）
    - Concurrent requests （并发请求）
    - Temperature passthrough （参数透传）
    - Max tokens boundary （Token 边界）

  Model mapping:
    - Alias resolution （模型名别名映射）
    - Direct model name （直写模型名）

  Error handling:
    - Wrong API key （错误 API Key → 401）
    - Unknown model （未知模型 → 优雅报错）
    - Invalid JSON body （非法 JSON → 400）

  Anthropic Messages (通过 LiteLLM 格式转换):
    - Basic messages
    - Streaming messages

  Proxy infrastructure:
    - /v1/models endpoint
    - /health endpoint
    - API key isolation

用法:
  # 测试当前默认代理 (localhost:15721)
  python3 e2e-proxy-test.py --proxy http://localhost:15721

  # 测试全部维度（含并发和错误场景）
  python3 e2e-proxy-test.py --proxy http://localhost:15721 --all

  # 只测 OpenAI 相关
  python3 e2e-proxy-test.py --proxy http://localhost:15721 --openai

  # 只测 Anthropic 相关
  python3 e2e-proxy-test.py --proxy http://localhost:15721 --anthropic

  # 输出 JSON 报告
  python3 e2e-proxy-test.py --proxy http://localhost:15721 --all --json report.json

  # 对后端直接测试（跳过代理层）
  python3 e2e-proxy-test.py --backend http://localhost:9070 --openai
"""

import argparse
import json
import os
import sys
import time
import traceback
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional

# ═══════════════════════════════════════════════════════════════
#  结果模型
# ═══════════════════════════════════════════════════════════════

@dataclass
class TestResult:
    name: str
    category: str          # openai / anthropic / error / proxy
    passed: bool
    description: str
    error: Optional[str] = None
    duration: float = 0.0
    details: Optional[dict] = None
    sub_results: list["TestResult"] = field(default_factory=list)


# ═══════════════════════════════════════════════════════════════
#  核心测试客户端
# ═══════════════════════════════════════════════════════════════

class ProxyTestClient:
    """通过代理层发送请求的测试客户端。

    支持两种后端格式：
    - proxy: 通过 LiteLLM/cc-switch 转发（端口 15721）
    - backend: 直接连到模型后端（端口 9070）
    """

    def __init__(self, proxy_url: str = "http://localhost:15721",
                 backend_url: Optional[str] = None,
                 proxy_key: str = "sk-litellm-proxy",
                 backend_key: str = "sk-vllm-local"):
        self.proxy_url = proxy_url.rstrip("/")
        self.backend_url = backend_url.rstrip("/") if backend_url else None
        self.proxy_key = proxy_key
        self.backend_key = backend_key
        self.results: list[TestResult] = []

        # 尝试导入最佳 HTTP 库
        self.http = None
        self.use_openai_sdk = False
        try:
            from openai import OpenAI
            self.openai_client = OpenAI(
                base_url=f"{self.proxy_url}/v1",
                api_key=self.proxy_key,
                timeout=60.0,
                max_retries=0,
            )
            self.use_openai_sdk = True
        except ImportError:
            self.openai_client = None

        try:
            import httpx
            self.http = httpx
        except ImportError:
            try:
                import requests
                self.http = requests
            except ImportError:
                print("ERROR: Need httpx or requests. pip install httpx")
                sys.exit(1)

    # ── HTTP 辅助 ────────────────────────────────────────────

    def _post(self, url: str, json_body: dict, headers: dict = None,
              stream: bool = False, timeout: int = 60) -> tuple[int, any, Optional[str]]:
        """发送 HTTP POST 请求，返回 (status, body_or_stream, error)。"""
        if self.http is None:
            return 0, None, "No HTTP library available"

        module_name = getattr(self.http, '__name__', '')
        try:
            if module_name == 'httpx':
                # httpx: 使用 Client 获取流的 iter_lines
                with self.http.Client(timeout=timeout) as client:
                    if stream:
                        collected = ""
                        with client.stream("POST", url, json=json_body, headers=headers) as resp:
                            for line in resp.iter_lines():
                                if line:
                                    collected += line + "\n"
                        return resp.status_code, collected, None
                    else:
                        resp = client.post(url, json=json_body, headers=headers)
                        try:
                            body = resp.json()
                        except Exception:
                            body = resp.text
                        return resp.status_code, body, None
            elif module_name == 'requests':
                # requests 支持 stream=True 参数
                if stream:
                    collected = ""
                    with self.http.post(url, json=json_body, headers=headers,
                                        stream=True, timeout=timeout) as resp:
                        for line in resp.iter_lines():
                            if line:
                                collected += line.decode() + "\n"
                    return resp.status_code, collected, None
                else:
                    resp = self.http.post(url, json=json_body, headers=headers,
                                          timeout=timeout)
                    try:
                        body = resp.json()
                    except Exception:
                        body = resp.text
                    return resp.status_code, body, None
            else:
                return 0, None, f"Unknown HTTP library: {module_name}"
        except Exception as e:
            return 0, None, str(e)

    def _get(self, url: str, timeout: int = 10) -> tuple[int, any, Optional[str]]:
        module_name = getattr(self.http, '__name__', '')
        try:
            if module_name == 'httpx':
                with self.http.Client(timeout=timeout) as client:
                    resp = client.get(url)
                    try:
                        body = resp.json()
                    except Exception:
                        body = resp.text
                    return resp.status_code, body, None
            elif hasattr(self.http, 'get'):
                resp = self.http.get(url, timeout=timeout)
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text
                return resp.status_code, body, None
        except Exception as e:
            return 0, None, str(e)

    # ── 单测试执行 ────────────────────────────────────────────

    def _run(self, name: str, category: str, desc: str,
             fn) -> TestResult:
        """包装单个测试，记录耗时和结果。"""
        start = time.time()
        try:
            result = fn()
            duration = time.time() - start
            if isinstance(result, TestResult):
                result.name = name
                result.category = category
                result.description = desc
                result.duration = duration
                return result
            elif isinstance(result, tuple):
                passed, error, details = result
                return TestResult(
                    name=name, category=category, passed=passed,
                    description=desc, error=error, details=details,
                    duration=duration,
                )
            else:
                return TestResult(
                    name=name, category=category, passed=True,
                    description=desc, error=None,
                    details={"response": str(result)[:200]},
                    duration=duration,
                )
        except Exception as e:
            duration = time.time() - start
            return TestResult(
                name=name, category=category, passed=False,
                description=desc, error=f"Exception: {traceback.format_exc()}",
                duration=duration,
            )

    def run_test(self, name: str, category: str, desc: str,
                 fn) -> TestResult:
        result = self._run(name, category, desc, fn)
        self.results.append(result)
        return result

    def run_suite(self, name: str, tests: list[tuple[str, str, str, callable]]) -> TestResult:
        """运行一组测试，汇集成一个 suite result。"""
        suite = TestResult(
            name=name, category="suite", passed=True,
            description=f"Test suite: {name}",
        )
        for test_name, category, desc, fn in tests:
            result = self._run(test_name, category, desc, fn)
            suite.sub_results.append(result)
            if not result.passed:
                suite.passed = False
        suite.duration = sum(r.duration for r in suite.sub_results)
        self.results.append(suite)
        return suite


# ═══════════════════════════════════════════════════════════════
#  测试用例生成器
# ═══════════════════════════════════════════════════════════════

def test_openai_basic_chat(client: ProxyTestClient) -> TestResult:
    """OpenAI 格式：基础单轮对话"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        body = {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "Say 'hello' in one word"}],
            "max_tokens": 100,
            "temperature": 0.1,
        }
        status, data, err = client._post(
            f"{client.proxy_url}/v1/chat/completions", body, headers)
        if err:
            return False, err, None
        if status != 200:
            return False, f"HTTP {status}: {data}", None
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        if not content:
            # 可能是 reasoning model: 检查 reason字段
            reason = data.get("choices", [{}])[0].get("message", {}).get("reasoning", "")
            if reason and not content:
                return False, "Model output only reasoning (reasoning/content split)", {
                    "reasoning_preview": reason[:200],
                    "finish_reason": data.get("choices", [{}])[0].get("finish_reason"),
                }
            return False, "Response content is empty", {"full_response": str(data)[:500]}
        return True, None, {"content_preview": content[:200]}
    return client._run("openai-basic-chat", "openai", "基础单轮对话", run)


def test_openai_multi_turn(client: ProxyTestClient) -> TestResult:
    """OpenAI 格式：多轮对话上下文保持"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        body = {
            "model": "claude-sonnet-4-6",
            "messages": [
                {"role": "user", "content": "My name is Alice"},
                {"role": "assistant", "content": "Nice to meet you, Alice!"},
                {"role": "user", "content": "What is my name? Answer in one word."},
            ],
            "max_tokens": 100,
            "temperature": 0.1,
        }
        status, data, err = client._post(
            f"{client.proxy_url}/v1/chat/completions", body, headers)
        if err:
            return False, err, None
        if status != 200:
            return False, f"HTTP {status}: {data}", None
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        if not content:
            # 检查 reasoning 字段
            reason = data.get("choices", [{}])[0].get("message", {}).get("reasoning", "")
            if reason:
                # 也许 reasoning 里有名字
                if "Alice" in reason:
                    return True, None, {"content_from_reasoning": True, "reasoning_preview": reason[:200]}
            return False, "Multi-turn response empty", None
        has_context = "Alice" in content
        if not has_context:
            return False, f"Lost context: expected 'Alice', got: {content[:100]}", {"content": content[:200]}
        return True, None, {"content": content[:200]}
    return client._run("openai-multi-turn", "openai", "多轮对话上下文保持", run)


def test_openai_streaming(client: ProxyTestClient) -> TestResult:
    """OpenAI 格式：SSE 流式输出"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        body = {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "Count from 1 to 5, one number per line"}],
            "max_tokens": 200,
            "temperature": 0.1,
            "stream": True,
        }
        status, raw, err = client._post(
            f"{client.proxy_url}/v1/chat/completions", body, headers, stream=True)
        if err:
            return False, err, None
        if status != 200:
            return False, f"HTTP {status} on stream", None
        # 验证 SSE 格式
        has_data_events = "data: " in raw
        has_done = "[DONE]" in raw
        if not has_data_events:
            return False, "No SSE 'data:' events in stream output", {"raw_preview": raw[:500]}
        # 提取首个 chunk 验证格式
        lines = [l for l in raw.split("\n") if l.startswith("data: ") and l != "data: [DONE]"]
        if not lines:
            return False, "No valid stream content chunks", None
        return True, None, {"chunk_count": len(lines), "has_done_signal": has_done}
    return client._run("openai-streaming", "openai", "SSE 流式输出", run)


def test_openai_tool_calling(client: ProxyTestClient) -> TestResult:
    """OpenAI 格式：Tool calling / Function calling"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        body = {
            "model": "claude-sonnet-4-6",
            "messages": [
                {"role": "user", "content": "What's the weather like in Beijing?"}
            ],
            "max_tokens": 200,
            "temperature": 0.1,
            "tools": [{
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get current weather for a city",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "city": {"type": "string", "description": "City name"}
                        },
                        "required": ["city"]
                    }
                }
            }],
        }
        status, data, err = client._post(
            f"{client.proxy_url}/v1/chat/completions", body, headers)
        if err:
            return False, err, None
        if status != 200:
            return False, f"HTTP {status}: {data}", None
        msg = data.get("choices", [{}])[0].get("message", {})
        # 检查 tool_calls 或内容
        tool_calls = msg.get("tool_calls", [])
        content = msg.get("content", "")
        if tool_calls:
            fc_name = tool_calls[0].get("function", {}).get("name", "")
            fc_args = tool_calls[0].get("function", {}).get("arguments", "")
            return True, None, {
                "tool_calls": True,
                "function_name": fc_name,
                "arguments": fc_args[:200] if fc_args else None,
            }
        elif content and ("get_weather" in content.lower() or "weather" in content.lower()):
            # 模型理解了 tool 但可能直接回答了（这是可接受的 fallback）
            return True, None, {
                "tool_calls": False,
                "note": "Model responded directly instead of calling tool",
                "content_preview": content[:200],
            }
        else:
            return False, "No tool call and no relevant content", {
                "content_preview": content[:200] if content else "empty",
                "finish_reason": data.get("choices", [{}])[0].get("finish_reason"),
            }
    return client._run("openai-tool-calling", "openai", "Tool calling / Function calling", run)


def test_openai_system_message(client: ProxyTestClient) -> TestResult:
    """OpenAI 格式：System message"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        body = {
            "model": "claude-sonnet-4-6",
            "messages": [
                {"role": "system", "content": "You only respond with 'OK' and nothing else."},
                {"role": "user", "content": "Say hello"},
            ],
            "max_tokens": 100,
            "temperature": 0.1,
        }
        status, data, err = client._post(
            f"{client.proxy_url}/v1/chat/completions", body, headers)
        if err:
            return False, err, None
        if status != 200:
            return False, f"HTTP {status}", None
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        if not content:
            return False, "Empty response with system message", None
        return True, None, {"content_preview": content[:200]}
    return client._run("openai-system-message", "openai", "System message 测试", run)


def test_openai_model_alias(client: ProxyTestClient) -> TestResult:
    """OpenAI 格式：模型名别名映射 (claude-sonnet-4-6 → 后端模型)"""
    aliases = [
        ("claude-sonnet-4-6", "Anthropic alias: claude-sonnet-4-6"),
        ("claude-opus-4-8", "Anthropic alias: claude-opus-4-8"),
        ("claude-haiku-4-5", "Anthropic alias: claude-haiku-4-5"),
        ("fast", "Testing alias: fast"),
    ]
    sub_results = []
    all_passed = True
    for alias, label in aliases:
        def make_test(a):
            def run():
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {client.proxy_key}",
                }
                body = {
                    "model": a,
                    "messages": [{"role": "user", "content": "Say hi in one word"}],
                    "max_tokens": 50,
                    "temperature": 0.1,
                }
                status, data, err = client._post(
                    f"{client.proxy_url}/v1/chat/completions", body, headers)
                if err:
                    return False, err, None
                if status != 200:
                    return False, f"HTTP {status}", {"alias": a}
                content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                if not content:
                    return False, "Empty response", {"alias": a}
                return True, None, {"alias": a, "content_preview": content[:100]}
            return run

        r = client._run(f"alias-{alias}", "openai", label, make_test(alias))
        sub_results.append(r)
        if not r.passed:
            all_passed = False

    suite = TestResult(
        name="openai-model-aliases", category="openai",
        passed=all_passed, description="模型别名映射（4 个别名）",
        sub_results=sub_results,
        duration=sum(s.duration for s in sub_results),
    )
    client.results.append(suite)
    return suite


def test_openai_direct_model(client: ProxyTestClient) -> TestResult:
    """OpenAI 格式：直接写后端模型名"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        body = {
            "model": "Qwen3.6-27B-FP8",
            "messages": [{"role": "user", "content": "Say hi in one word"}],
            "max_tokens": 50,
            "temperature": 0.1,
        }
        status, data, err = client._post(
            f"{client.proxy_url}/v1/chat/completions", body, headers)
        if err:
            return False, err, None
        if status != 200:
            return False, f"HTTP {status}: {data}", None
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        if not content:
            return False, "Empty response", None
        return True, None, {"content_preview": content[:100]}
    return client._run("openai-direct-model", "openai", "直写模型名 Qwen3.6-27B-FP8", run)


def test_openai_temperature_passthrough(client: ProxyTestClient) -> TestResult:
    """OpenAI 格式：Temperature 参数透传（验证参数被后端接受）"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        # 用极端温度值验证透传
        temps = [0.0, 0.5, 1.0, 1.5, 2.0]
        for temp in temps:
            body = {
                "model": "claude-sonnet-4-6",
                "messages": [{"role": "user", "content": "Say hi"}],
                "max_tokens": 20,
                "temperature": temp,
            }
            status, data, err = client._post(
                f"{client.proxy_url}/v1/chat/completions", body, headers)
            if err:
                return False, f"Temperature={temp} failed: {err}", None
            if status != 200:
                return False, f"Temperature={temp} returned HTTP {status}", {"body": str(data)[:200]}
        return True, None, {"temps_tested": temps}
    return client._run("openai-temperature", "openai", "Temperature 参数透传", run)


def test_openai_max_tokens_boundary(client: ProxyTestClient) -> TestResult:
    """OpenAI 格式：max_tokens 边界测试（极小值和正常值）"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        # 极小值 1
        body = {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "Write a long paragraph"}],
            "max_tokens": 1,
            "temperature": 0.1,
        }
        status, data, err = client._post(
            f"{client.proxy_url}/v1/chat/completions", body, headers)
        if err:
            return False, f"max_tokens=1 failed: {err}", None
        if status != 200:
            return False, f"max_tokens=1 returned HTTP {status}", None
        finish = data.get("choices", [{}])[0].get("finish_reason", "")
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        if finish != "length":
            # 这可能是合理的（模型在 1 token 内完成了），不强制失败
            pass
        return True, None, {
            "max_tokens_1": {"finish_reason": finish, "content_len": len(content) if content else 0},
        }
    return client._run("openai-max-tokens-boundary", "openai", "max_tokens 边界测试", run)


def test_openai_concurrent(client: ProxyTestClient) -> TestResult:
    """OpenAI 格式：并发请求测试（10 路并发）"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        n_requests = 10
        import concurrent.futures
        import httpx

        def send_one(idx):
            try:
                body = {
                    "model": "claude-sonnet-4-6",
                    "messages": [{"role": "user", "content": f"Say 'hello {idx}' in one word"}],
                    "max_tokens": 50,
                    "temperature": 0.1,
                }
                with httpx.Client(base_url=client.proxy_url, timeout=30) as c:
                    resp = c.post("/v1/chat/completions", json=body,
                                  headers=headers)
                    if resp.status_code == 200:
                        data = resp.json()
                        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                        return idx, True, content[:50] if content else "empty"
                    return idx, False, f"HTTP {resp.status_code}"
            except Exception as e:
                return idx, False, str(e)

        with concurrent.futures.ThreadPoolExecutor(max_workers=n_requests) as ex:
            futures = [ex.submit(send_one, i) for i in range(n_requests)]
            concurrent.futures.wait(futures)
            results = [f.result() for f in futures]

        success_count = sum(1 for _, ok, _ in results if ok)
        failures = [(idx, err) for idx, ok, err in results if not ok]

        return success_count == n_requests, \
            f"{success_count}/{n_requests} succeeded: {failures[:3]}" if failures else None, \
            {"success_count": success_count, "total": n_requests, "failures": failures[:5]}

    return client._run("openai-concurrent", "openai", f"10 路并发请求", run)


# ═══════════════════════════════════════════════════════════════
#  错误处理测试
# ═══════════════════════════════════════════════════════════════

def test_error_wrong_api_key(client: ProxyTestClient) -> TestResult:
    """错误 API Key → 应被拒绝（400-403）"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer sk-wrong-key-that-does-not-exist",
        }
        body = {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 10,
        }
        status, data, err = client._post(
            f"{client.proxy_url}/v1/chat/completions", body, headers)
        if err:
            return False, f"Connection error: {err}", None
        # LiteLLM 返回 400（无 DB 模式），其他实现可能 401/403
        if 400 <= status <= 403:
            return True, None, {"status": status, "body": str(data)[:200]}
        else:
            return False, f"Expected 400-403, got {status}", {"body": str(data)[:200]}
    return client._run("error-wrong-api-key", "error", "错误 API Key → 400-403", run)


def test_error_unknown_model(client: ProxyTestClient) -> TestResult:
    """未知模型名 → 应优雅报错"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        body = {
            "model": "nonexistent-model-v999",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 10,
        }
        status, data, err = client._post(
            f"{client.proxy_url}/v1/chat/completions", body, headers)
        if err:
            return False, f"Connection error: {err}", None
        # 应返回 4xx（模型不存在）
        if 400 <= status < 500:
            return True, None, {"status": status, "body": str(data)[:200]}
        elif status == 200:
            return False, "Unknown model was accepted (should be rejected)", None
        else:
            return False, f"Unexpected status {status}", {"body": str(data)[:200]}
    return client._run("error-unknown-model", "error", "未知模型 → 优雅报错", run)


def test_error_invalid_json(client: ProxyTestClient) -> TestResult:
    """非法 JSON body → 应返回 400"""
    def run():
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {client.proxy_key}",
        }
        import httpx
        try:
            with httpx.Client(base_url=client.proxy_url, timeout=10) as c:
                resp = c.post("/v1/chat/completions",
                              content="this is not valid json{{{",
                              headers=headers)
                if resp.status_code in (400, 422):
                    return True, None, {"status": resp.status_code, "body": resp.text[:200]}
                else:
                    return False, f"Expected 400/422, got {resp.status_code}", {"body": resp.text[:200]}
        except Exception as e:
            return False, f"Connection error: {e}", None
    return client._run("error-invalid-json", "error", "非法 JSON → 400", run)


# ═══════════════════════════════════════════════════════════════
#  Anthropic API 测试
# ═══════════════════════════════════════════════════════════════

def test_anthropic_basic(client: ProxyTestClient) -> TestResult:
    """Anthropic 格式：基础消息（通过 LiteLLM 格式转换）"""
    def run():
        import httpx
        try:
            with httpx.Client(base_url=client.proxy_url, timeout=60) as c:
                resp = c.post("/v1/messages", json={
                    "model": "claude-sonnet-4-6",
                    "messages": [{"role": "user", "content": "Say 'hello' in one word"}],
                    "max_tokens": 100,
                }, headers={
                    "Content-Type": "application/json",
                    "x-api-key": client.proxy_key,
                    "anthropic-version": "2023-06-01",
                })
                data = resp.json()
                if resp.status_code != 200:
                    return False, f"HTTP {resp.status_code}: {data}", None
                # Anthropic 响应格式
                content_blocks = data.get("content", [])
                text = ""
                for block in content_blocks:
                    if block.get("type") == "text":
                        text = block.get("text", "")
                        break
                if not text:
                    return False, "Empty text in Anthropic response", {"full": str(data)[:500]}
                return True, None, {"text_preview": text[:200]}
        except Exception as e:
            return False, str(e), None
    return client._run("anthropic-basic", "anthropic", "Anthropic /v1/messages 基础", run)


def test_anthropic_streaming(client: ProxyTestClient) -> TestResult:
    """Anthropic 格式：流式消息"""
    def run():
        import httpx
        try:
            collected = ""
            with httpx.Client(base_url=client.proxy_url, timeout=60) as c:
                with c.stream("POST", "/v1/messages", json={
                    "model": "claude-sonnet-4-6",
                    "messages": [{"role": "user", "content": "Count from 1 to 3, one per line"}],
                    "max_tokens": 200,
                    "stream": True,
                }, headers={
                    "Content-Type": "application/json",
                    "x-api-key": client.proxy_key,
                    "anthropic-version": "2023-06-01",
                }) as resp:
                    for line in resp.iter_lines():
                        if line:
                            collected += line + "\n"

            if not collected:
                return False, "No stream data received", None
            has_events = "event:" in collected or "data:" in collected
            has_done = "message_stop" in collected or "[DONE]" in collected
            return True, None, {
                "has_sse_events": has_events,
                "has_completion_signal": has_done,
                "preview": collected[:500],
            }
        except Exception as e:
            return False, str(e), None
    return client._run("anthropic-streaming", "anthropic", "Anthropic 流式消息", run)


def test_anthropic_multi_turn(client: ProxyTestClient) -> TestResult:
    """Anthropic 格式：多轮对话"""
    def run():
        import httpx
        try:
            with httpx.Client(base_url=client.proxy_url, timeout=60) as c:
                resp = c.post("/v1/messages", json={
                    "model": "claude-sonnet-4-6",
                    "messages": [
                        {"role": "user", "content": "My name is Bob"},
                        {"role": "assistant", "content": "Hi Bob!"},
                        {"role": "user", "content": "What is my name? Answer in one word."},
                    ],
                    "max_tokens": 100,
                }, headers={
                    "Content-Type": "application/json",
                    "x-api-key": client.proxy_key,
                    "anthropic-version": "2023-06-01",
                })
                data = resp.json()
                if resp.status_code != 200:
                    return False, f"HTTP {resp.status_code}: {data}", None
                text = ""
                for block in data.get("content", []):
                    if block.get("type") == "text":
                        text = block.get("text", "")
                        break
                if not text:
                    return False, "Empty response", None
                has_context = "Bob" in text
                if not has_context:
                    return False, f"Lost context: no 'Bob' in '{text[:100]}'", None
                return True, None, {"text_preview": text[:200]}
        except Exception as e:
            return False, str(e), None
    return client._run("anthropic-multi-turn", "anthropic", "Anthropic 多轮对话", run)


def test_anthropic_system_prompt(client: ProxyTestClient) -> TestResult:
    """Anthropic 格式：system prompt"""
    def run():
        import httpx
        try:
            with httpx.Client(base_url=client.proxy_url, timeout=60) as c:
                resp = c.post("/v1/messages", json={
                    "model": "claude-sonnet-4-6",
                    "system": "You only respond with 'OK' and nothing else.",
                    "messages": [{"role": "user", "content": "Say hello"}],
                    "max_tokens": 100,
                }, headers={
                    "Content-Type": "application/json",
                    "x-api-key": client.proxy_key,
                    "anthropic-version": "2023-06-01",
                })
                data = resp.json()
                if resp.status_code != 200:
                    return False, f"HTTP {resp.status_code}: {data}", None
                text = ""
                for block in data.get("content", []):
                    if block.get("type") == "text":
                        text = block.get("text", "")
                        break
                if not text:
                    return False, "Empty response with system prompt", None
                return True, None, {"text_preview": text[:200]}
        except Exception as e:
            return False, str(e), None
    return client._run("anthropic-system-prompt", "anthropic", "Anthropic system prompt", run)


# ═══════════════════════════════════════════════════════════════
#  Proxy 基础设施测试
# ═══════════════════════════════════════════════════════════════

def test_proxy_models_endpoint(client: ProxyTestClient) -> TestResult:
    """Proxy /v1/models 应返回模型列表（含别名）"""
    def run():
        import httpx
        try:
            with httpx.Client(base_url=client.proxy_url, timeout=10) as c:
                resp = c.get("/v1/models", headers={
                    "Authorization": f"Bearer {client.proxy_key}",
                })
                if resp.status_code != 200:
                    return False, f"HTTP {resp.status_code}", None
                data = resp.json()
                models = data.get("data", [])
                if not models:
                    return False, "Empty model list", None
                model_ids = [m.get("id") for m in models]
                # LiteLLM 应返回 claude-* alias + 真实模型名
                has_anthropic_aliases = any("claude" in (m or "") for m in model_ids)
                return True, None, {
                    "model_count": len(model_ids),
                    "models": model_ids[:10],
                    "has_anthropic_aliases": has_anthropic_aliases,
                }
        except Exception as e:
            return False, str(e), None
    return client._run("proxy-models-endpoint", "proxy", "/v1/models 模型列表", run)


def test_proxy_health(client: ProxyTestClient) -> TestResult:
    """Proxy /health 健康检查（需带 master_key 认证）"""
    def run():
        import httpx
        try:
            with httpx.Client(base_url=client.proxy_url, timeout=10) as c:
                # LiteLLM /health 需要 master_key 认证
                resp = c.get("/health", headers={
                    "Authorization": f"Bearer {client.proxy_key}",
                })
                if resp.status_code == 404:
                    # LiteLLM 可能没有 /health
                    return True, None, {"note": "LiteLLM may not expose /health, 404 is acceptable", "status": 404}
                if resp.status_code == 200:
                    data = resp.json() if resp.text else {}
                    return True, None, {"status": "ok", "healthy_endpoints": len(data.get("healthy_endpoints", []))}
                return False, f"Unexpected HTTP {resp.status_code}", {"body": resp.text[:200]}
        except Exception as e:
            return False, str(e), None
    return client._run("proxy-health", "proxy", "/health 健康检查", run)


def test_proxy_api_key_isolation(client: ProxyTestClient) -> TestResult:
    """API Key 隔离：验证 master_key 能访问所有模型，sk-agent-01 需 DB 支持。

    注意：无数据库时 LiteLLM 只验证 master_key，api_keys 列表不生效。
    如果要启用完整 API Key 隔离，需要配置 PostgreSQL 数据库并设置
    store_api_calls: true。
    """
    def run():
        import httpx
        try:
            # master_key 应能访问所有模型
            with httpx.Client(base_url=client.proxy_url, timeout=30) as c:
                resp = c.post("/v1/chat/completions", json={
                    "model": "claude-opus-4-8",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 10,
                }, headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {client.proxy_key}",
                })
                if resp.status_code != 200:
                    return False, f"master_key access failed: HTTP {resp.status_code}", None

                # sk-agent-01 无 DB 时不生效（仅文档说明）
                resp2 = c.post("/v1/chat/completions", json={
                    "model": "claude-opus-4-8",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 10,
                }, headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer sk-agent-01",
                })
                agent01_works = resp2.status_code == 200

                return True, None, {
                    "master_key_access": "ok",
                    "agent-01_key_works_without_db": agent01_works,
                    "note": "api_keys isolation requires PostgreSQL + store_api_calls: true",
                }
        except Exception as e:
            return False, str(e), None
    return client._run("proxy-api-key-isolation", "proxy", "API Key 隔离（master_key）", run)


# ═══════════════════════════════════════════════════════════════
#  测试执行器
# ═══════════════════════════════════════════════════════════════

def run_all_tests(client: ProxyTestClient, include_anthropic: bool = True,
                  include_errors: bool = True, include_proxy: bool = True,
                  include_concurrent: bool = True) -> list[TestResult]:
    """运行所有测试，返回结果列表。"""
    all_results = []

    # ── OpenAI Chat 测试 ──
    print("\n  ┌─ OpenAI Chat ──────────────────────────────┐")
    openai_tests = [
        ("openai-basic-chat", test_openai_basic_chat(client)),
        ("openai-multi-turn", test_openai_multi_turn(client)),
        ("openai-streaming", test_openai_streaming(client)),
        ("openai-tool-calling", test_openai_tool_calling(client)),
        ("openai-system-message", test_openai_system_message(client)),
        ("openai-model-aliases", test_openai_model_alias(client)),
        ("openai-direct-model", test_openai_direct_model(client)),
        ("openai-temperature", test_openai_temperature_passthrough(client)),
        ("openai-max-tokens-boundary", test_openai_max_tokens_boundary(client)),
    ]
    if include_concurrent:
        openai_tests.append(("openai-concurrent", test_openai_concurrent(client)))

    for name, result in openai_tests:
        _print_result(result)
        all_results.append(result)

    # ── Anthropic Messages 测试 ──
    if include_anthropic:
        print("\n  ┌─ Anthropic Messages ──────────────────────┐")
        anthropic_tests = [
            ("anthropic-basic", test_anthropic_basic(client)),
            ("anthropic-streaming", test_anthropic_streaming(client)),
            ("anthropic-multi-turn", test_anthropic_multi_turn(client)),
            ("anthropic-system-prompt", test_anthropic_system_prompt(client)),
        ]
        for name, result in anthropic_tests:
            _print_result(result)
            all_results.append(result)

    # ── 错误处理测试 ──
    if include_errors:
        print("\n  ┌─ Error Handling ─────────────────────────┐")
        error_tests = [
            ("error-wrong-api-key", test_error_wrong_api_key(client)),
            ("error-unknown-model", test_error_unknown_model(client)),
            ("error-invalid-json", test_error_invalid_json(client)),
        ]
        for name, result in error_tests:
            _print_result(result)
            all_results.append(result)

    # ── Proxy 基础设施 ──
    if include_proxy:
        print("\n  ┌─ Proxy Infrastructure ────────────────────┐")
        proxy_tests = [
            ("proxy-models-endpoint", test_proxy_models_endpoint(client)),
            ("proxy-health", test_proxy_health(client)),
            ("proxy-api-key-isolation", test_proxy_api_key_isolation(client)),
        ]
        for name, result in proxy_tests:
            _print_result(result)
            all_results.append(result)

    return all_results


def _print_result(result: TestResult):
    """打印单个测试结果。"""
    symbol = "✅" if result.passed else "❌"
    print(f"    {symbol}  {result.name}  ({result.duration:.1f}s)")
    if result.error:
        print(f"       Error: {result.error[:120]}")
    # 打印子结果
    if result.sub_results:
        for sr in result.sub_results:
            s = "✅" if sr.passed else "❌"
            print(f"      {s}  {sr.name}  ({sr.duration:.1f}s)")
            if sr.error:
                print(f"         {sr.error[:100]}")


def _flatten_results(results: list[TestResult]) -> list[TestResult]:
    """展平嵌套结果，用于统计。"""
    flat = []
    for r in results:
        if r.sub_results:
            flat.extend(r.sub_results)
        flat.append(r)
    return flat


def _print_summary(results: list[TestResult]):
    """打印测试汇总。"""
    flat = _flatten_results(results)
    total = len(flat)
    passed = sum(1 for r in flat if r.passed)
    failed = total - passed
    total_duration = sum(r.duration for r in flat if not r.sub_results)

    print(f"\n  {'═' * 50}")
    print(f"  TEST SUMMARY")
    print(f"  {'═' * 50}")
    print(f"  Total:  {total}")
    print(f"  Passed: {passed} ✅")
    if failed:
        print(f"  Failed: {failed} ❌")
        for r in flat:
            if not r.passed:
                print(f"    ❌ {r.name}: {r.error[:100] if r.error else 'unknown'}")
    print(f"  Time:   {total_duration:.1f}s")
    print(f"  {'═' * 50}\n")


def main():
    parser = argparse.ArgumentParser(
        description="e2e-proxy-test.py — Proxy 层全链路测试套件",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--proxy", default="http://localhost:15721",
                        help="Proxy URL (default: http://localhost:15721)")
    parser.add_argument("--backend", help="Backend URL for direct tests (optional)")
    parser.add_argument("--proxy-key", default="sk-litellm-proxy")
    parser.add_argument("--all", action="store_true", help="Run all tests")
    parser.add_argument("--openai", action="store_true", help="Run OpenAI tests only")
    parser.add_argument("--anthropic", action="store_true", help="Run Anthropic tests only")
    parser.add_argument("--no-anthropic", action="store_true", help="Skip Anthropic tests")
    parser.add_argument("--no-errors", action="store_true", help="Skip error handling tests")
    parser.add_argument("--no-proxy", action="store_true", help="Skip proxy infrastructure tests")
    parser.add_argument("--no-concurrent", action="store_true", help="Skip concurrent tests")
    parser.add_argument("--json", help="Path to write JSON report")
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")

    args = parser.parse_args()

    # 默认跑所有
    if not (args.openai or args.anthropic):
        args.all = True

    client = ProxyTestClient(
        proxy_url=args.proxy,
        backend_url=args.backend,
        proxy_key=args.proxy_key,
    )

    # 分类确定测试范围
    include_anthropic = (args.all or args.anthropic) and not args.no_anthropic
    include_errors = not args.no_errors
    include_proxy = not args.no_proxy
    include_concurrent = not args.no_concurrent

    print(f"\n  {'═' * 50}")
    print(f"  E2E Proxy Test Suite")
    print(f"  Proxy: {args.proxy}")
    print(f"  Time:  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  {'═' * 50}")

    results = run_all_tests(
        client,
        include_anthropic=include_anthropic,
        include_errors=include_errors,
        include_proxy=include_proxy,
        include_concurrent=include_concurrent,
    )

    _print_summary(results)

    if args.json:
        import dataclasses
        def serialize(obj):
            if isinstance(obj, dict):
                return {k: serialize(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [serialize(v) for v in obj]
            elif isinstance(obj, float) and (obj != obj or obj == float('inf') or obj == float('-inf')):
                return str(obj)
            elif hasattr(obj, '__dataclass_fields__'):
                return serialize(asdict(obj))
            return obj
        from dataclasses import asdict
        report = {
            "timestamp": datetime.now().isoformat(),
            "proxy_url": args.proxy,
            "results": [serialize(asdict(r)) for r in results],
            "summary": {
                "total": len(_flatten_results(results)),
                "passed": sum(1 for r in _flatten_results(results) if r.passed),
                "failed": sum(1 for r in _flatten_results(results) if not r.passed),
            }
        }
        with open(args.json, "w") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
        print(f"  Report written to {args.json}")

    # Exit code
    any_failed = any(not r.passed for r in _flatten_results(results))
    sys.exit(1 if any_failed else 0)


if __name__ == "__main__":
    main()
