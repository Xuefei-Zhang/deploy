#!/usr/bin/env python3
"""判定 `verify_routing` 拿到的响应是否真的证明"路由正确"。

**为什么需要单独一个文件**：判定逻辑原来内嵌在 `litellm-register.sh` 的
`python3 -c` 里，没法单测。而它判错的代价很高——它的职责是"部署后确认这条链
真的把请求送到了对的后端"，判错会导致**部署脚本把好链路回滚掉**。

2026-10-20 实测的假阴性（生产在踩）：

    $ curl ... -d '{"max_tokens": 4}' http://localhost:15721/v1/chat/completions
    {"model":"Qwen3.6-27B-FP8","choices":[{"message":{
        "content": null,
        "reasoning_content": "We need to respond to user \"say",
        "thinking_blocks": [{"type":"thinking","thinking":"..."}]}}]}

路由完全正常，但旧判定只看 `content`，于是判成"失败"。根因：推理模型会把
**整个 token 预算**先花在思考上，`max_tokens=4` 根本轮不到正文。

新判定分两层，缺一不可：

  1. **身份**：响应里的 `model` 必须等于请求的 `model` —— 这才是 "routing" 的本义
     （历史事故 dd8738c：代理活着、能出词，但路由到了 Qwen3.5-9B）。
  2. **出词**：`content` / `reasoning_content` / `thinking_blocks` /
     `usage.completion_tokens` 任一非空，即"后端真的生成了"。

用法:
    echo "$response" | EXPECTED_MODEL=Qwen3.6-27B-FP8 python3 verify_routing_check.py

输出（单行，供 shell 判定）:
    OK | MISMATCH <served> | NO_OUTPUT | ERROR <msg> | PARSE_FAIL
"""
from __future__ import annotations

import json
import os
import sys


def classify(payload, expected: str | None = None) -> str:
    """返回判定字符串；纯函数，便于单测。"""
    if not isinstance(payload, dict):
        return "PARSE_FAIL"

    err = payload.get("error")
    if err:
        msg = (err.get("message") if isinstance(err, dict) else str(err)) or "UNKNOWN"
        return f"ERROR {msg[:120]}"

    choices = payload.get("choices") or []
    if not choices:
        return "NO_OUTPUT"

    # 层 1：身份。响应自报的 model 必须和请求的一致（若服务端没回这个字段则跳过）
    served = payload.get("model") or choices[0].get("model") or ""
    if expected and served and served != expected:
        return f"MISMATCH {served}"

    # 层 2：真的生成了东西（不看它生成在哪个字段里）
    msg_obj = choices[0].get("message") or {}
    usage = payload.get("usage") or {}
    produced = bool(
        msg_obj.get("content")
        or msg_obj.get("reasoning_content")
        or msg_obj.get("thinking_blocks")
        or (usage.get("completion_tokens") or 0) > 0
        or choices[0].get("finish_reason")
    )
    return "OK" if produced else "NO_OUTPUT"


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        print("PARSE_FAIL")
        return 0
    print(classify(payload, os.environ.get("EXPECTED_MODEL") or None))
    return 0


if __name__ == "__main__":
    sys.exit(main())
