# Agent 链路拓扑图

> 本机（Linux, ~/deploy）所有 LLM Agent 的链路拓扑。记录于 2026-07-04。

## 1. 物理拓扑

```
                    ┌──────────────────────────────────────┐
                    │          Linux 本机 (GPU: A100 97GB)  │
                    │                                      │
                    │  ┌────────────────────────────────┐  │
                    │  │  systemd services (开机自启)     │  │
                    │  │  - guardian.service (健康监控)   │  │
                    │  │  - vllm-fp8.service (模型引擎)   │  │
                    │  │  - cc-switch-proxy.service      │  │
                    │  │    (当前模式: LiteLLM)            │  │
                    │  └────────────────────────────────┘  │
                    │                                       │
                    │  ┌────────────────────────────────┐  │
                    │  │  Proxy (端口 15721)              │  │
                    │  │  ┌──────────┐  ┌────────────┐  │  │
                    │  │  │ LiteLLM  │  │ cc-switch  │  │  │
                    │  │  │ (当前)   │  │ (备用)     │  │  │
                    │  │  └────┬─────┘  └────────────┘  │  │
                    │  │       │ proxy-tool switch 切换   │  │
                    │  └───────┼────────────────────────┘  │
                    │           │                           │
                    │           ▼                           │
                    │  ┌────────────────────────────────┐  │
                    │  │  Backend (端口 9070)             │  │
                    │  │  vLLM / llama-server            │  │
                    │  │  Qwen3.6-27B-FP8 (当前)          │  │
                    │  └────────────────────────────────┘  │
                    │                                       │
                    │  Tailscale IP: (需要时查)              │
                    └──────────────────────────────────────┘
                               │
                    ┌──────────┴──────────┐
                    │                     │
                    ▼                     ▼
            ┌──────────────┐   ┌──────────────────┐
            │ Mac 笔记本    │   │ 其他 Tailscale 设备│
            │ Claude Code   │   │ (需要时配置)       │
            │ ANTHROPIC_BASE│   └──────────────────┘
            │ _URL=tailscale│
            │ :15721        │
            └──────────────┘
```

## 2. Agent → Proxy → Backend 链路表

| Agent | 目标 URL | 经过 Proxy? | API Key | 模型名 |
|-------|---------|------------|---------|--------|
| **Claude Code** (本机) | `http://127.0.0.1:15721` | ✅ LiteLLM | `sk-litellm-proxy` | `claude-sonnet-4-6` (别名，映射到后端) |
| **Claude Code** (Mac) | `http://tailscale-ip:15721` | ✅ LiteLLM | `sk-litellm-proxy` | 同上 |
| **Open Code** (local) | `http://localhost:9070/v1` | ❌ 直连后端 | `not-needed` | `Qwen3.6-27B-FP8` |
| **Open Code** (qwen27b) | `http://127.0.0.1:11435/v1` | ❌ 另一个后端 | `not-needed` | `qwen3.6-27b` |
| **Open Code** (gemma4) | `http://127.0.0.1:11436/v1` | ❌ 另一个后端 | `not-needed` | `gemma4-31b` |
| **Codex** | — | ❌ 装坏了 | — | — |
| **Hermes** | 云端 API | ❌ 不经过本机 | GitHub/DeepSeek | 云端模型 |

## 3. Proxy 模式切换

```bash
proxy-tool switch litellm     # 切换到 LiteLLM（当前模式）
proxy-tool switch cc-switch   # 切换到 cc-switch（备用）
proxy-tool status             # 查看当前模式
```

- 开机后 watchdog 检测 systemd service 文件，自动启动对应模式
- 所有 Agent 监视端口 15721，切换模式后无需改 Agent 配置

## 4. Backend 模型列表

| 部署目录 | 引擎 | 端口 | 当前模型 |
|---------|------|------|---------|
| `vllm-prod` | vLLM 0.21.0 | 9070 | Qwen3.6-27B-FP8 |
| `qwen35b-prod` | llama-server | 9070 (互斥) | Qwen3.6-35B-A3B-GGUF |
| `qwopus-prod` | vLLM | 9070 (互斥) | Qwopus3.6-27B-v2-FP8 |
| `nvfp4-prod` | vLLM | 9070 (互斥) | NVFP4 模型 |
| `qwen35-9b-prod` | vLLM | 9070 (互斥) | Qwen3.5-9B |
| `qwen35-9b-deepseek-prod` | vLLM | 9070 (互斥) | Qwen3.5-9B-DeepSeek |
| `qwen25-14b-1m-prod` | vLLM | 9070 (互斥) | Qwen2.5-14B-1M |

> 端口 9070 是**互斥**的：同一时间只有一个模型能在 9070 运行。
> `common/port9070-guard.sh` 负责互斥保护。
> 模型切换通过各子目录的 `start.sh` + `port9070-guard.sh` 实现。

## 5. API Key 方案

| Key 用途 | 值 | 说明 |
|---------|-----|------|
| **Proxy master_key** (Agent→Proxy) | `sk-litellm-proxy` | 所有 Agent 共用，用于 LiteLLM 认证 |
| **Backend key** (Proxy→vLLM) | `sk-vllm-local` | vLLM 的内置 API key，Proxy 用这个连后端 |
| 旧 cc-switch key | `PROXY_MANAGED` | 已废弃，不再使用 |

## 6. 服务启动顺序

```
开机
  │
  ├── systemd 启动 guardian.service
  ├── systemd 启动 vllm-fp8.service (如果是 vllm-prod 模式)
  └── systemd 启动 cc-switch-proxy.service
        │
        └── 当前 mode = litellm
              └── LiteLLM 监听 15721
                    └── 等待 vLLM 在 9070 就绪
```

## 7. 基础设施服务

| 服务 | systemd 名 | 功能 |
|------|-----------|------|
| 代理 | `cc-switch-proxy.service` | LiteLLM / cc-switch |
| 引擎 | `vllm-fp8.service` | vLLM 推理引擎 |
| 监控 | `guardian.service` | GPU/VLLM 健康监控 + 崩溃捕获 |
| GPU | `gpu-watchdog.service` | GPU 死机检测 + PCI rescan |
| 端口 | `common/port9070-guard.sh` | 端口互斥保护 |
