# 部署架构 — Agent → Proxy → vLLM → GPU

## 请求链路

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                                   Agent                                     │
│  Claude Code / 其他 AI 客户端                                                │
│  ~  硬编码: Qwen3.6-27B-FP8, base_url=http://localhost:15721,               │
│    api_key=sk-litellm-proxy                                                 │
└────────────────────────────────┬────────────────────────────────────────────┘
                                 │ HTTP POST /v1/chat/completions
                                 │ (OpenAI 格式) 或 /v1/messages (Anthropic 格式)
                                 ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                        LiteLLM Proxy (端口 15721)                            │
│                                                                             │
│  ┌─────────────────────────────────────────────────────────────────────┐    │
│  │                        路由表 (model_list)                           │    │
│  │                                                                     │    │
│  │   Qwen3.6-27B-FP8 ──────────────────────────┐                       │    │
│  │   claude-* ─────────────────────────────────┼──→ openai/Qwen3.6-27B │    │
│  │   * (通配) ────────────────────────────────┘    api_base: :9070/v1  │    │
│  │                                     ─────────────────────────────── │    │
│  │  - Anthropic → OpenAI 格式转换 (claude-* 路由)                       │    │
│  │  - API 密钥认证 (sk-litellm-proxy, sk-vllm-local, sk-agent-*)       │    │
│  │  - 重试 / 超时 / 流式透传                                            │    │
│  └─────────────────────────────────────────────────────────────────────┘    │
└────────────────────────────────┬────────────────────────────────────────────┘
                                 │ HTTP POST /v1/chat/completions
                                 │ (OpenAI 格式, api_key=sk-vllm-local)
                                 ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                     vLLM Serving (端口 9070)                                 │
│                                                                             │
│  模型: Qwen3.6-27B-FP8  (28GB VRAM)                                        │
│  量化: FP8 (KV cache + weights)                                            │
│  后端: Triton Attention, tensor-parallel=1, gpu-memory=0.70                │
│  特性: prefix caching, chunked prefill, async scheduling                    │
│  systemd: vllm-fp8.service                                                  │
└────────────────────────────────┬────────────────────────────────────────────┘
                                 │ CUDA forward pass
                                 ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                        NVIDIA RTX PRO 6000 GPU                               │
│                     (Blackwell, 48GB GDDR7)                                  │
└─────────────────────────────────────────────────────────────────────────────┘
```

## 部署脚本流程

```
deploy.sh / start-litellm.sh
  │
  ├─ generate-litellm-config.py
  │   读取 vLLM /v1/models → 生成 litellm-proxy-config.yaml
  │   (替换 __CURRENT_MODEL__ → 实际模型名)
  │
  ├─ systemctl --user start vllm-fp8          (启动 vLLM)
  ├─ systemctl --user restart litellm-proxy    (启动/重启 proxy)
  └─ 健康检查 → 等待端口就绪
```

## 配置文件

| 文件 | 作用 |
|------|------|
| `~/.claude/settings.json` | Agent 端硬编码，不变 |
| `proxy-switch/litellm-proxy-config.template.yaml` | 模板，含 `__CURRENT_MODEL__` 占位符 |
| `proxy-switch/litellm-proxy-config.yaml` | 生成后的实际配置 |
| `proxy-switch/core/generate-litellm-config.py` | 模板 → 实际配置的生成脚本 |
| `model-deploy/e2e-test-config/vllm-prod.yaml` | E2E 测试配置（端口、路径、fail_safe） |

## 路由策略

```
Agent 请求 "Qwen3.6-27B-FP8"
  → Proxy 匹配精确路由 → vLLM (9070)

Agent 请求 "claude-sonnet-4-6"
  → Proxy 匹配 claude-* 路由 → 格式转换 (Anthropic→OpenAI) → vLLM (9070)

Agent 请求任意其他模型名
  → Proxy 匹配 * 通配路由 → vLLM (9070)
```

所有路由最终指向同一个 vLLM 后端。Agent 不需要知道后端实际跑什么模型——代理层处理一切映射。

## CI/CD 测试策略

```
┌──────────────────┐    ┌─────────────────────┐    ┌──────────────────────┐
│  Cloud CI        │    │  Self-Hosted Runner  │    │  本地手动测试        │
│  (ubuntu-latest) │    │  (Linux + GPU)       │    │  (xuefeiz2-server)   │
├──────────────────┤    ├─────────────────────┤    ├──────────────────────┤
│ validate configs  │    │ E2E: --no-deploy    │    │ E2E: 标准模式        │
│ Python syntax     │    │ --profile vllm-prod │    │ (offload → test     │
│ dry-run profiles  │    │ --steps 2           │    │  → restore)         │
│ 代理层配置校验     │    │ 测试运行中的服务     │    │                      │
└──────────────────┘    │ 11/11 用例通过       │    │ 测试新模型 (NVFP4等) │
                        └─────────────────────┘    └──────────────────────┘
```

## 关键端口

| 端口 | 服务 | 用途 |
|------|------|------|
| 9070 | vLLM | 模型推理服务（GPU） |
| 15721 | LiteLLM Proxy | 路由、格式转换、认证 |
