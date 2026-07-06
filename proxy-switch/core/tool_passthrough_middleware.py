"""
Custom middleware to ensure tools are properly passed through
the Anthropic-to-OpenAI conversion in LiteLLM.

This middleware intercepts requests before they are sent to the provider
and ensures that tools are properly formatted and passed through.
"""
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
import json


class ToolPassThroughMiddleware(BaseHTTPMiddleware):
    """
    Custom middleware that ensures tools are properly formatted
    before being sent to the provider.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        # Only intercept Anthropic messages requests
        if request.url.path != "/v1/messages":
            return await call_next(request)

        # Read the request body
        body = await request.body()
        if not body:
            return await call_next(request)

        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return await call_next(request)

        # Check if tools are present
        tools = data.get("tools")
        if not tools:
            return await call_next(request)

        # Ensure tools are properly formatted for OpenAI
        formatted_tools = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue

            # Anthropic format: {name, description, input_schema}
            if "name" in tool and "input_schema" in tool and "function" not in tool:
                # Convert to OpenAI format
                formatted_tool = {
                    "type": "function",
                    "function": {
                        "name": tool.get("name", ""),
                        "description": tool.get("description", ""),
                        "parameters": tool.get(
                            "input_schema",
                            {"type": "object", "properties": {}}
                        ),
                    },
                }
                formatted_tools.append(formatted_tool)
            # Already in OpenAI format
            elif "function" in tool:
                formatted_tools.append(tool)
            # Anthropic Messages format
            elif "type" in tool and tool["type"] == "function":
                formatted_tools.append(tool)

        if formatted_tools:
            data["tools"] = formatted_tools
            # Update the request body
            request._body = json.dumps(data).encode()

        return await call_next(request)
