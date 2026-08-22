# SGLang Qwen3.8-27B 验证报告 (最终)

| 项目 | 值 |
|------|-----|
| 日期 | 2026-08-17 19:07 (CST) |
| 引擎 | SGLang `0.0.0.dev100+gace731417` |
| 模型 | Qwen3.8-27B (BF16, hybrid GDN: 48 GDN + 16 full-attention) |
| 硬件 | NVIDIA RTX PRO 6000 Blackwell 96GB |
| 测试脚本 | v2 (修复 pipe deadlock、进程组清理、思考模型 max_tokens) |
| **结果** | **7/7 全部通过** ✅ |
| 总耗时 | 439s (7min 19s) |
| vLLM 恢复 | ✅ 成功 |

## 各阶段耗时

| 阶段 | 耗时 | 备注 |
|------|------|------|
| Offload vLLM | 9s | 清理了残留的孤儿 sglang |
| SGLang 启动 | 119s | 权重加载 + CUDA 图编译 |
| 7 项测试 | 195s | 含冷启动首次请求 |
| SGLang 停止 | 6s | 进程组 TERM + KILL + 端口验证 |
| vLLM 恢复 | 171s | 正常启动时间 |

## 测试结果

| # | 测试 | 结果 | 耗时 | 关键数据 |
|---|------|------|------|---------|
| 1 | 模型列表 | ✅ | 14ms | owner=sglang |
| 2 | 基础单轮对话 | ✅ | 42.3s | 7 chars, 41 tokens (冷启动) |
| 3 | 多轮上下文 | ✅ | 2.0s | 正确记住 "Alice" |
| 4 | 流式输出 | ✅ | 2.2s | 8 chunks, 9 chars |
| 5 | Tool calling | ✅ | 3.1s | 正确调用 `get_weather(Beijing)` |
| 6 | 推理能力 | ✅ | 6.2s | 正确计算 23×47=1081 |
| 7 | 长上下文 | ✅ | 78.9s | 1655 prompt tokens, 10/10 文档关键词命中 |

## 与上一轮对比

| 指标 | 上一轮 (v1) | 本轮 (v2) |
|------|-------------|-----------|
| 通过率 | 5/7 | **7/7** |
| reasoning | ❌ 120s 超时 | ✅ 6.2s 正确 |
| long_context | ❌ 120s 超时 | ✅ 78.9s 正确 |
| vLLM 恢复 | ❌ 失败 (端口被占) | ✅ 成功 |

## 发现的问题与修复

### 1. Pipe Deadlock (v1 中 reasoning/long_context 超时的真正原因)

**根因:** 测试脚本用 `subprocess.PIPE` 捕获 sglang 的 stdout，但成功路径下从未读取管道。SGLang 启动日志 + 每请求日志很快填满 64KB 管道缓冲区，导致 scheduler 在 `write()` 时阻塞 → 后续所有请求 120s 超时。测试退出后管道关闭，服务器恢复。

**修复:** stdout 重定向到日志文件 (`/tmp/sglang-qwen38-serve.log`)，不再使用 PIPE。

### 2. 孤儿进程导致 vLLM 恢复失败

**根因:** `proc.terminate()` 只杀死了 bash wrapper (`start.sh`)，实际 `sglang serve` 进程被 reparented 到 systemd (PID 2526)，继续持有 9070 端口 → `vllm-fp8` 启动被 `guard_port9070` 阻止。

**修复:** 用 `pgrep` 查找整个 sglang 进程树，TERM → KILL 级联，并验证 9070 真正释放后才恢复 vLLM。

### 3. 思考模型 max_tokens 不足

**根因:** Qwen3.8-27B 是思考模型 (reasoning model)。`max_tokens=500` 时全部 token 花在 `reasoning_content`，`content` 为空。

**修复:**
- `reasoning` 测试: `max_tokens=1500`，判定同时检查 `content` 和 `reasoning_content`
- `long_context` 测试: `max_tokens=2000`，同样检查两个字段

### 4. 长上下文提示词改为非重复内容

**v1:** `"Tell me about the history of computing. " * 100` (重复文本)
**v2:** 三段式技术文档 (Python 客户端代码 + 配置参考 + changelog) ~1655 tokens + 5 个理解题

## 注意事项

- **冷启动延迟:** 首次请求 (basic_chat) 42.3s，包含 CUDA kernel 冷启动。后续请求 2-8s 正常。
- **long_context 被截断:** 模型在 2000 token 限制下把所有 token 用于 reasoning (2000/2000 reasoning_tokens, 0 content)，但 10/10 文档关键词已命中，说明理解正确。生产环境建议 `max_tokens=4000+` 以获得完整可见输出。
- **GPU 内存:** 启动后 74.8GB/97.9GB (76%)，正常范围内。
- **当前状态:** vLLM `vllm-fp8` 已恢复，9070 由 vLLM 服务。
