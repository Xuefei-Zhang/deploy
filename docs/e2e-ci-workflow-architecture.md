# E2E CI Workflow 架构图

## 整体流程

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                          GitHub Actions (Trigger)                            │
│                                                                              │
│  push to main ─┐                                                            │
│  PR created     ├───────────→ E2E Model Deployment Tests                     │
│  schedule (daily)│                                                            │
│  workflow_dispatch│                                                            │
└─────────────────┼────────────────────────────────────────────────────────────┘
                  │
                  ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│  Job 1: Validate Configs (ubuntu-latest)                                     │
│                                                                              │
│  ┌─────────────────────────────┐   ┌──────────────────────────────┐         │
│  │ YAML Syntax Check           │   │ Python Syntax Check          │         │
│  │ model-deploy/e2e-test-config│   │ model-deploy/e2e-test.py     │         │
│  │ * *.yaml                    │   │ py_compile                   │         │
│  └─────────────────────────────┘   └──────────────────────────────┘         │
└──────────────────────────────────────────┬───────────────────────────────────┘
                                           │ needs: validate
                                           ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│  Job 2: E2E Serial Test (self-hosted, gpu, linux)                           │
│  Timeout: 120 min                                                             │
│                                                                              │
│  ┌─────────────────────────────────────────────────────────────────────────┐│
│  │                         run-e2e-all.sh                                   ││
│  │                                                                          ││
│  │  Phase 1: Detect Production                                              ││
│  │  ┌──────────────────────────────────────────┐                           ││
│  │  │ curl localhost:9070/v1/models            │                           ││
│  │  │ → Qwen3.6-27B-FP8 (vllm-fp8 systemd)    │                           ││
│  │  └──────────────────────────────────────────┘                           ││
│  │                     │                                                    ││
│  │                     ▼                                                    ││
│  │  Phase 2: Offload Production                                            ││
│  │  ┌──────────────────────────────────────────┐                           ││
│  │  │ systemctl --user stop vllm-fp8           │                           ││
│  │  │ wait port 9070 free                      │                           ││
│  │  │ GPU reset (nvidia-smi --gpu-reset)       │                           ││
│  │  └──────────────────────────────────────────┘                           ││
│  │                     │                                                    ││
│  │                     ▼                                                    ││
│  │  Phase 3: Serial Profile Loop (Fail-Fast)                               ││
│  │                                                                          ││
│  │  ┌───────────────────────────────────────────────────────────────────┐  ││
│  │  │ Profile 1: qwen35-9b-prod (72.8s) ✅                               │  ││
│  │  │ ┌───────────────────────────────────────────────────────────────┐ │  ││
│  │  │ │ Step 1: Hardware Check (GPU memory, ports, deps)             │ │  ││
│  │  │ │ Step 2: Deploy → Start vLLM → Wait Ready                     │ │  ││
│  │  │ │ Step 2: Proxy Start (if proxy.type == litellm)               │ │  ││
│  │  │ │ Step 2: Direct Tests (chat, multi-turn, stream, tools)       │ │  ││
│  │  │ │ Step 2: Proxy Tests (via localhost:15721)                    │ │  ││
│  │  │ │ Step 2: Anthropic Tests (if configured)                      │ │  ││
│  │  │ │ Step 3: Offload (stop vLLM, stop proxy, verify port free)   │ │  ││
│  │  │ │ Report → /tmp/e2e-reports/qwen35-9b-prod/                   │ │  ││
│  │  │ └───────────────────────────────────────────────────────────────┘ │  ││
│  │  │ GPU Reset                                                         │  ││
│  │  ├───────────────────────────────────────────────────────────────────┤  ││
│  │  │ Profile 2: qwen25-14b-1m-prod (70.7s) ✅                         │  ││
│  │  │ Profile 3: qwopus-prod (135.8s) ✅ [proxy: litellm]               │  ││
│  │  │ Profile 4: vllm-prod (147.0s) ✅ [proxy: cc-switch]              │  ││
│  │  │ Profile 5: qwen35b-prod (37.6s) ✅ [engine: llama-server]        │  ││
│  │  └───────────────────────────────────────────────────────────────────┘  ││
│  │                                                                          ││
│  │  Phase 4: Restore Production                                             ││
│  │  ┌──────────────────────────────────────────┐                           ││
│  │  │ systemctl --user start vllm-fp8          │                           ││
│  │  │ wait production ready on :9070           │                           ││
│  │  └──────────────────────────────────────────┘                           ││
│  └─────────────────────────────────────────────────────────────────────────┘│
│                                                                              │
│  Artifacts:                                                                  │
│  ┌─────────────────────────────────┐  ┌──────────────────────────────────┐  │
│  │ e2e-test-reports (7 days)       │  │ e2e-orchestrator-log (7 days)    │  │
│  │ /tmp/e2e-reports/**             │  │ /tmp/e2e-orchestrator.log        │  │
│  └─────────────────────────────────┘  └──────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────────────────┘
                                           │
                                           ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│  Job 3: Dry-run (ubuntu-latest)                                             │
│                                                                              │
│  Config schema validation (no GPU required)                                  │
│  - Required sections: name, hardware, deploy, tests, offload                │
│  - Required fields: min_gpu_memory_gb, engine, model_path, port             │
└─────────────────────────────────────────────────────────────────────────────┘
```

## 代理层架构

```
┌─────────────────────────────────────────────────────────────────────┐
│                     代理层 (Port 15721)                              │
│                                                                      │
│  ┌──────────────────┐         ┌──────────────────┐                  │
│  │  cc-switch-proxy │         │    LiteLLM Proxy │                  │
│  │  (aiohttp)       │         │    (FastAPI)     │                  │
│  │                  │         │                  │                  │
│  │ Routes:          │         │ Routes:          │                  │
│  │ /v1/chat/...     │         │ /v1/chat/...     │                  │
│  │ /messages (Anth) │         │ /v1/chat/...     │                  │
│  │ /models          │         │ /models          │                  │
│  │ /metrics         │         │ /metrics         │                  │
│  └──────┬───────────┘         └──────┬───────────┘                  │
│         │                            │                              │
│         │ API Key                    │ API Key                      │
│         │ sk-vllm-local              │ sk-litellm-proxy             │
│         │                            │                              │
└─────────┼────────────────────────────┼──────────────────────────────┘
          │                            │
          ▼                            ▼
┌─────────────────────────────────────────────────────────────────────┐
│                     后端模型 (Port 9070)                              │
│                                                                      │
│  ┌─────────────────────────────────────────────────────────────┐    │
│  │  vLLM Server (0.21.0)  /  llama-server                      │    │
│  │                                                              │    │
│  │  Models: Qwen3.5-9B, Qwen2.5-14B, Qwopus3.6-27B,           │    │
│  │          Qwen3.6-27B-FP8, Qwen3.5-32B                       │    │
│  └─────────────────────────────────────────────────────────────┘    │
│                                                                      │
│  GPU: NVIDIA RTX PRO 6000 Blackwell (96GB VRAM)                      │
└─────────────────────────────────────────────────────────────────────┘
```

## Profile 矩阵

```
┌─────────────────────────┬────────┬────────────┬──────┬────────────────┬──────┐
│ Profile                 │ Engine │ Model      │ VRAM │ Proxy          │ Tests│
├─────────────────────────┼────────┼────────────┼──────┼────────────────┼──────┤
│ qwen35-9b-prod          │ vLLM   │ Qwen3.5-9B │ 18GB │ None           │  5   │
│ qwen25-14b-1m-prod      │ vLLM   │ Qwen2.5-14B│ 28GB │ None           │  4   │
│ qwopus-prod             │ vLLM   │ Qwopus-27B │ 54GB │ LiteLLM (15721)│ 10   │
│ vllm-prod               │ vLLM   │ Qwen3.6-27B│ 54GB │ cc-switch      │ 11   │
│ qwen35b-prod            │ llama  │ Qwen3.5-32B│ 30GB │ None           │  3   │
└─────────────────────────┴────────┴────────────┴──────┴────────────────┴──────┘
│ Total                   │                    │        │        │  33 tests      │
└─────────────────────────────────────────────────────────────────────────────┘

Excluded:
│ qwen35-9b-deepseek-prod │ vLLM   │ Qwen3.5-9B-DS│      │ Architecture mismatch (vLLM 0.21.0) │
│ nvfp4-prod              │ (separate test plan) │
```

## Fail-Safe 机制

```
┌─────────────────────────────────────────────────────────────────────┐
│  每个 Profile 测试包装在 Fail-Safe 中:                                │
│                                                                      │
│  1. 停止生产服务 (systemctl --user stop vllm-fp8)                    │
│  2. 运行测试 (Step 1 → Step 2 → Step 3)                              │
│  3. 无论成功/失败 → 恢复生产服务 (systemctl --user start vllm-fp8)   │
│  4. 等待生产就绪 (poll :9070/v1/models)                               │
│                                                                      │
│  编排器级别:                                                          │
│  - Fail-Fast: 第一个 Profile 失败 → 停止循环 → 恢复生产               │
│  - 超时保护: 每个 Profile 最多 600s                                   │
│  - GPU 重置: Profile 之间执行 nvidia-smi --gpu-reset                  │
└─────────────────────────────────────────────────────────────────────┘
```

## 触发条件

```
┌──────────────┐     ┌──────────────┐     ┌──────────────┐
│  push main   │─────▶│             │─────▶│             │
│  PR created  │─────▶│  Validate   │─────▶│  E2E Test   │
│  schedule    │─────▶│  (ubuntu)   │     │  (self-host) │
│  manual      │─────▶└──────────────┘     └──────────────┘
└──────────────┘                                │
                                                 ▼
                                         ┌──────────────┐
                                         │ Dry-run      │
                                         │ (ubuntu)     │
                                         └──────────────┘
```
