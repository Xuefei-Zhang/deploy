# Claude Code 请求链路追踪

> 从终端输入 `c` 到 AI 返回完整响应的整条链路  
> 基于本机实际部署 (2026-07-24)

---

## 总览

```
┌─────────────────────────────────────────────────────────────────────────────────────┐
│  用户终端 (Mac)                                                                        │
│                                                                                       │
│  $ c  ← alias: claude --dangerously-skip-permissions                                  │
│   │                                                                                   │
│   ├─ fnm shim → Node.js v24.15.0                                                      │
│   ├─ claude.exe (com.anthropic.claude-code, v2.1.179)                                 │
│   │   └─ 加载 ~/.claude/settings.json                                                  │
│   │       ANTHROPIC_BASE_URL = http://127.0.0.1:8787                                  │
│   │       ANTHROPIC_AUTH_TOKEN = sk-litellm-proxy                                     │
│   │                                                                                   │
│   └─ OMP harness (oh-my-pi v17.0.6)                                                   │
│       └─ bun runtime, ~/.omp/agent/config.yml → tailscale-vllm/Qwen3.6-27B-FP8       │
│                                                                                       │
├──────────────────────────────────────────────────────────────────────────────────────┤
│  本机代理层 (Mac)                                                                       │
│                                                                                       │
│  headroom proxy  :8787  (PID 1053, headroom-ai)                                      │
│  ┌──────────────────────────────────────────────────┐                                │
│  │ Token 压缩 · Context Cache · Prefix Cache 优化    │                                │
│  └──────────────────────────────────────────────────┘                                │
│                    ↕ port 8787 → 15721                                               │
│  cc-switch-mac-proxy  :15721  (PID 1071, aiohttp)                                    │
│  ┌──────────────────────────────────────────────────┐                                │
│  │ claude-* 模型名 → Qwen3.6-27B-FP8 映射           │                                │
│  │ Anthropic Messages API 格式直通 (passthrough)      │                                │
│  │ Circuit breaker 保护                             │                                │
│  └──────────────────────────────────────────────────┘                                │
│                    ↕ Tailscale MagicDNS                                                │
├──────────────────────────────────────────────────────────────────────────────────────┤
│  远程服务 (Linux, 100.64.62.82 via Tailscale)                                          │
│                                                                                       │
│  cc-switch-proxy  :15721  (PID 15734, LiteLLM)                                       │
│  ┌──────────────────────────────────────────────────┐                                │
│  │ 模型路由:                                                                                  │
│  │   Qwen3.6-27B-FP8 → openai/Qwen3.6-27B-FP8 → localhost:9070 │                                │
│  │   claude-*      → openai/Qwen3.6-27B-FP8 → localhost:9070 │                                │
│  │   *             → openai/Qwen3.6-27B-FP8 → localhost:9070 │                                │
│  │ Prometheus callbacks, 600s timeout, 2 retries      │                                │
│  └──────────────────────────────────────────────────┘                                │
│                    ↕ localhost                                                         │
│  vLLM  :9070  (PID 6659)                                                              │
│  ┌──────────────────────────────────────────────────┐                                │
│  │ Qwen3.6-27B-FP8 (FP8 quantization)               │                                │
│  │ GPU memory 70%, KV cache fp8, max 262K context   │                                │
│  │ Triton attention, prefix caching, chunked prefill│                                │
│  └──────────────────────────────────────────────────┘                                │
└─────────────────────────────────────────────────────────────────────────────────────┘
```

---

## 详细链路

### Phase 1: 启动 (Terminal → Claude Code)

**触发**: 用户在终端输入 `c`

```
.zshrc:148  alias c='claude --dangerously-skip-permissions '
```

1. **Shell 解析**: zsh 展开 alias → 执行 `claude --dangerously-skip-permissions`
2. **fnm shim**: `claude` 被 fnm (Fast Node Manager) 拦截
   - 实际路径: `~/.local/state/fnm_multishells/.../bin/claude`
   - 指向: `~/.local/share/fnm/node-versions/v24.15.0/installation/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe`
3. **Node.js 运行时**: fnm 管理 Node.js v24.15.0
4. **claude.exe**: 官方 Anthropic 预编译 Mach-O binary (arm64)
   - Bundle ID: `com.anthropic.claude-code`
   - 版本: `2.1.179`
   - `--dangerously-skip-permissions` 跳过危险操作确认

### Phase 2: 初始化 (Configuration Loading)

Claude Code 启动后加载配置:

```
~/.claude/settings.json
├── env.ANTHROPIC_BASE_URL  = "http://127.0.0.1:8787"   ← 关键: 指向本地代理
├── env.ANTHROPIC_AUTH_TOKEN = "sk-litellm-proxy"
├── env.ANTHROPIC_MODEL      = "Qwen3.6-27B-FP8"
├── env.ANTHROPIC_DEFAULT_SONNET_MODEL = "Qwen3.6-27B-FP8"
├── env.ANTHROPIC_DEFAULT_OPUS_MODEL  = "Qwen3.6-27B-FP8"
├── env.ANTHROPIC_DEFAULT_HAIKU_MODEL = "Qwen3.6-27B-FP8"
├── env.API_TIMEOUT_MS        = "3000000"  (50分钟)
├── env.CLAUDE_TERMINAL       = "kaku"
├── hooks                     = 完整钩子系统 (PreToolUse, PostToolUse, etc.)
└── skipDangerousModePermissionPrompt = true
```

**OMP 增强层** 同时初始化:
- OMP binary: `~/.bun/bin/omp` (Bun script, `@oh-my-pi/pi-coding-agent`, v17.0.6)
- 配置: `~/.omp/agent/config.yml` → `modelRoles.default = tailscale-vllm/Qwen3.6-27B-FP8`
- 模型定义: `~/.omp/agent/models.yml` → `tailscale-vllm` provider → `http://100.64.62.82:15721/v1`

OMP 初始化阶段日志:
- 加载 TTSR 规则 (TypeScript/Rust/Go 代码质量规则)
- 扫描 MCP servers (context7, deepwiki, ast-grep, firebase, github...)
- 模型发现: 尝试 ollama, llama.cpp, lm-studio (未运行, 跳过)
- 加载插件 (huggingface-skills, coderabbit 等, 部分解析失败)

### Phase 3: 用户发送 Prompt

用户在 Claude Code 输入框输入消息并发送:

```
Claude Code (TUI)
  ├── 收集上下文:
  │   ├── 当前目录 (.claude, project files)
  │   ├── CLAUDE.md / AGENTS.md (项目规则)
  │   ├── .claude/settings.json (钩子配置)
  │   └─ MCP tools (可用的工具列表)
  │
  ├── 构建 Anthropic Messages API 请求:
  │   {
  │     model: "Qwen3.6-27B-FP8",
  │     system: [...],           ← 系统提示词 (包含 skills, rules, conventions)
  │     messages: [...],         ← 对话历史 + 最新用户消息
  │     tools: [...],            ← 可用的工具定义
  │     max_tokens: 8192
  │   }
  │
  └── HTTP POST → http://127.0.0.1:8787/v1/messages
        Headers:
          Authorization: Bearer sk-litellm-proxy
          Anthropic-Version: 2023-06-01
```

### Phase 4: Headroom 代理 (本地 :8787)

```
headroom proxy (headroom-ai, Python, PID 1053)
  监听: 127.0.0.1:8787
  上游: 127.0.0.1:15721
```

处理:
1. **Token 压缩**: 压缩历史上下文中的冗余 token
2. **Context Cache**: 冻结 prior turns, 提高 prefix-cache 命中率
3. **透传**: 将处理后的请求转发到 cc-switch-mac-proxy

启动参数:
```
headroom proxy --port 8787 --anthropic-api-url http://127.0.0.1:15721 --no-telemetry
```

### Phase 5: cc-switch Mac 代理 (本地 :15721)

```
cc-switch-mac-proxy (aiohttp, Python, PID 1071)
  监听: 127.0.0.1:15721
  上游: http://100.64.62.82:15721 (Tailscale)
```

处理:
1. **模型名映射**: `claude-opus-4-8` → `Qwen3.6-27B-FP8` 等
2. **API 格式**: Anthropic Messages API passthrough (零格式转换)
3. **Circuit Breaker**: 上游不可用时熔断, 30s 后重试
4. **转发**: 通过 Tailscale 隧道发送到 Linux 服务器

### Phase 6: Tailscale 隧道

```
Mac (100.100.40.93) → Tailscale WireGuard → Linux (100.64.62.82)
```

- 加密的点对点 IP 隧道
- Mac 通过 Tailscale MagicDNS 解析上游地址
- 连接: `127.0.0.1:15721 → 100.64.62.82:15721`

### Phase 7: LiteLLM 代理 (Linux :15721)

```
LiteLLM (Python, PID 15734)
  监听: 0.0.0.0:15721
  上游: http://localhost:9070/v1 (vLLM OpenAI API)
```

模型路由配置:
```yaml
Qwen3.6-27B-FP8 → openai/Qwen3.6-27B-FP8 → localhost:9070
claude-*        → openai/Qwen3.6-27B-FP8 → localhost:9070
*               → openai/Qwen3.6-27B-FP8 → localhost:9070
```

处理:
1. **API 格式转换**: Anthropic Messages API → OpenAI Chat Completions API
   - 关键: 使用 `openai/` 前缀而非 `anthropic/` 前缀
   - 原因: vLLM 的 Anthropic 端点不接受 `messages` 数组中的 `system` 角色
2. **超时**: 600s, 最大 2 次重试
3. **Prometheus**: metrics 回调

### Phase 8: vLLM 推理引擎 (Linux :9070)

```
vLLM (Python, PID 6659)
  监听: 0.0.0.0:9070
  模型: Qwen3.6-27B-FP8
```

启动参数:
```
vllm serve Qwen3.6-27B-FP8 \
  --attention-backend TRITON_ATTN \
  --host 0.0.0.0 --port 9070 \
  --chat-template qwen3.6-enhanced.jinja \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 262144 \
  --gpu-memory-utilization 0.7 \
  --kv-cache-dtype fp8 \
  --quantization fp8 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 8 \
  --max-num-batched-tokens 16384
```

处理能力:
- **量化**: FP8 (降低显存占用)
- **上下文**: 262K tokens
- **GPU 利用率**: 70%
- **Prefix caching**: 启用 (headroom 提高命中率)
- **Chunked prefill**: 长上下文分块处理
- **Auto tool choice**: 自动选择工具调用

### Phase 9: 响应返回

```
vLLM 推理结果
  → LiteLLM (格式转换: OpenAI → Anthropic)
  → Tailscale 隧道
  → cc-switch-mac-proxy (passthrough)
  → headroom proxy (passthrough)
  → Claude Code (TUI 渲染)
```

流式返回时:
- vLLM 逐 token 生成 → SSE stream
- LiteLLM 转为 Anthropic SSE 格式
- 代理层透传
- Claude Code TUI 逐 token 渲染

---

## 关键组件说明

### 为什么需要这么多层代理?

| 层 | 作用 | 端口 | 协议转换 |
|---|---|---|---|
| `claude.exe` | Anthropic API 客户端 (TUI) | - | - |
| `headroom` | Token 压缩, Context Cache | 8787 | 无 |
| `cc-switch-mac` | 模型名映射, Circuit breaker | 15721 | 无 (passthrough) |
| Tailscale | 加密隧道 | - | - |
| `LiteLLM` | API 格式转换 (Anthropic → OpenAI) | 15721 | Anthropic ↔ OpenAI |
| `vLLM` | 实际推理引擎 | 9070 | OpenAI |

### 为什么用 OpenAI API 而非 Anthropic API?

vLLM 的 Anthropic 端点 (`/v1/messages`) 严格执行 Anthropic 规范, 不接受 `messages` 数组中的 `system` 角色。而 Claude Code 在 `tool_use/tool_result` 对之间插入 system 消息, 导致 400 错误。因此通过 `openai/` 前缀走 vLLM 的原生 OpenAI 端点, 该端点接受 system messages。

### OMP vs Claude Code 的关系

- **Claude Code** (`claude.exe`): Anthropic 官方 TUI, 内置 Anthropic API 客户端
- **OMP** (`@oh-my-pi/pi-coding-agent`): 增强层, 提供:
  - 自定义模型路由 (`models.yml`)
  - 插件管理
  - 自定义规则引擎 (TTSR)
  - MCP 工具集成
  - Session 管理

### 备用链路: responses-to-chat-proxy

```
responses-to-chat-proxy :15723 (PID 1041)
  上游: http://100.64.62.82:9070
  作用: OpenAI Responses API → Chat Completions API 转换
```

这是独立于主链路的备用路径, 用于支持 OpenAI Responses API 格式的客户端。

---

## 时间线估算

| 阶段 | 估算延迟 | 说明 |
|---|---|---|
| Shell → Claude Code 启动 | ~1-2s | Node.js + OMP 初始化 |
| MCP 加载 | ~5-15s | 多个 MCP server 连接 (部分超时) |
| TTSR 规则加载 | <100ms | 正则模式注册 |
| Headroom 处理 | ~10-50ms | Token 压缩 (取决于上下文大小) |
| Tailscale 隧道 | ~1-5ms | 局域网延迟 |
| LiteLLM 路由 | ~10ms | 格式转换 |
| vLLM Prefill | 500ms-2s | 取决于 prompt 长度 |
| vLLM Decode | ~50-200ms/token | 取决于模型和 GPU |

---

## 文件索引

| 文件 | 用途 |
|---|---|
| `~/.zshrc:148` | `c` alias 定义 |
| `~/.claude/settings.json` | Claude Code 配置 (API endpoint, hooks) |
| `~/.claude/CLAUDE.md` | 项目级规则 |
| `~/.omp/agent/config.yml` | OMP 模型角色 |
| `~/.omp/agent/models.yml` | OMP 模型/provider 定义 |
| `~/.omp/logs/omp.2026-07-24.*.log` | OMP 运行时日志 |
| `~/proj/agent_config/mac/headroom/` | Headroom 代理部署 |
| `~/proj/agent_config/proxies/cc-switch-mac-proxy.py` | Mac 端代理 |
| `~/.cc-switch/responses-to-chat-proxy.py` | Responses API 转换器 |
| `~/proj/agent_config/mac/headroom/com.xuefeiz2.headroom-proxy.plist` | Headroom launchd |
