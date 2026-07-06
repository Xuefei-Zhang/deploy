#!/usr/bin/env python3
"""
Cloud Code 行为模拟测试
精确模拟 Cloud Code 的连接模式：
1. 使用 Anthropic SDK 连接 LiteLLM 代理
2. 使用相同的模型名和 API key
3. 模拟长轮次对话（工具调用 + 多轮上下文）
4. 检测流式传输是否被截断
5. 检测工具调用是否正确发出
"""
import json
import time
import socket
import sys
import urllib.request
import urllib.error
from dataclasses import dataclass, field
from typing import Optional

PROXY_URL = "http://127.0.0.1:15721"
API_KEY = "sk-litellm-proxy"
MODEL = "Qwen3.6-27B-FP8"

@dataclass
class StreamResult:
    name: str
    tokens: int = 0
    chars: int = 0
    duration: float = 0
    ttft: Optional[float] = None
    error: Optional[str] = None
    finished: bool = False
    stop_reason: Optional[str] = None
    has_tool_use: bool = False
    tool_name: Optional[str] = None
    content: str = ""
    sse_events: int = 0
    idle_periods: list = field(default_factory=list)

def anthropic_stream_request(name, messages, tools=None, max_tokens=4096, extra_headers=None):
    """通过 Anthropic /v1/messages 接口发送流式请求"""
    result = StreamResult(name=name)
    payload = {
        "model": "claude-opus-4-8",
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": True,
    }
    if tools:
        payload["tools"] = tools
    
    url = f"{PROXY_URL}/v1/messages"
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-api-key": API_KEY,
        "anthropic-version": "2023-06-01",
    }
    if extra_headers:
        headers.update(extra_headers)
    
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    start = time.time()
    first_token_time = None
    
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            while True:
                line = resp.readline()
                if not line:
                    break
                line = line.decode("utf-8").strip()
                if not line or not line.startswith("data: "):
                    continue
                result.sse_events += 1
                now = time.time()
                if first_token_time and not result.error:
                    idle = now - first_token_time
                    if idle > 5:
                        result.idle_periods.append(idle)
                first_token_time = now
                
                data_str = line[6:]
                if data_str == "[DONE]":
                    result.finished = True
                    break
                
                try:
                    chunk = json.loads(data_str)
                    event_type = chunk.get("type", "")
                    
                    if event_type == "message_delta":
                        result.stop_reason = chunk.get("delta", {}).get("stop_reason")
                    
                    if event_type == "content_block_start":
                        block_type = chunk.get("content_block", {}).get("type", "")
                        if block_type == "tool_use":
                            result.has_tool_use = True
                            result.tool_name = chunk.get("content_block", {}).get("name")
                    
                    text = chunk.get("delta", {}).get("text", "")
                    if text:
                        result.tokens += 1
                        result.chars += len(text)
                        result.content += text
                        
                except json.JSONDecodeError:
                    pass
    except urllib.error.URLError as e:
        result.error = f"URLError: {e}"
    except socket.timeout:
        result.error = f"Timeout after {time.time() - start:.1f}s"
    except Exception as e:
        result.error = f"{type(e).__name__}: {e}"
    
    result.duration = time.time() - start
    return result

def openai_stream_request(name, messages, max_tokens=4096):
    """通过 OpenAI /v1/chat/completions 接口发送流式请求"""
    result = StreamResult(name=name)
    payload = {
        "model": MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": True,
    }
    
    url = f"{PROXY_URL}/v1/chat/completions"
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {API_KEY}",
    }
    
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    start = time.time()
    first_token_time = None
    
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            while True:
                line = resp.readline()
                if not line:
                    break
                line = line.decode("utf-8").strip()
                if not line or not line.startswith("data: "):
                    continue
                result.sse_events += 1
                now = time.time()
                if first_token_time:
                    idle = now - first_token_time
                    if idle > 5:
                        result.idle_periods.append(idle)
                first_token_time = now
                
                data_str = line[6:]
                if data_str == "[DONE]":
                    result.finished = True
                    break
                
                try:
                    chunk = json.loads(data_str)
                    text = chunk.get("choices", [{}])[0].get("delta", {}).get("content", "")
                    if text:
                        result.tokens += 1
                        result.chars += len(text)
                        result.content += text
                    tool_calls = chunk.get("choices", [{}])[0].get("delta", {}).get("tool_calls", [])
                    if tool_calls:
                        result.has_tool_use = True
                    sr = chunk.get("choices", [{}])[0].get("finish_reason")
                    if sr:
                        result.stop_reason = sr
                except json.JSONDecodeError:
                    pass
    except Exception as e:
        result.error = f"{type(e).__name__}: {e}"
    
    result.duration = time.time() - start
    return result

def test_basic_stream():
    """Test 1: 基础流式请求 - 确保链路正常"""
    print("Test 1: 基础流式请求")
    messages = [{"role": "user", "content": "Say hello in one word."}]
    result = openai_stream_request("basic", messages, max_tokens=10)
    status = "PASS" if result.tokens > 0 and not result.error else "FAIL"
    print(f"  {status}: {result.tokens} tokens, {result.duration:.1f}s")
    return result

def test_long_stream():
    """Test 2: 长流式请求 - 模拟 Cloud Code 的长回复"""
    print("\nTest 2: 长流式请求 (4096 tokens)")
    messages = [{"role": "user", "content": "Write a very detailed essay about the history of computing. Cover all major milestones from ancient times to modern AI. Include specific dates, names, and technical details. Make it as long as possible."}]
    result = openai_stream_request("long_stream", messages, max_tokens=4096)
    status = "PASS" if result.finished and not result.error else "FAIL"
    print(f"  {status}: {result.tokens} tokens, {result.duration:.1f}s, stop={result.stop_reason}")
    if result.idle_periods:
        print(f"  Idle periods (>5s): {result.idle_periods}")
    return result

def test_tool_use_anthropic():
    """Test 3: Anthropic API 工具调用 - Cloud Code 的核心模式"""
    print("\nTest 3: Anthropic API 工具调用")
    tools = [
        {
            "type": "function",
            "function": {
                "name": "bash",
                "description": "Execute a bash command",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "The command to execute"}
                    },
                    "required": ["command"]
                }
            }
        }
    ]
    messages = [{"role": "user", "content": "Check the current PATH environment variable."}]
    result = anthropic_stream_request("tool_use", messages, tools=tools)
    status = "PASS" if result.has_tool_use else "FAIL"
    print(f"  {status}: tool_use={result.has_tool_use}, tool={result.tool_name}, tokens={result.tokens}")
    return result

def test_conversation_chain():
    """Test 4: 对话链 - 模拟 Cloud Code 的多轮交互"""
    print("\nTest 4: 对话链 (模拟 Cloud Code 多轮交互)")
    messages = []
    
    # Build context
    for i in range(10):
        messages.append({"role": "user", "content": f"Context {i}: This is some technical discussion about deployment, configuration, and system setup. The conversation covers various topics including shell configuration, package management, and runtime environments."})
        messages.append({"role": "assistant", "content": f"Analysis {i}: Based on the context, the system has multiple configuration files and runtime environments. Let me provide a detailed analysis."})
    
    # Final message that should trigger tool use
    messages.append({"role": "user", "content": "帮我查看一下 ~/.bashrc 文件的内容。"})
    
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read",
                "description": "Read a file",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"}
                    },
                    "required": ["path"]
                }
            }
        }
    ]
    
    result = anthropic_stream_request("conversation_chain", messages, tools=tools, max_tokens=4096)
    status = "PASS" if result.has_tool_use else "FAIL"
    print(f"  {status}: tool_use={result.has_tool_use}, tool={result.tool_name}, tokens={result.tokens}")
    print(f"  Content preview: {result.content[:200]}...")
    return result

def test_stream_with_keepalive():
    """Test 5: 长时间流 - 检测 keepalive 行为"""
    print("\nTest 5: 长时间流 (检测 keepalive, 8192 tokens)")
    messages = [{"role": "user", "content": "Write the most comprehensive and detailed guide to building a distributed system from scratch. Cover every aspect: consensus algorithms, fault tolerance, leader election, log replication, consistency models, partition tolerance, CAP theorem, and implementation details. Include code examples, mathematical proofs, and diagrams described in text. Make this extremely long - at least 8000 words."}]
    result = openai_stream_request("long_keepalive", messages, max_tokens=8192)
    status = "PASS" if result.tokens >= 8000 and not result.error else "FAIL"
    print(f"  {status}: {result.tokens} tokens, {result.duration:.1f}s")
    if result.idle_periods:
        print(f"  Idle periods (>5s): {result.idle_periods}")
    if result.error:
        print(f"  Error: {result.error}")
    print(f"  Last 100 chars: {result.content[-100:]}")
    return result

def main():
    print("=" * 60)
    print("Cloud Code 行为模拟测试")
    print("=" * 60)
    
    results = []
    tests = [
        test_basic_stream,
        test_tool_use_anthropic,
        test_long_stream,
        test_conversation_chain,
        test_stream_with_keepalive,
    ]
    
    for test in tests:
        try:
            r = test()
            results.append(r)
        except Exception as e:
            print(f"  EXCEPTION: {e}")
    
    print("\n" + "=" * 60)
    print("汇总:")
    for r in results:
        mark = "+" if not r.error and (r.tokens > 0 or r.has_tool_use) else "-"
        print(f"  [{mark}] {r.name}: {r.tokens} tokens, {r.duration:.1f}s, error={r.error}")
    print("=" * 60)

if __name__ == "__main__":
    main()
