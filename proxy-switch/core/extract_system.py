"""
LiteLLM pre-call hook — extract system messages from messages array.
=====================================================================

When using `anthropic/` prefix, LiteLLM sends requests to vLLM's
/v1/messages endpoint which strictly follows the Anthropic API spec:
messages array only accepts 'user' and 'assistant' roles.

Claude Code (and other clients) insert system role messages between
tool_use/tool_result pairs. This hook extracts those system messages
into the `system` parameter before the request reaches vLLM.

Usage in litellm-proxy-config.yaml:
    litellm_settings:
        callbacks: ["extract_system"]

    general_settings:
        extract_system_hook_path: "/home/xuefeiz2/deploy/proxy-switch/core/extract_system.py"
"""
from typing import Literal, Optional

from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy.proxy_server import DualCache, UserAPIKeyAuth
from litellm.types.utils import CallTypesLiteral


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
                filtered_messages.append(msg)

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
