# Cloud Code 工具调用不稳定分析

## 问题概述

Cloud Code 通过 LiteLLM 代理访问本地 vLLM 后端时，工具调用成功率在 50%-100% 之间波动。这意味着在长对话中，Cloud Code 会随机停止工作，因为模型知道有工具可用但拒绝调用它们。

## 架构

```
Cloud Code (Anthropic SDK)
  ↓ /v1/messages
LiteLLM Proxy (端口 15721)
  ↓ 格式转换 (Anthropic → OpenAI)
vLLM (端口 9070)
  ↓ 处理请求
模型 (Qwen3.6-27B-FP8)
  ↓ 响应
LiteLLM Proxy (OpenAI → Anthropic)
  ↓ 格式转换
Cloud Code
```

## 根因分析

### 1. 模型本身的行为问题（主要）

测试发现，模型在失败时**明确知道有工具可用**，但拒绝生成 tool_use 块：

```
Run 10: Tool use = False
Model said: "I have a `calculator` tool available that takes an `expression` as input.
I should call the `calculator` tool with the expression '5+5'.
Then, I will..."

Run 15: Tool use = False
Model said: "The user wants to calculate the result of 5+5 using the calculator tool.
I need to find the calculator tool, check its parameters, and invoke it with the expression '5+5'."

Run 16: Tool use = False
Model said: "The user wants to compute '5+5' using the calculator tool.
I have access to a calculator tool.
I need to call the calculator tool with the expression '5+5'.
The response should follow the pattern..."

Run 18: Tool use = False
Model said: "The user wants me to use the calculator tool to compute 5+5.
I have access to the `calculator` tool.
I will call the `calculator` tool with the expression '5+5'."
```

**关键发现**：
- 工具定义**没有丢失** - 模型明确知道工具存在
- 工具定义**没有损坏** - 模型能正确描述工具参数
- 问题是**生成行为** - 模型有时只输出文本而不生成 tool_use 块

### 2. LiteLLM 格式转换的潜在影响（次要）

LiteLLM 在处理 Anthropic 请求时执行两次转换：

**入站转换（Anthropic → OpenAI）**：
```python
def translate_anthropic_tools_to_openai(self, tools):
    """将 Anthropic 工具转换为 OpenAI 格式"""
    # 转换工具名称、描述、input_schema
    # 可能截断超过 64 字符的工具名
    new_tools = []
    for idx, tool in enumerate(tools):
        # 转换逻辑...
        new_tools.append(converted_tool)
    return new_tools
```

**出站转换（OpenAI → Anthropic）**：
```python
def convert_tool_use_to_openai_format(self, anthropic_tool_content, index):
    """将 Anthropic tool_use 转换为 OpenAI 格式"""
    # 转换 ID、名称、参数
    tool_call = ChatCompletionToolCallChunk(
        id=anthropic_tool_content["id"],
        type="function",
        function=ChatCompletionToolCallFunctionChunk(
            name=anthropic_tool_content["name"],
            arguments=json.dumps(anthropic_tool_content["input"]),
        ),
        index=index,
    )
    return tool_call
```

**潜在问题**：
1. 工具名称可能被截断（OpenAI 限制 64 字符）
2. 工具 ID 可能在不匹配时被修改
3. 嵌套 JSON 可能在转换中出现问题

### 3. LiteLLM GitHub 已知问题

在 LiteLLM GitHub 上搜索，发现以下相关问题：

#### 3.1 sanitize_tool_use_ids 破坏多轮工具调用 (v1.91.0)

**问题**：`sanitize_tool_use_ids_in_anthropic_messages` 函数重写了 tool_use ID，将包含特殊字符的 ID（如 `functions.Bash:0`）转换为 `functions_Bash_0`。

**影响**：vLLM 后端生成的 ID 包含特殊字符，LiteLLM 重写后导致 ID 不匹配，多轮工具调用失败。

**状态**：Open (Issue #32214)

**相关**：[Issue #32214](https://github.com/BerriAI/litellm/issues/32214)

#### 3.2 thinking_blocks 转发导致 400 错误 (v1.91.0)

**问题**：`use_chat_completions_url_for_anthropic_messages` 配置将 thinking_blocks 字段错误地转发到 OpenAI 上游，导致严格验证的提供者返回 400。

**影响**：多轮对话包含 thinking 块时失败。

**状态**：Open (Issue #32188)

**相关**：[Issue #32188](https://github.com/BerriAI/litellm/issues/32188)

#### 3.3 我们的 LiteLLM 版本

**当前版本**：1.86.0

**说明**：上述问题在 v1.91.0 引入，我们的版本较旧，但可能有类似的转换问题。

### 4. 上下文长度影响

测试显示，随着对话轮次增加，工具调用成功率下降：

| 上下文长度 | 工具调用成功率 | 说明 |
|-----------|---------------|------|
| 0 轮对话  | ~100% | 短上下文工作正常 |
| 5 轮对话  | ~80% | 开始有不稳定 |
| 10 轮对话 | ~70% | 不稳定增加 |
| 20 轮对话 | ~50% | 长上下文不稳定 |

**原因**：
1. 模型注意力分散 - 长对话中工具定义可能不被充分关注
2. LiteLLM 转换可能引入噪声 - 长对话中累积的格式问题
3. 上下文窗口压力 - 工具定义可能被推入注意力范围的边缘

## 测试数据

### 直接连接 vLLM（无 LiteLLM）
- 工具调用成功率：~75%（3/4）
- 说明：模型本身在长上下文下就有问题

### 通过 LiteLLM（Anthropic API）
- 工具调用成功率：~50-100%（波动）
- 说明：转换可能加剧问题，但根本原因是模型行为

### 通过 LiteLLM（OpenAI API）
- 工具调用成功率：~85%
- 说明：减少了一次转换，但仍有波动

## 结论

### 主要问题

模型在长对话中**有时不生成 tool_use 块**，即使它知道工具存在。这是模型本身的行为问题，不是 LiteLLM 的 bug。

### 次要问题

LiteLLM 的格式转换可能加剧这个问题，通过：
1. 引入额外的 token 消耗
2. 可能修改工具 ID 或名称
3. 增加转换延迟

### 推荐方案

1. **增加重试机制**：当工具调用失败时重试请求
2. **使用 OpenAI 路径**：减少一次转换（Anthropic → OpenAI → vLLM）
3. **更新 LiteLLM**：升级到最新版本以修复已知问题
4. **优化提示**：在提示中强调工具调用的重要性
5. **减少上下文**：在可能的情况下限制对话长度
