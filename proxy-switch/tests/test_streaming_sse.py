#!/usr/bin/env python3
"""
CI test — Streaming SSE integrity check.
=========================================

Ensures the LiteLLM proxy chain produces clean Anthropic SSE streams
(no duplicate message_start events). This is the regression test for
Issue #11: OpenAI→Anthropic SSE conversion produced duplicate events.

Runs against the proxy on port 15721. Fails CI if any test fails.

Usage:
    pytest tests/test_streaming_sse.py -v
"""
import json

import pytest
import httpx

PROXY_URL = "http://localhost:15721"
API_KEY = "sk-litellm-proxy"

ANTHROPIC_HEADERS = {
    "Content-Type": "application/json",
    "x-api-key": API_KEY,
    "anthropic-version": "2023-06-01",
}

OPENAI_HEADERS = {
    "Content-Type": "application/json",
    "Authorization": f"Bearer {API_KEY}",
}


def count_sse_events(raw: bytes, event_type: str) -> int:
    """Count occurrences of a specific SSE event type in raw bytes."""
    # Basalt and SGLang use different JSON whitespace. Only the top-level
    # event type counts, never the type of a nested content block.
    count = 0
    for line in raw.splitlines():
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if payload and payload != b"[DONE]" and json.loads(payload).get("type") == event_type:
            count += 1
    return count


def test_count_sse_events_preserves_duplicate_detection():
    raw = (b'data: {"type":"message_start"}\n\n'
           b'data: {"type": "message_start"}\r\n\r\n'
           b'data: {"type":"delta","nested":{"type":"message_start"}}\n\n'
           b'data: [DONE]\n\n')
    assert count_sse_events(raw, "message_start") == 2


class TestAnthropicStreaming:
    """Anthropic Messages API streaming tests."""

    def test_basic_streaming_no_duplicate_message_start(self):
        """Basic streaming request should produce exactly 1 message_start."""
        with httpx.Client(timeout=30) as client:
            with client.stream(
                "POST",
                f"{PROXY_URL}/v1/messages",
                json={
                    "model": "Qwen3.6-27B-FP8",
                    "messages": [{"role": "user", "content": "Say hello in one word."}],
                    "max_tokens": 10,
                    "stream": True,
                },
                headers=ANTHROPIC_HEADERS,
            ) as resp:
                assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
                raw = resp.read()

                ms_count = count_sse_events(raw, "message_start")
                stop_count = count_sse_events(raw, "message_stop")

                assert ms_count == 1, (
                    f"Expected exactly 1 message_start, got {ms_count}. "
                    "Duplicate message_start events break Anthropic SDK in tool_use scenarios."
                )
                assert stop_count >= 1, "Expected at least 1 message_stop"

    def test_streaming_with_system_param(self):
        """Streaming with system parameter should work correctly."""
        with httpx.Client(timeout=30) as client:
            with client.stream(
                "POST",
                f"{PROXY_URL}/v1/messages",
                json={
                    "model": "Qwen3.6-27B-FP8",
                    "system": "You are a helpful assistant.",
                    "messages": [{"role": "user", "content": "Say hi."}],
                    "max_tokens": 10,
                    "stream": True,
                },
                headers=ANTHROPIC_HEADERS,
            ) as resp:
                assert resp.status_code == 200
                raw = resp.read()
                ms_count = count_sse_events(raw, "message_start")
                assert ms_count == 1, f"Expected 1 message_start, got {ms_count}"

    def test_system_message_in_array_extracted(self):
        """System messages in the array should be extracted, not cause 400."""
        with httpx.Client(timeout=30) as client:
            resp = client.post(
                f"{PROXY_URL}/v1/messages",
                json={
                    "model": "Qwen3.6-27B-FP8",
                    "messages": [
                        {"role": "system", "content": "You are helpful."},
                        {"role": "user", "content": "Say hi."},
                    ],
                    # 200: thinking models emit a thinking block before text;
                    # a 10-token budget is fully consumed by thinking.
                    "max_tokens": 200,
                    "stream": False,
                },
                headers=ANTHROPIC_HEADERS,
            )
            assert resp.status_code == 200, (
                f"System message in array should be extracted by hook. "
                f"Got {resp.status_code}: {resp.text[:200]}"
            )
            data = resp.json()
            blocks = data.get("content", [])
            assert any(b.get("type") == "text" for b in blocks), (
                f"Expected a text block, got {[b.get('type') for b in blocks]}"
            )

    def test_system_as_list_of_content_blocks(self):
        """System parameter as a list of content blocks should not crash."""
        with httpx.Client(timeout=30) as client:
            resp = client.post(
                f"{PROXY_URL}/v1/messages",
                json={
                    "model": "Qwen3.6-27B-FP8",
                    "system": [
                        {"type": "text", "text": "You are a helpful assistant."},
                        {"type": "text", "text": "Be concise."},
                    ],
                    "messages": [{"role": "user", "content": "Say hi."}],
                    # 200: thinking models emit a thinking block before text;
                    # a 10-token budget is fully consumed by thinking.
                    "max_tokens": 200,
                    "stream": False,
                },
                headers=ANTHROPIC_HEADERS,
            )
            assert resp.status_code == 200, (
                f"System as list should work. Got {resp.status_code}: {resp.text[:200]}"
            )
            data = resp.json()
            blocks = data.get("content", [])
            assert any(b.get("type") == "text" for b in blocks), (
                f"Expected a text block, got {[b.get('type') for b in blocks]}"
            )

    def test_system_as_list_with_system_in_array(self):
        """System as list + system messages in array should both be handled."""
        with httpx.Client(timeout=30) as client:
            resp = client.post(
                f"{PROXY_URL}/v1/messages",
                json={
                    "model": "Qwen3.6-27B-FP8",
                    "system": [{"type": "text", "text": "You are helpful."}],
                    "messages": [
                        {"role": "system", "content": "Reminder: be concise."},
                        {"role": "user", "content": "Say hi."},
                    ],
                    "max_tokens": 10,
                    "stream": False,
                },
                headers=ANTHROPIC_HEADERS,
            )
            assert resp.status_code == 200, (
                f"System list + array extraction should work. "
                f"Got {resp.status_code}: {resp.text[:200]}"
            )

    def test_tool_use_streaming(self):
        """Tool use streaming should produce clean SSE events."""
        with httpx.Client(timeout=60) as client:
            with client.stream(
                "POST",
                f"{PROXY_URL}/v1/messages",
                json={
                    "model": "Qwen3.6-27B-FP8",
                    "messages": [{"role": "user", "content": "What's the weather in Beijing?"}],
                    "max_tokens": 256,
                    "stream": True,
                    "tools": [{
                        "name": "get_weather",
                        "description": "Get weather for a location",
                        "input_schema": {
                            "type": "object",
                            "properties": {"location": {"type": "string"}},
                            "required": ["location"],
                        },
                    }],
                },
                headers=ANTHROPIC_HEADERS,
            ) as resp:
                assert resp.status_code == 200
                raw = resp.read()
                ms_count = count_sse_events(raw, "message_start")
                stop_count = count_sse_events(raw, "message_stop")
                assert ms_count == 1, f"Expected 1 message_start, got {ms_count}"
                assert stop_count >= 1, "Expected at least 1 message_stop"


class TestOpenAIStreaming:
    """OpenAI API format streaming tests — regression check."""

    def test_openai_non_streaming(self):
        """OpenAI non-streaming should return chat.completion format."""
        with httpx.Client(timeout=30) as client:
            resp = client.post(
                f"{PROXY_URL}/v1/chat/completions",
                json={
                    "model": "Qwen3.6-27B-FP8",
                    "messages": [
                        {"role": "system", "content": "Reply in one word."},
                        {"role": "user", "content": "Hello"},
                    ],
                    # 200: thinking models emit reasoning_content first;
                    # a 10-token budget can leave content empty.
                    "max_tokens": 200,
                    "stream": False,
                },
                headers=OPENAI_HEADERS,
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data.get("object") == "chat.completion"
            content = (
                data.get("choices", [{}])[0].get("message", {}).get("content") or ""
            )
            assert len(content) > 0, "Expected non-empty content"

    def test_openai_streaming(self):
        """OpenAI streaming should return chat.completion.chunk format."""
        with httpx.Client(timeout=30) as client:
            with client.stream(
                "POST",
                f"{PROXY_URL}/v1/chat/completions",
                json={
                    "model": "Qwen3.6-27B-FP8",
                    "messages": [{"role": "user", "content": "Count to 3."}],
                    "max_tokens": 30,
                    "stream": True,
                },
                headers=OPENAI_HEADERS,
            ) as resp:
                assert resp.status_code == 200
                raw = resp.read().decode()
                # Should contain data chunks and [DONE]
                assert "data:" in raw, "Expected SSE data lines"
                assert "[DONE]" in raw, "Expected [DONE] terminator"


class TestMultiTurn:
    """Multi-turn conversation tests."""

    def test_tool_result_passthrough(self):
        """Multi-turn with tool results should work end-to-end."""
        with httpx.Client(timeout=30) as client:
            resp = client.post(
                f"{PROXY_URL}/v1/messages",
                json={
                    "model": "Qwen3.6-27B-FP8",
                    "messages": [
                        {"role": "user", "content": "What is 2+2?"},
                        {
                            "role": "assistant",
                            "content": [
                                {"type": "text", "text": "Let me calculate."},
                                {
                                    "type": "tool_use",
                                    "id": "tool_1",
                                    "name": "calc",
                                    "input": {"expr": "2+2"},
                                },
                            ],
                        },
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "tool_1",
                                    "content": "4",
                                }
                            ],
                        },
                    ],
                    # 300: thinking models emit a thinking block before text;
                    # a small budget can be fully consumed by thinking.
                    "max_tokens": 300,
                    "stream": False,
                },
                headers=ANTHROPIC_HEADERS,
            )
            assert resp.status_code == 200, f"Got {resp.status_code}: {resp.text[:200]}"
            data = resp.json()
            blocks = data.get("content", [])
            assert any(b.get("type") == "text" for b in blocks), (
                f"Expected a text block, got {[b.get('type') for b in blocks]}"
            )
