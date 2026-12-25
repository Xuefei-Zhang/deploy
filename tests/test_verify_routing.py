#!/usr/bin/env python3
"""`verify_routing_check.py` 的回归网。

这条判定的职责是"部署后确认请求真的到了对的后端"。它判错的两种代价：

    假阴性 → 好链路被部署脚本回滚（2026-10-20 生产正在踩）
    假阳性 → 坏链路被放过（dd8738c：代理活着、能出词，但路由到了 Qwen3.5-9B）

所以正反两边都要钉死。
"""
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1] / "deploy-lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from verify_routing_check import classify   # noqa: E402

MODEL = "Qwen3.6-27B-FP8"


def resp(**msg):
    return {"model": MODEL, "choices": [{"message": msg, "finish_reason": "length"}]}


class TestIdentity:
    """层 1：响应自报的 model 必须等于请求的 model。"""

    def test_mismatch_is_fatal_not_warning(self):
        payload = {"model": "Qwen3.5-9B", "choices": [{"message": {"content": "hi"}}]}
        assert classify(payload, MODEL).startswith("MISMATCH")

    def test_match_passes(self):
        assert classify(resp(content="hi"), MODEL) == "OK"

    def test_unknown_served_model_does_not_fail(self):
        # 有些后端不回 model 字段；不能因此判失败
        payload = {"choices": [{"message": {"content": "hi"}}]}
        assert classify(payload, MODEL) == "OK"


class TestProducedOutput:
    """层 2：不看它生成在哪个字段里 —— 只看"有没有生成"。"""

    def test_reasoning_only_is_ok(self):
        """2026-10-20 线上真实响应：content=null，内容全在 reasoning_content。"""
        payload = {
            "model": MODEL,
            "choices": [{"message": {
                "role": "assistant",
                "content": None,
                "reasoning_content": 'We need to respond to user "say',
                "thinking_blocks": [{"type": "thinking", "thinking": "We need"}],
            }, "finish_reason": "length"}],
        }
        assert classify(payload, MODEL) == "OK"

    def test_thinking_blocks_only_is_ok(self):
        assert classify(resp(thinking_blocks=[{"type": "thinking"}]), MODEL) == "OK"

    def test_usage_completion_tokens_only_is_ok(self):
        payload = {"model": MODEL, "choices": [{"message": {}}],
                   "usage": {"completion_tokens": 4}}
        assert classify(payload, MODEL) == "OK"

    def test_truly_empty_is_no_output(self):
        payload = {"model": MODEL, "choices": [{"message": {}}]}
        assert classify(payload, MODEL) == "NO_OUTPUT"

    def test_no_choices_is_no_output(self):
        assert classify({"model": MODEL, "choices": []}, MODEL) == "NO_OUTPUT"


class TestFailures:
    def test_error_payload_is_error(self):
        assert classify({"error": {"message": "No connected db"}}).startswith("ERROR")

    def test_error_message_is_truncated(self):
        out = classify({"error": {"message": "x" * 500}})
        assert len(out) <= 130

    def test_non_dict_is_parse_fail(self):
        assert classify([1, 2, 3]) == "PARSE_FAIL"
