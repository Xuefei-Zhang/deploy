# Mac 端 Streaming 断流诊断 — 测试需求

> 生成时间: 2026-07-24
> 目标: 确认 Mac 端 Claude Code 是否出现 streaming 断流，定位与 Linux 的差异

---

## 背景

**问题**: 本地 Linux 服务器上，当 Claude Code 通过 LiteLLM 代理访问 vLLM 模型时，SSE 流中出现重复的 `message_start` 事件（2 个而非 1 个），导致 Anthropic SDK 在某些场景下静默断流（约 50% 概率，尤其 tool_use 场景）。

**已知事实**:
- Mac 端和 Linux 端使用**同一个 LiteLLM 实例**（Linux 侧 :15721）
- 两条链路的 SSE 流中**都有**重复 `message_start` 事件
- 但 Mac 端**似乎没有**出现断流

**需要确认**: Mac 端到底有没有断流？如果有，频率如何？如果没有，为什么？

---

## 链路对比

```
Mac 链路:
  Claude Code (v2.1.179)
    → headroom (:8787)        ← Token 压缩, Context Cache
    → cc-switch-mac-proxy (:15721)  ← 模型名映射, passthrough
    → Tailscale (WireGuard)
    → LiteLLM (:15721)        ← Anthropic→OpenAI 格式转换
    → vLLM (:9070)            ← 模型推理

Linux 链路:
  Claude Code (hc 启动)
    → (settings.json 直连 :15721, 跳过 headroom)
    → LiteLLM (:15721)
    → vLLM (:9070)
```

**关键差异**:
1. Mac 经过 headroom，Linux 直连 LiteLLM
2. Mac 经过 cc-switch-mac-proxy，Linux 没有
3. Mac 经过 Tailscale，Linux 不走隧道
4. Mac 的 `ANTHROPIC_BASE_URL` 指向 :8787，Linux 指向 :15721

---

## 测试 1: 确认 Mac 端是否有断流

### 1A. 日常使用观察

在 Mac 上用 `c` 或 `hc` 启动 Claude Code，执行以下操作：

1. **简单对话** — 发 10 条普通消息，观察是否全部正常返回
2. **长输出** — 让 Claude Code 写一段 1000+ 字的代码，观察是否完整
3. **Tool use** — 让 Claude Code 执行文件读取、命令执行等工具调用，观察 tool_use/tool_result 循环是否完整走完
4. **多轮 tool use** — 连续 5+ 轮工具调用，观察是否在中途卡住

**记录**: 每类操作的成功率（如 10/10, 8/10 等）

### 1B. 自动化 SSE 流测试

在 Mac 终端运行以下 Python 脚本，对比各层路径的 SSE 事件：

```python
#!/usr/bin/env python3
"""Mac 端 SSE 流诊断 — 对比各层路径"""
import httpx, json, sys

try:
    import httpx
except ImportError:
    print("pip install httpx")
    sys.exit(1)

tool_def = {
    "name": "get_weather",
    "description": "Get weather for a location",
    "input_schema": {
        "type": "object",
        "properties": {"location": {"type": "string"}},
        "required": ["location"],
    },
}

def test_path(name, base_url, api_key, use_tools=False):
    print(f"\n{'='*60}")
    print(f"  {name}")
    print(f"  URL: {base_url}")
    print(f"{'='*60}")

    payload = {
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "Say hi in one word."}],
        "max_tokens": 5,
        "stream": True,
    }
    if use_tools:
        payload["messages"][0]["content"] = "What's the weather in Beijing?"
        payload["tools"] = [tool_def]
        payload["max_tokens"] = 512

    try:
        with httpx.Client(base_url=base_url, timeout=60) as c:
            with c.stream("POST", "/v1/messages", json=payload, headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }) as resp:
                if resp.status_code != 200:
                    print(f"  HTTP {resp.status_code}: {resp.read().decode()[:200]}")
                    return
                raw = resp.read().decode()

        events = []
        current_event = ""
        for line in raw.split("\n"):
            if line.startswith("event: "):
                current_event = line[7:].strip()
            elif line.startswith("data: "):
                events.append(current_event)

        counts = {}
        for e in events:
            counts[e] = counts.get(e, 0) + 1

        print(f"  Total events: {len(events)}")
        print(f"  Event counts: {counts}")
        ms = counts.get("message_start", 0)
        print(f"  message_start: {ms} {'✗ DUPLICATE!' if ms != 1 else '✓ OK'}")
        print(f"  message_stop:  {counts.get('message_stop', 0)}")

        # Show first 3 message_start data payloads for comparison
        current_event = ""
        ms_count = 0
        for line in raw.split("\n"):
            if line.startswith("event: "):
                current_event = line[7:].strip()
            elif line.startswith("data: ") and current_event == "message_start":
                ms_count += 1
                data = json.loads(line[6:])
                msg_id = data.get("message", {}).get("id", "N/A")
                print(f"    message_start #{ms_count}: id={msg_id}")
                if ms_count >= 3:
                    break

    except Exception as e:
        print(f"  ERROR: {e}")


# ── Test all paths ──
print("=== Basic Stream (no tools) ===")
test_path("headroom (:8787)", "http://127.0.0.1:8787", "sk-litellm-proxy")
test_path("cc-switch-mac (:15721)", "http://127.0.0.1:15721", "sk-litellm-proxy")

# If Tailscale is available, test direct to Linux LiteLLM
try:
    test_path("Linux LiteLLM via Tailscale", "http://100.64.62.82:15721", "sk-litellm-proxy")
except:
    print("\n[SKIP] Linux LiteLLM via Tailscale — not reachable")

print("\n=== Tool Use Stream ===")
test_path("headroom (:8787) + tools", "http://127.0.0.1:8787", "sk-litellm-proxy", use_tools=True)
test_path("cc-switch-mac (:15721) + tools", "http://127.0.0.1:15721", "sk-litellm-proxy", use_tools=True)

print("\n=== Done ===")
```

**运行方式**:
```bash
python3 mac-sse-diagnostic.py
```

**期望输出**: 各路径的 `message_start` 计数和事件序列

---

## 测试 2: 确认 cc-switch-mac-proxy 的行为

### 2A. 检查 cc-switch-mac-proxy 源码

Mac 上的 `cc-switch-mac-proxy.py` 位于 `~/proj/agent_config/proxies/`。

**重点检查**:
1. 它是否对请求体做了任何修改（特别是 model 名映射）？
2. 它是否对响应流做了任何处理（SSE 过滤、缓冲、去重）？
3. 它的上游地址是什么？（`http://100.64.62.82:15721`？）

### 2B. 绕过 cc-switch-mac 直连 LiteLLM

临时修改 Claude Code 配置，跳过 cc-switch-mac，直连 Linux LiteLLM：

```bash
# 临时设置环境变量，绕过 cc-switch-mac
ANTHROPIC_BASE_URL=http://100.64.62.82:15721 claude --dangerously-skip-permissions
```

然后重复测试 1A 的操作（简单对话、长输出、tool use），观察断流情况。

---

## 测试 3: 确认 headroom 的行为

### 3A. 检查 headroom 是否修改了 SSE 流

在 Mac 上运行 headroom 的 stats：

```bash
headroom doctor
headroom proxy --stats   # 如果有这个子命令
```

### 3B. 绕过 headroom 直连 cc-switch-mac

```bash
# 临时跳过 headroom，直连 cc-switch-mac
ANTHROPIC_BASE_URL=http://127.0.0.1:15721 claude --dangerously-skip-permissions
```

然后重复测试 1A 的操作，观察断流情况。

---

## 测试 4: Claude Code SDK 的断流行为

### 4A. 检查 Claude Code 版本和日志

```bash
# Claude Code 版本
claude version

# 检查 Claude Code 日志（如果有的话）
ls -la ~/Library/Application\ Support/com.anthropic.claude-code/logs/ 2>/dev/null
# 或
find ~ -name "*.claude-code*" -path "*/logs/*" 2>/dev/null | head -5
```

### 4B. 模拟 Anthropic SDK 的 SSE 解析

用 Python 模拟 Anthropic SDK 对 SSE 流的解析，看重复 `message_start` 是否真的导致断流：

```python
#!/usr/bin/env python3
"""模拟 Anthropic SDK 对 SSE 流的解析行为"""
import httpx, json

def simulate_anthropic_sdk_stream(base_url, api_key):
    """模拟 Anthropic SDK 如何解析 SSE 流"""
    with httpx.Client(base_url=base_url, timeout=60) as c:
        with c.stream("POST", "/v1/messages", json={
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "Say hi in one word."}],
            "max_tokens": 5,
            "stream": True,
        }, headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }) as resp:
            raw = resp.read().decode()

    # 模拟 SDK 的事件处理
    events = []
    current_event = ""
    for line in raw.split("\n"):
        if line.startswith("event: "):
            current_event = line[7:].strip()
        elif line.startswith("data: "):
            data = json.loads(line[6:])
            etype = data.get("type", current_event)
            events.append(etype)

    # 检查 SDK 可能的断流条件
    ms_count = events.count("message_start")
    stop_count = events.count("message_stop")

    print(f"Events: {events}")
    print(f"message_start count: {ms_count}")
    print(f"message_stop count: {stop_count}")

    if ms_count > 1:
        print(f"\n⚠ WARNING: {ms_count} message_start events detected!")
        print("  Anthropic SDK may treat the second message_start as stream termination.")
        print("  This is the suspected root cause of silent stream breaks.")
    else:
        print("\n✓ Stream structure looks normal.")

# Test both paths
print("=== headroom path ===")
simulate_anthropic_sdk_stream("http://127.0.0.1:8787", "sk-litellm-proxy")
print("\n=== cc-switch-mac path ===")
simulate_anthropic_sdk_stream("http://127.0.0.1:15721", "sk-litellm-proxy")
```

---

## 测试 5: 实际 Claude Code 会话测试

### 5A. 用 Claude Code 实际对话并观察

```bash
# 启动 Claude Code（经过 headroom）
hc

# 在对话中执行以下操作：
# 1. 发送一条简单消息 "hi"
# 2. 发送一条长消息 "write a 1000-word essay about HTTP keep-alive"
# 3. 让 Claude Code 读取一个文件
# 4. 让 Claude Code 执行一个命令
# 5. 连续多轮工具调用
```

**观察要点**:
- 每次回复是否完整？
- 是否有中途卡住的情况？
- 卡住时终端是否有错误提示？
- 卡住后是否还能继续输入？

### 5B. 检查 Claude Code 的 HTTP 请求

在 Mac 上安装并运行 Charles Proxy 或 mitmproxy，捕获 Claude Code 发出的 HTTP 请求和收到的 SSE 响应，保存为 HAR 文件。

或者用 `tcpdump` 抓包：

```bash
sudo tcpdump -i any -w /tmp/claude-traffic.pcap 'port 8787 or port 15721'
# 然后在 Claude Code 中执行几次对话
# 停止抓包后分析 pcap
```

---

## 需要收集的数据

请将以下结果汇总后发回：

1. **[ ]** 测试 1A 的日常使用观察结果（断流频率）
2. **[ ]** 测试 1B 的 SSE 事件计数（各路径的 message_start 数量）
3. **[ ]** 测试 2A 的 cc-switch-mac-proxy 源码关键片段（请求/响应处理部分）
4. **[ ]** 测试 2B 绕过 cc-switch-mac 后的断流情况
5. **[ ]** 测试 3B 绕过 headroom 后的断流情况
6. **[ ]** 测试 4B 的 SDK 模拟解析结果
7. **[ ]** 测试 5A 的实际会话观察
8. **[ ]** Claude Code 版本 (`claude version`)
9. **[ ]** headroom 版本 (`headroom --version`)

---

## 快速诊断命令（一键运行）

```bash
# 快速检查各层路径的 SSE 事件
python3 -c "
import httpx, json

def check(url, label):
    with httpx.Client(base_url=url, timeout=30) as c:
        with c.stream('POST', '/v1/messages', json={
            'model': 'claude-sonnet-4-6',
            'messages': [{'role': 'user', 'content': 'hi'}],
            'max_tokens': 5, 'stream': True,
        }, headers={'Content-Type': 'application/json', 'x-api-key': 'sk-litellm-proxy', 'anthropic-version': '2023-06-01'}) as r:
            raw = r.read().decode()
    ms = raw.count('\"type\": \"message_start\"')
    ms2 = raw.count('\"type\": \"message_start\"')
    print(f'{label}: message_start={ms} {\"✗\" if ms != 1 else \"✓\"} events={raw.count(\"event:\")}')

check('http://127.0.0.1:8787', 'headroom')
check('http://127.0.0.1:15721', 'cc-switch-mac')
try:
    check('http://100.64.62.82:15721', 'Linux-direct')
except: print('Linux-direct: unreachable')
"
```

---

## 预期结果与后续行动

| Mac 测试结果 | 含义 | 后续 |
|---|---|---|
| Mac 也有重复事件 + 也有断流 | 问题确认，修复方案 A 直接适用 | 实施方案 A（anthropic/ 前缀 + system 提取） |
| Mac 有重复事件 + 不断流 | cc-switch-mac 或 headroom 在 SDK 层面做了兼容 | 深入分析 cc-switch-mac 源码 |
| Mac 无重复事件 | cc-switch-mac 做了 SSE 去重 | 复制 cc-switch-mac 的去重逻辑到 Linux |
| Mac 无重复事件 + 无断流 | cc-switch-mac 完全改变了链路行为 | 分析 cc-switch-mac 的请求修改逻辑 |
