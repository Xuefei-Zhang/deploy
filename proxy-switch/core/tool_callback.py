"""
Custom callback to ensure tools are properly passed through
the Anthropic-to-OpenAI conversion in LiteLLM.
"""
import litellm
from litellm.proxy.utils import PrismaClient


class ToolSanitizationCallback(litellm.integrations.CustomLogger.CustomLogger):
    """
    Custom callback that ensures tools are properly formatted
    before being sent to the provider.
    """
    
    def __init__(self):
        super().__init__()
    
    def pre_call_hook(self, kwargs, response, user, team_id):
        """
        Hook called before the request is made to the provider.
        
        This ensures tools are properly formatted for the Anthropic-to-OpenAI conversion.
        """
        # Check if this is an Anthropic messages request
        model = kwargs.get("model", "")
        if model.startswith("claude-"):
            # Check if tools are present
            tools = kwargs.get("tools")
            if tools:
                # Ensure tools are properly formatted
                formatted_tools = []
                for tool in tools:
                    if isinstance(tool, dict):
                        # Anthropic format: {name, description, input_schema}
                        if "name" in tool and "input_schema" in tool:
                            # Convert to OpenAI format
                            formatted_tool = {
                                "type": "function",
                                "function": {
                                    "name": tool.get("name", ""),
                                    "description": tool.get("description", ""),
                                    "parameters": tool.get("input_schema", {"type": "object", "properties": {}})
                                }
                            }
                            formatted_tools.append(formatted_tool)
                        # Already in OpenAI format
                        elif "function" in tool:
                            formatted_tools.append(tool)
                        # Anthropic Messages format
                        elif "type" in tool and tool["type"] == "function":
                            formatted_tools.append(tool)
                
                if formatted_tools:
                    kwargs["tools"] = formatted_tools
        
        return kwargs


# Initialize the callback
tool_callback = ToolSanitizationCallback()
