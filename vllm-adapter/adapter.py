#!/usr/bin/env python3
"""Responses API -> Chat Completions adapter for vLLM + Qwen models.

Qwen3 chat templates reject the "developer" message role, but the Codex
app-server sends "developer" through the /v1/responses API. This adapter
translates /v1/responses into /v1/chat/completions against the real vLLM
backend and maps the response back to the Responses format.
"""
import asyncio
import json
import os
import uuid

import aiohttp
from aiohttp import web

BACKEND = os.environ.get("VLLM_BACKEND", "http://127.0.0.1:9070/v1")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "9080"))
VALID_ROLES = {"system", "user", "assistant", "tool"}


def map_role(role: str) -> str:
    if role in ("developer", "system"):
        return "system"
    if role in VALID_ROLES:
        return role
    return "user"


def parse_content(item: dict):
    if item.get("type") in ("reasoning", "function_call", "function_call_output"):
        return None
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in ("output_text", "input_text", "text"):
                parts.append(part.get("text", ""))
        return "".join(parts) or None
    return None


def responses_to_messages(body: dict):
    messages = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})
    items = body.get("input")
    if isinstance(items, str):
        items = [{"type": "message", "role": "user", "content": items}]
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") in ("reasoning", "function_call", "function_call_output"):
            continue
        content = parse_content(item)
        if content is None:
            continue
        messages.append({"role": map_role(item.get("role", "user")), "content": content})
    system_msgs = [m for m in messages if m["role"] == "system"]
    rest = [m for m in messages if m["role"] != "system"]
    if system_msgs:
        merged = "\n\n".join(m["content"] for m in system_msgs)
        messages = [{"role": "system", "content": merged}] + rest
    return messages


def to_responses_object(model: str, message: dict, usage: dict) -> dict:
    msg_id = f"msg_{uuid.uuid4().hex}"
    final_msg = {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [
            {"type": "output_text", "text": message.get("content") or "", "annotations": []}
        ],
    }
    return {
        "id": f"resp_{uuid.uuid4().hex}",
        "object": "response",
        "created_at": 0,
        "model": model,
        "output": [final_msg],
        "status": "completed",
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
        },
    }


def sse_bytes(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


async def stream_chat(response, request, chunk_id, msg_id):
    sent_header = False
    content_buf = []
    while True:
        try:
            raw = await response.content.readline()
        except Exception:
            break
        if not raw:
            break
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data: "):
            continue
        data_str = line[6:]
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if not sent_header:
            sent_header = True
            try:
                await response.write(sse_bytes("response.created", {
                    "type": "response.created",
                    "response": {"id": chunk_id, "object": "response",
                                 "status": "in_progress", "model": chunk.get("model")}}))
                await response.write(sse_bytes("response.output_item.added", {
                    "type": "response.output_item.added", "output_index": 0,
                    "item": {"id": msg_id, "type": "message", "role": "assistant",
                             "status": "in_progress", "content": []}}))
            except Exception:
                return
        choices = chunk.get("choices") or [{}]
        delta = choices[0].get("delta") or {}
        text = delta.get("content")
        if text:
            content_buf.append(text)
            try:
                await response.write(sse_bytes("response.output_text.delta", {
                    "type": "response.output_text.delta", "item_id": msg_id,
                    "output_index": 0, "content_index": 0, "delta": text}))
            except Exception:
                return
        if choices[0].get("finish_reason") == "stop":
            final_msg = {"id": msg_id, "type": "message", "role": "assistant",
                         "status": "completed",
                         "content": [{"type": "output_text",
                                      "text": "".join(content_buf),
                                      "annotations": []}]}
            try:
                await response.write(sse_bytes("response.output_item.done",
                                               {"type": "response.output_item.done",
                                                "output_index": 0, "item": final_msg}))
                await response.write(sse_bytes("response.completed", {
                    "type": "response.completed",
                    "response": {"id": chunk_id, "object": "response",
                                 "status": "completed", "model": chunk.get("model"),
                                 "output": [final_msg],
                                 "usage": {"input_tokens": 0, "output_tokens": 0,
                                           "total_tokens": 0}}}))
            except Exception:
                return
            break


async def handle_responses(request: web.Request) -> web.Response:
    body = await request.json()
    messages = responses_to_messages(body)
    if not messages:
        return web.json_response(
            {"error": {"message": "no mappable input", "type": "invalid_request_error"}},
            status=400)
    payload = {"model": body.get("model"), "messages": messages}
    if "max_output_tokens" in body:
        payload["max_tokens"] = body["max_output_tokens"]
    if body.get("temperature") is not None:
        payload["temperature"] = body["temperature"]

    headers = {"Content-Type": "application/json"}
    auth = request.headers.get("Authorization")
    if auth:
        headers["Authorization"] = auth

    timeout = aiohttp.ClientTimeout(total=600, sock_read=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if body.get("stream"):
            payload["stream"] = True
            async with session.post(f"{BACKEND}/chat/completions", json=payload,
                                    headers=headers) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    return web.Response(text=text, status=resp.status,
                                        content_type="application/json")
                response = web.StreamResponse(status=200,
                                              headers={"Content-Type": "text/event-stream"})
                await response.prepare(request)
                try:
                    await stream_chat(resp, request,
                                      f"resp_{uuid.uuid4().hex}", f"msg_{uuid.uuid4().hex}")
                except Exception:
                    pass
                await response.write_eof()
                return response
        async with session.post(f"{BACKEND}/chat/completions", json=payload,
                                headers=headers) as resp:
            text = await resp.text()
            if resp.status != 200:
                return web.Response(text=text, status=resp.status,
                                    content_type="application/json")
            data = json.loads(text)
            choice = (data.get("choices") or [{}])[0]
            return web.json_response(
                to_responses_object(data.get("model") or body.get("model") or "",
                                    choice.get("message") or {},
                                    data.get("usage") or {}))


async def passthrough(request: web.Request) -> web.Response:
    path = request.match_info.get("path", "")
    backend_path = f"{BACKEND}/{path}" if path else BACKEND
    data = await request.read()
    headers = {"Content-Type": "application/json"}
    auth = request.headers.get("Authorization")
    if auth:
        headers["Authorization"] = auth
    timeout = aiohttp.ClientTimeout(total=600, sock_read=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(request.method, backend_path, data=data,
                                   headers=headers) as resp:
            payload = await resp.read()
            return web.Response(body=payload, status=resp.status,
                                headers={"Content-Type":
                                         resp.headers.get("Content-Type",
                                                          "application/json")})


app = web.Application()
app.router.add_post("/v1/responses", handle_responses)
app.router.add_route("*", "/v1/{path:.*}", passthrough)

if __name__ == "__main__":
    web.run_app(app, host=HOST, port=PORT)
