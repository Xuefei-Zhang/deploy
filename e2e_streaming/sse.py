"""
SSE parsing infrastructure — shared across Anthropic and OpenAI tests.

Parses raw SSE bytes into structured event lists. Each API has its own
event format, so separate parsers are provided.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from typing import Optional


# ── Anthropic SSE ──────────────────────────────────────────────

def parse_anthropic_sse(raw: bytes) -> list[dict]:
    """Parse raw SSE bytes into a list of typed event dicts (Anthropic format).

    Anthropic SSE uses:
        event: <type>
        data: <json>
    """
    events: list[dict] = []
    text = raw.decode("utf-8", errors="replace")
    _event_type: str = ""
    for line in text.split("\n"):
        if not line.strip():
            continue
        if line.startswith("event: "):
            _event_type = line[7:].strip()
        elif line.startswith("data: "):
            data_str = line[6:]
            try:
                data = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            data.setdefault("type", _event_type)
            events.append(data)
    return events


# ── OpenAI SSE ─────────────────────────────────────────────────

def parse_openai_sse(raw: bytes) -> list[dict]:
    """Parse raw SSE bytes into a list of chunk dicts (OpenAI format).

    OpenAI SSE uses:
        data: <json>
    with a final `data: [DONE]` sentinel.
    """
    chunks: list[dict] = []
    text = raw.decode("utf-8", errors="replace")
    for line in text.split("\n"):
        if not line.startswith("data: "):
            continue
        data_str = line[6:].strip()
        if data_str == "[DONE]":
            chunks.append({"done": True})
            continue
        try:
            chunks.append(json.loads(data_str))
        except json.JSONDecodeError:
            continue
    return chunks


# ── Shared analysis ────────────────────────────────────────────

def concatenate_text_from_events(events: list[dict]) -> str:
    """Extract and concatenate text content from Anthropic content_block_delta events."""
    parts: list[str] = []
    for ev in events:
        if ev.get("type") == "content_block_delta":
            delta_type = ev.get("delta", {}).get("type")
            if delta_type == "text_delta":
                parts.append(ev["delta"].get("text", ""))
    return "".join(parts)


def concatenate_text_from_chunks(chunks: list[dict]) -> str:
    """Extract and concatenate text content from OpenAI SSE chunks."""
    parts: list[str] = []
    for chunk in chunks:
        if chunk.get("done"):
            continue
        try:
            content = chunk["choices"][0]["delta"].get("content", "")
            if content:
                parts.append(content)
        except (KeyError, IndexError):
            continue
    return "".join(parts)


@dataclass
class StreamAnalysis:
    """Structural analysis of an SSE stream (API-agnostic)."""
    api: str = ""                     # "anthropic" or "openai"
    event_count: int = 0
    has_start: bool = False
    has_stop: bool = False
    stop_reason: Optional[str] = None
    text_content: Optional[str] = None
    text_length: int = 0
    has_tool_use: bool = False
    tool_calls: list[dict] = field(default_factory=list)
    event_types: list[str] = field(default_factory=list)
    start_event_count: int = 0        # number of message_start events (should be 1)

    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    @property
    def is_complete(self) -> bool:
        return self.has_start and self.has_stop


def analyze_anthropic_stream(events: list[dict]) -> StreamAnalysis:
    """Analyze an Anthropic SSE event stream for completeness."""
    analysis = StreamAnalysis(
        api="anthropic",
        event_count=len(events),
        event_types=[e.get("type", "unknown") for e in events],
    )

    for ev in events:
        etype = ev.get("type", "")
        if etype == "message_start":
            analysis.has_start = True
            analysis.start_event_count += 1
        elif etype == "message_stop":
            analysis.has_stop = True
        elif etype == "message_delta":
            delta = ev.get("delta", {})
            analysis.stop_reason = delta.get("stop_reason")
        elif etype == "content_block_delta":
            delta = ev.get("delta", {})
            if delta.get("type") == "text_delta":
                text = delta.get("text", "")
                analysis.text_content = (analysis.text_content or "") + text
                analysis.text_length += len(text)
        elif etype == "tool_use":
            analysis.has_tool_use = True
            analysis.tool_calls.append(ev)

    return analysis


def analyze_openai_stream(chunks: list[dict]) -> StreamAnalysis:
    """Analyze an OpenAI SSE chunk stream for completeness."""
    analysis = StreamAnalysis(
        api="openai",
        event_count=len(chunks),
    )
    analysis.has_start = True  # OpenAI doesn't have a distinct start event

    for chunk in chunks:
        if chunk.get("done"):
            analysis.has_stop = True
            continue
        try:
            delta = chunk["choices"][0]["delta"]
            content = delta.get("content", "")
            if content:
                analysis.text_content = (analysis.text_content or "") + content
                analysis.text_length += len(content)

            tool_calls = delta.get("tool_calls", [])
            if tool_calls:
                analysis.has_tool_use = True
                for tc in tool_calls:
                    analysis.tool_calls.append(tc)

            finish_reason = chunk["choices"][0].get("finish_reason")
            if finish_reason:
                analysis.stop_reason = finish_reason
                analysis.has_stop = True
        except (KeyError, IndexError):
            continue

    return analysis
