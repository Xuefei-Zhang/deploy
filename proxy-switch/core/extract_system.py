"""
LiteLLM pre-call hook — extract system messages from messages array.
=====================================================================

When using `anthropic/` prefix, LiteLLM sends requests to vLLM's
/v1/messages endpoint which strictly follows the Anthropic API spec:
messages array only accepts 'user' and 'assistant' roles.

Claude Code (and other clients) insert system role messages between
tool_use/tool_result pairs. This hook extracts those system messages
into the `system` parameter before the request reaches vLLM.

It also normalizes empty/whitespace-only text content in user/assistant
messages. LiteLLM unconditionally rewrites such content to
"[System: Empty message content sanitised to satisfy protocol]" for every
anthropic/ request (litellm_core_utils/prompt_templates/factory.py).
vLLM accepts empty content, so that rewrite is pure context pollution:
the placeholder text leaks into the conversation history and the model
starts echoing it. By fixing the content first, the sanitizer never fires.

Usage in litellm-proxy-config.yaml:
    litellm_settings:
        callbacks: ["extract_system"]

    general_settings:
        extract_system_hook_path: "/home/xuefeiz2/deploy/proxy-switch/core/extract_system.py"
"""
from typing import Any, Dict, List, Optional

from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy.proxy_server import DualCache, UserAPIKeyAuth
from litellm.types.utils import CallTypesLiteral

# Minimal, non-whitespace placeholder for a message whose only content was an
# empty text block. Must be non-whitespace so LiteLLM's sanitizer (which checks
# `content.strip()`) leaves it alone, but visually neutral so it does not
# pollute the conversation like the sanitizer's long placeholder text.
_EMPTY_CONTENT_PLACEHOLDER = "·"


def _normalize_empty_content(msg: Dict[str, Any]) -> Dict[str, Any]:
    """Replace empty text content with a benign non-empty placeholder.

    - Empty/whitespace string content → single neutral marker.
    - Content arrays → drop empty text blocks, keep thinking/tool_use blocks;
      if nothing remains, fall back to the marker.

    Non-empty content is returned untouched (shallow-copied only when we need
    to change it, so the original request object is not mutated in place).
    """
    content = msg.get("content")

    if isinstance(content, str):
        if content.strip():
            return msg
        new_msg = dict(msg)
        new_msg["content"] = _EMPTY_CONTENT_PLACEHOLDER
        return new_msg

    if isinstance(content, list):
        new_blocks: List[Any] = []
        changed = False
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                if isinstance(text, str) and text.strip():
                    new_blocks.append(block)
                else:
                    # Drop the empty text block — vLLM accepts its absence.
                    changed = True
            else:
                new_blocks.append(block)

        if not changed:
            return msg

        new_msg = dict(msg)
        if new_blocks:
            new_msg["content"] = new_blocks
        else:
            # All blocks were empty text — use the neutral marker so the
            # message still has non-empty content.
            new_msg["content"] = _EMPTY_CONTENT_PLACEHOLDER
        return new_msg

    return msg


class ExtractSystemHook(CustomLogger):
    """
    Pre-call hook: extract system role messages into the 'system' parameter.

    Input:
        messages: [
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "system", "content": "Reminder: be concise."},  ← tool_use interjection
            {"role": "user", "content": "continue"},
        ]

    Output:
        system: "You are helpful.\n\nReminder: be concise."
        messages: [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "user", "content": "continue"},
        ]
    """

    def __init__(self):
        pass

    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: dict,
        call_type: CallTypesLiteral,
    ):
        messages = data.get("messages", [])
        if not messages:
            return data

        # Extract system messages
        system_parts = []
        filtered_messages = []

        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "system":
                content = msg.get("content", "")
                if content:
                    # Handle both string content and array content (tool_result style)
                    if isinstance(content, str):
                        system_parts.append(content)
                    elif isinstance(content, list):
                        # Array of content blocks — extract text parts
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                system_parts.append(block.get("text", ""))
            else:
                # Normalize empty content so LiteLLM's unconditional sanitizer
                # does not inject "[System: Empty message content ...]".
                filtered_messages.append(_normalize_empty_content(msg))

        # Set system parameter if we extracted anything
        if system_parts:
            existing_system = data.get("system", "")
            extracted = "\n\n".join(system_parts)

            if existing_system:
                if isinstance(existing_system, str):
                    combined = existing_system + "\n\n" + extracted
                elif isinstance(existing_system, list):
                    # Anthropic API allows system as a list of content blocks
                    # Convert existing list to text, then combine
                    existing_text = []
                    for block in existing_system:
                        if isinstance(block, dict) and block.get("type") == "text":
                            existing_text.append(block.get("text", ""))
                        elif isinstance(block, str):
                            existing_text.append(block)
                    combined = "\n\n".join(existing_text + system_parts)
                else:
                    combined = extracted
            else:
                combined = extracted

            data["system"] = combined

        # Replace messages with filtered version
        data["messages"] = filtered_messages

        return data

    # Required stubs for LiteLLM callback interface
    async def async_post_call_success_hook(
        self,
        data: dict,
        user_api_key_dict: UserAPIKeyAuth,
        response,
    ):
        pass

    async def async_post_call_failure_hook(
        self,
        request_data: dict,
        original_exception: Exception,
        user_api_key_dict: UserAPIKeyAuth,
        traceback_str: Optional[str] = None,
    ):
        pass

    async def async_post_call_streaming_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        response: str,
    ):
        pass


# Instance required by LiteLLM
proxy_handler_instance = ExtractSystemHook()
