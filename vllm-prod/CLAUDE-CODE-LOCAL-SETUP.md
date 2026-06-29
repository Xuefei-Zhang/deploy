# Claude Code + 本地千问 vLLM 完整配置方案

> 生成日期: 2026-06-22 | 仅供 Agent 参考，用于对比调试 Mac 端断连问题

---

## 1. 整体架构

```
+-------------------+     HTTP/JSON      +-----------------------+     HTTP/JSON    +------------------+
|   Claude Code     | ----------------->|  cc-switch-proxy.py   | --------------->|   vLLM Server    |
|   v2.1.159        |  Anthropic API    |  Port 15721           |  Anthropic API  |   Port 9070      |
|                   |  /v1/messages     |  (aiohttp, Python3)   |  /v1/messages   |   Qwen3.6-27B    |
+-------------------+                   +-----------------------+                 +------------------+
         |                                     |                                        |
         |                          +----------+----------+                          GPU: Blackwell
         |                          |    watchdog.sh      |                          RTX PRO 6000
         |                          |  (每15秒保活检查)    |                          CUDA 13.2
         |                          +---------------------+                          TORCH_SDPA
         |
         +-- systemd user service: cc-switch-proxy.service (Restart=always)
```

**核心要点：零网络外发。所有流量 127.0.0.1 环回，不经过任何外网、不经过 Tailscale。**

---

## 2. 各组件详情

### 2.1 Claude Code 客户端

| 项目 | 值 |
|------|-----|
| 版本 | 2.1.159 |
| 模型设置 | settings.json: `"model": "Qwen3.6-27B-FP8"` |
| 插件 | oh-my-claudecode v4.14.1, brooks-lint, vllm-skills, understand-anything, frontend-design, pyright-lsp |

**关键配置文件**: `~/.claude/settings.json`

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:15721",
    "ANTHROPIC_API_KEY": "PROXY_MANAGED",
    "ANTHROPIC_AUTH_TOKEN": "PROXY_MANAGED",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"
  },
  "permissions": {
    "default": "bypassPermissions"
  },
  "model": "Qwen3.6-27B-FP8"
}
```

**覆盖文件**: `~/.claude/settings.local.json`（优先级更高）

```json
{
  "env": {
    "ANTHROPIC_AUTH_TOKEN": "sk-vllm-local"
  }
}
```

**最终生效的 env 变量**（settings.local 覆盖 settings.json）：

| 环境变量 | 值 | 作用 |
|---------|-----|------|
| ANTHROPIC_BASE_URL | http://127.0.0.1:15721 | 指向本地代理 |
| ANTHROPIC_API_KEY | PROXY_MANAGED | 占位符，代理不校验 |
| ANTHROPIC_AUTH_TOKEN | sk-vllm-local | 实际 API Key（被 local 覆盖） |
| CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC | 1 | 禁用非必要的网络请求（遥测等） |

**~/.zshrc 中也导出了相同的 env**（双重保障，行号 326-327）：
```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:15721"
export ANTHROPIC_AUTH_TOKEN="sk-vllm-local"
```

### 2.2 中间代理 — cc-switch-proxy.py

**文件**: `~/deploy/vllm-prod/cc-switch-proxy.py`
**运行方式**: systemd user service `cc-switch-proxy.service`
**端口**: `0.0.0.0:15721`（绑定全地址，但只接收 localhost 请求）
**上游**: `http://localhost:9070`
**依赖**: 系统 Python 3 + aiohttp（不用 vLLM 的 .venv）

**重要澄清** — 本机的 Claude Code 不使用 `/usr/bin/cc-switch`（那是一个独立的 Rust GUI 应用，日志显示它曾接管过端口但已被 Python 代理替代）。实际代理是手写 Python aiohttp 脚本。

#### 代理核心逻辑 — 模型名映射

```python
MODEL_MAP = {
    "claude-opus-4-8":        "Qwen3.6-27B-FP8",
    "claude-opus-4-8[1m]":    "Qwen3.6-27B-FP8",
    "claude-opus-4-7":        "Qwen3.6-27B-FP8",
    "claude-opus-4-7[1m]":    "Qwen3.6-27B-FP8",
    "claude-sonnet-4-6":      "Qwen3.6-27B-FP8",
    "claude-sonnet-4-5":      "Qwen3.6-27B-FP8",
    "claude-haiku-4-5":       "Qwen3.6-27B-FP8",
}
```

Claude Code 内部可能请求任意 claude-* 模型名（取决于版本和 settings），代理统一映射到 `Qwen3.6-27B-FP8`。

#### 请求处理流程

1. 接收 `POST /v1/messages`（Anthropic Messages API 格式）
2. 提取 system 消息 — 从 messages 数组中拆分到独立的 system 字段（vLLM Anthropic API 需要）
3. 模型名映射：claude-opus-4-7[1m] → Qwen3.6-27B-FP8
4. 转发到 `http://localhost:9070/v1/messages?beta=true`
5. 透传 anthropic-* 请求头（prompt caching 头等）
6. **流式响应**：SSE chunked 透传（iter_chunked(4096)）
7. 也支持 `POST /v1/chat/completions`（OpenAI 格式）和 `GET /v1/models`

#### 超时配置

```python
self.timeout = ClientTimeout(total=600, connect=30)
```

- **连接超时**: 30 秒
- **总超时**: 600 秒（10 分钟）— 对于长上下文生成非常重要

#### 流式响应处理

```python
async for chunk in resp.content.iter_chunked(4096):
    await resp_obj.write(chunk)
```

简单透传，不做 SSE 解析/重组。上游 vLLM 返回什么，下游 Claude Code 就收到什么。

#### systemd 服务

```ini
[Service]
Type=simple
ExecStart=/usr/bin/python3 ~/deploy/vllm-prod/cc-switch-proxy.py \
  --port 15721 --upstream http://localhost:9070
Restart=always
RestartSec=3
```

`Restart=always` + `RestartSec=3` — 代理挂了 3 秒后自动重启。

#### Watchdog 保活

`watchdog.sh` 每 15 秒检查一次：
1. proxy 进程是否存在
2. vLLM 是否响应 `/v1/models`
3. 如果 proxy 挂了但 vLLM 活着 → 重启 proxy

### 2.3 vLLM 服务端

**启动脚本**: `~/deploy/vllm-prod/start.sh`
**运行方式**: systemd user service `vllm-serve.service`
**端口**: `0.0.0.0:9070`

#### 启动参数

```bash
vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
  --host 0.0.0.0 \
  --port 9070 \
  --chat-template qwen3.6-enhanced.jinja \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 200000 \
  --trust-remote-code \
  --gpu-memory-utilization 0.75 \
  --kv-cache-dtype fp8 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 4 \
  --max-num-batched-tokens 8392 \
  --disable-custom-all-reduce \
  --async-scheduling
```

#### 关键参数解读

| 参数 | 值 | 说明 |
|------|-----|------|
| --max-model-len | 200000 | 200K 上下文窗口 |
| --gpu-memory-utilization | 0.75 | 75% GPU 显存（留余量给系统） |
| --kv-cache-dtype | fp8 | KV 缓存用 FP8 压缩 |
| --enable-prefix-caching | 开启 | 前缀缓存，加速重复 prompt |
| --enable-chunked-prefill | 开启 | 分块预填充，避免大 prompt 卡顿 |
| --max-num-seqs | 4 | 最大并发序列数 |
| --max-num-batched-tokens | 8392 | 每批最大 token 数（控制并发负载） |
| --disable-custom-all-reduce | 开启 | 单卡不需要 NCCL |
| --async-scheduling | 开启 | 异步调度，提高吞吐量 |
| VLLM_ATTENTION_BACKEND | TORCH_SDPA | **零编译模式**，不用 flash-attn |
| --tool-call-parser | qwen3_coder | 千问工具调用解析器 |
| --reasoning-parser | qwen3 | 千问推理链解析器 |
| --enable-auto-tool-choice | 开启 | 自动工具选择 |

#### Chat Template

文件: `~/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja`

这是**自定义的增强版 Jinja2 模板**，关键特性：

- **多模态支持**: 图片 token 和视频 token
- **Tool Call 格式**: XML 风格，`function=...` + `parameter=...` 标签
- **Interleaved Thinking** (think 标签):
  - 最后一个真实用户查询之前的 assistant 推理内容隐藏
  - 之后的 assistant 回复保留推理标签
  - 生成总是从 think 标签开始
- **自愈逻辑**: 处理 think 标签未闭合的情况，自动补全
- **Tool response** 包裹在 result 标签中

#### vLLM 原生支持 Anthropic API

vLLM 0.21+ 原生支持 `/v1/messages?beta=true` 端点。这意味着：
- 不需要格式转换层
- 代理只做模型名映射 + system 消息拆分
- 流式响应直接透传

### 2.4 编排脚本 vllm_fp8

**位置**: `~/deploy/vllm-prod/vllm_fp8`（symlink to `~/.local/bin/vllm_fp8`）

```bash
vllm_fp8 start   # 启动 vLLM → 等待 ready → 启动 proxy → 启动 watchdog
vllm_fp8 stop    # 停止所有组件
vllm_fp8 status  # 显示全部状态
```

此外还有 `crash_watcher` 和 `metrics_scraper` 作为辅助守护进程。

---

## 3. 网络拓扑对比

### 本机（稳定）

```
Claude Code  ->  127.0.0.1:15721  ->  localhost:9070  ->  GPU
                  (proxy, 本地环回)    (vLLM, 本地环回)
```

- **零网络跳数**
- **零延迟**: 环回接口 ~1us
- **零丢包**
- **无防火墙/路由器/NAT**

### Mac 端通过 Tailscale（问题端）

```
Claude Code (Mac)  ->  Tailscale VPN  ->  服务器:15721  ->  localhost:9070  ->  GPU
                        (可能的高延迟)
```

- **额外网络跳数**: Mac → Internet → Tailscale → 服务器
- **延迟**: 取决于物理距离和网络质量
- **Tailscale 可能丢包/重连**
- **SSE 流式传输对网络质量极度敏感**

---

## 4. Mac 端断连问题诊断

### 最可能的原因（按概率排序）

#### 4.1 SSE 流在 Tailscale 上中断

**根本原因**: Claude Code 依赖 SSE (Server-Sent Events) 流式响应。Tailscale 的 overlay 网络在以下情况下会断开流：
- 网络抖动导致 TCP 连接中断
- Tailscale 重连（免费版的 MagicDNS 不稳定）
- 防火墙/NAT 超时关闭空闲连接

**代理超时配置影响**: `ClientTimeout(total=600)` 是 10 分钟的上限，但如果 TCP 连接在 30 秒无数据后被关闭（NAT 超时），流就断了。

#### 4.2 大模型推理延迟导致超时

- 200K 上下文中，复杂任务的单次响应可能超过 1-2 分钟
- 如果 Tailscale 连接在此期间有任何中断，Claude Code 认为服务端已死
- Claude Code 内部的 HTTP 客户端超时可能比代理的 600 秒更短

#### 4.3 vLLM 并发限制

`--max-num-seqs 4` 和 `--max-num-batched-tokens 8392` 限制了并发。如果 Mac 端和服务器端同时使用，可能一个请求被排队太久，导致客户端超时放弃。

#### 4.4 Tailscale 端口转发配置

如果 Mac 端通过 `tailscale serve` 转发端口，其稳定性取决于：
- Tailscale 免费版限制（无 Packet Filter 规则，可能被中断）
- Serve 模式的实现（HTTP reverse proxy vs TCP tunnel）

---

## 5. 给 Mac 端 Agent 的修复建议

### 5.1 首要检查

```bash
# 1. 检查 Tailscale 延迟
ping <server-tailname>.taila6b22e.ts.net
# 延迟 > 100ms 就很可疑

# 2. 检查 SSE 流稳定性
curl -N http://<server-tailname>.taila6b22e.ts.net:15721/v1/messages \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-sonnet-4-5","stream":true,"messages":[{"role":"user","content":"Say hello"}]}' \
  -H "x-api-key: sk-vllm-local"
# 观察流是否完整返回

# 3. 检查 Claude Code 是否能连上
curl -s http://<server-tailname>.taila6b22e.ts.net:15721/health
```

### 5.2 修复方案

**方案 A — 减少代理超时 + 增加重试**:
```python
# cc-switch-proxy.py 中：
self.timeout = ClientTimeout(total=900, connect=60)  # 延长超时
```

**方案 B — 增加 SSE 心跳**（推荐）:
```python
# 在流式响应中每隔 15 秒发送一个 SSE 注释保持连接 alive
# 防止 NAT/Tailscale 超时
```

**方案 C — Mac 端直接用 OpenAI 兼容 API 绕过 Anthropic 格式**

**方案 D — 在 Mac 端部署一个 vLLM 实例**（彻底解决）

**方案 E — 检查 `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` 是否设置**

Mac 端的 `~/.claude/settings.json` 应该包含：
```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://<server>:15721",
    "ANTHROPIC_AUTH_TOKEN": "sk-vllm-local",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"
  }
}
```

### 5.3 关键排查清单

- [ ] ANTHROPIC_BASE_URL 是否正确指向 Tailscale 地址
- [ ] ANTHROPIC_AUTH_TOKEN 是否为 `sk-vllm-local`
- [ ] CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 是否设置（否则 Claude Code 会尝试连接云端导致混淆）
- [ ] Tailscale 延迟是否 < 50ms
- [ ] 代理日志 `journalctl --user -u cc-switch-proxy -f` 是否有超时错误
- [ ] vLLM 日志 `~/deploy/vllm-prod/vllm.log` 是否有 OOM 或错误
- [ ] 代理 MODEL_MAP 是否包含 Mac 端请求的模型名
- [ ] 服务器上 `ss -tlnp | grep 15721` 确认代理在监听 0.0.0.0 而非 127.0.0.1
- [ ] 服务器上防火墙/Tailscale ACL 是否允许外部访问 15721 端口

---

## 6. 版本信息汇总

| 组件 | 版本 | 路径 |
|------|------|------|
| Claude Code | 2.1.159 | 系统安装 |
| cc-switch-proxy.py | 自定义 | ~/deploy/vllm-prod/cc-switch-proxy.py |
| vLLM | 0.21.0 | ~/deploy/vllm-prod/.venv/ |
| PyTorch | cu130 (CUDA 13.2) | 同上 |
| Python (proxy) | 3.12 (系统) | /usr/bin/python3 |
| oh-my-claudecode | 4.14.1 | ~/.claude/plugins/ |
| Qwen3.6-27B-FP8 | FP8 量化 | ~/models/Qwen3.6-27B-FP8 |
| Chat Template | 自定义增强版 | ~/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/ |
| 操作系统 | Ubuntu 24.04 | — |
| GPU | NVIDIA Blackwell RTX PRO 6000 | sm_120 |

---

## 7. 关键文件索引

| 文件 | 作用 |
|------|------|
| `~/.claude/settings.json` | Claude Code 主配置（env, model, permissions） |
| `~/.claude/settings.local.json` | 本地覆盖（AUTH_TOKEN） |
| `~/.zshrc` (line 326-327) | 环境变量双重导出 |
| `~/deploy/vllm-prod/cc-switch-proxy.py` | Python 代理核心 |
| `~/deploy/vllm-prod/start.sh` | vLLM 启动脚本 |
| `~/deploy/vllm-prod/watchdog.sh` | 代理保活脚本 |
| `~/deploy/vllm-prod/vllm_fp8` | 编排命令 |
| `~/.config/systemd/user/cc-switch-proxy.service` | 代理 systemd 服务 |
| `~/.config/systemd/user/vllm-serve.service` | vLLM systemd 服务 |
| `~/models/.../qwen3.6-enhanced.jinja` | Chat Template |
| `~/deploy/vllm-prod/README.md` | 部署文档 |
