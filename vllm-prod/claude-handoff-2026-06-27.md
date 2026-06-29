# Handoff: Claude Code 本地运行机制分析

> 生成时间: 2026-06-27 | 会话: 本地架构分析
> 上一会话已完成全部分析工作，无遗留任务。

---

## 会话摘要

本次会话对本机 Claude Code 的完整运行机制进行了四维分析：流量转发路径、CC Switch Proxy 性质、并发队列管理、实时参数观测。

## 核心结论

### 1. 流量转发路径

```
Claude Code (Node.js, v2.1.159)
    │  ANTHROPIC_BASE_URL=http://127.0.0.1:15721
    ▼
cc-switch-proxy.py (aiohttp, Python 3.12)
    │  POST /v1/messages?beta=true, x-api-key 认证
    ▼
vLLM Server (v0.21.0, PyTorch cu130)
    │  Qwen3.6-27B-FP8, TRITON_ATTN
    ▼
NVIDIA Blackwell RTX PRO 6000 (sm_120)
```

- 全 `127.0.0.1` 环回，零外网流量
- `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` 禁用遥测
- 当前 3 个 Claude Code 实例活跃（PID 50258 / 74903 / 235552）

### 2. CC Switch Proxy

- **性质**: 手写 Python 脚本，202 行，`~/deploy/vllm-prod/cc-switch-proxy.py`
- **不是闭源二进制**，完全可读可改
- systemd user service 管理，`Restart=always`
- 核心功能：模型名映射（所有 `claude-*` → `Qwen3.6-27B-FP8`）+ system message 拆分 + SSE 透传
- 超时：connect 30s / total 600s

### 3. 并发管理

- **Proxy 无队列** — 直通模式，aiohttp 异步立即转发
- **并发控制完全由 vLLM 承担**：
  - `--max-num-seqs 8` — 最多 8 并发序列
  - `--max-num-batched-tokens 16384` — 每批 token 上限
  - `--enable-chunked-prefill` — 大 prompt 分块
  - `--async-scheduling` — 异步调度 + 内部等待队列
- 实时状态：5 running / 0 waiting

### 4. 实时指标快照

| 指标 | 值 | 状态 |
|------|-----|------|
| running requests | 5 | 正常 |
| waiting requests | 0 | 无排队 |
| KV cache usage | 28% | 充裕 |
| prefix cache hit rate | 69% | 高效 |
| num_preemptions | 0 | 无 OOM |
| iter_time p50/p99 | 51.7ms / 288.6ms | 正常 |

## 关键文件索引

| 文件 | 作用 |
|------|------|
| `~/.claude/settings.json` | Claude Code 主配置 |
| `~/deploy/vllm-prod/cc-switch-proxy.py` | 代理核心源码 (202 行) |
| `~/deploy/vllm-prod/start.sh` | vLLM 启动参数 |
| `~/deploy/vllm-prod/services/cc-switch-proxy.service` | systemd 服务定义 |
| `~/deploy/vllm-prod/CLAUDE-CODE-LOCAL-SETUP.md` | 完整部署文档（395 行） |

## 参考文档

- 完整部署方案: `~/deploy/vllm-prod/CLAUDE-CODE-LOCAL-SETUP.md`
- vLLM 安全规则: `~/docs/vllm.md`
- 开发环境: `~/docs/dev-environment.md`

---

## Suggested Skills

| Skill | 场景 |
|-------|------|
| `oh-my-claudecode:deep-dive` | 进一步深入排查某个组件细节 |
| `firecrawl-deep-research` | 研究 vLLM 新特性或社区最佳实践 |
| `oh-my-claudecode:trace` | 追踪请求从 Claude Code 到 GPU 的完整链路 |
| `oh-my-claudecode:writer-memory` | 将分析结果持久化为项目 Wiki |
| `oh-my-claudecode:verify` | 验证配置变更是否生效 |
