# vLLM Deployment Tuning Plan

> 本文件记录了针对 NVIDIA RTX PRO 6000 Blackwell（96GB）单卡 + Qwen3.6-27B-FP8 + 5~6 个 Agent session 场景的调优建议。
> 由 Buffy（2026-06-26）分析生成，供 Claude Code 直接读取并实施。

---

## 当前硬件环境

| 项目 | 值 |
|------|-----|
| GPU | NVIDIA RTX PRO 6000 Blackwell Workstation Edition (CC 12.0) |
| 显存 | 97,887 MiB (~96 GB) |
| CUDA | 13.0 (torch) / 13.2 (nvcc) |
| Torch | 2.11.0+cu130 |
| vLLM | 0.21.0 |
| CPU | 24 cores, 30 GiB RAM |
| Power Limit | 450W |

## 当前 start.sh 配置

```bash
vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
  --attention-backend TRITON_ATTN \
  --host 0.0.0.0 \
  --port 9070 \
  --chat-template /home/xuefeiz2/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja \
  --tokenizer-mode auto \
  --tensor-parallel-size 1 \
  --served-model-name Qwen3.6-27B-FP8 \
  --max-model-len 200000 \
  --trust-remote-code \
  --gpu-memory-utilization 0.85 \
  --kv-cache-dtype fp8 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  --enable-chunked-prefill \
  --enable-prefix-caching \
  --max-num-seqs 8 \
  --max-num-batched-tokens 16384 \
  --disable-custom-all-reduce \
  --async-scheduling
```

## 分析摘要

### 核心约束

- **KV Cache 是主要瓶颈**：200k 上下文 × 8~12 并发序列 = KV cache 会吃满可用显存
- **Agent 场景是 burst 模式**：发送 prompt → 等待生成 → 再发下一个，而非持续流式吞吐
- **交互延迟（TTFT）比纯吞吐更重要**：Agent 感知的"快慢"取决于首 token 返回时间

### 瓶颈诊断

| 参数 | 当前值 | 问题 |
|------|--------|------|
| gpu-memory-utilization | 0.85 | 太保守，仅预留 ~83GB，实际已用到 85GB，只剩 12GB 空闲 |
| max-num-batched-tokens | 16384 | 偏大，预填充阶段需等 16384 tokens 才生成首 token，TTFT 偏高 |
| max-num-seqs | 8 | 5-6 Agent 场景勉强够，peak 时可能排队 |

---

## 推荐配置

### 方案 A：平衡型（推荐）

> 优先降低交互延迟，兼顾吞吐。

| 参数 | 当前值 | 建议值 | 理由 |
|------|--------|--------|------|
| gpu-memory-utilization | 0.85 | **0.90** | 多释放 ~5GB 给 KV cache，prefix caching 命中率更高 |
| max-num-batched-tokens | 16384 | **8192** | TTFT 减半，Agent 交互响应更快 |
| max-num-seqs | 8 | **12** | 5-6 Agent 每人 1-2 个槽位，减少排队 |

### 方案 B：激进型

> 极限利用显存，适合长期满负载运行。

| 参数 | 当前值 | 建议值 | 理由 |
|------|--------|--------|------|
| gpu-memory-utilization | 0.85 | **0.92** | 预留 ~90GB，最大化 KV cache 容量 |
| max-num-batched-tokens | 16384 | **8192** | 同上 |
| max-num-seqs | 8 | **16** | 更多并发余量 |

**风险**：0.92 + 16 序列同时接近 200k 上下文时可能 OOM。建议先在 0.90 + 12 序列下运行并观察一段时间。

### 不需要改动的配置

| 参数 | 状态 | 原因 |
|------|------|------|
| --enable-chunked-prefill | ✓ 已开启 | 防止长 prompt 阻塞 decode |
| --enable-prefix-caching | ✓ 已开启 | Agent 共享系统提示词时巨大收益 |
| --kv-cache-dtype fp8 | ✓ 已设定 | KV cache 减半显存 |
| --attention-backend TRITON_ATTN | ✓ 已设定 | Blackwell 上最稳定的 attention 后端 |
| --disable-custom-all-reduce | ✓ 已设定 | TP=1 时不需要 all-reduce |
| --async-scheduling | ✓ 已开启 | 并发调度核心 |

---

## 实施步骤

1. 修改 `start.sh` 中的对应参数值
2. 重启 vLLM: `systemctl --user restart vllm-fp8`
3. 验证 Tool Choice 正常:
   ```bash
   curl -s http://localhost:9070/v1/chat/completions \
     -H 'Content-Type: application/json' \
     -d '{
       "model":"Qwen3.6-27B-FP8",
       "messages":[{"role":"user","content":"hi"}],
       "tools":[{"type":"function","function":{"name":"ping","description":"ping","parameters":{"type":"object","properties":{}}}}],
       "tool_choice":"auto"
     }'
   ```
4. 监控显存和 KV cache:
   - `vllm_fp8 status` 查看 live metrics
   - `nvidia-smi` 确认显存占用稳定

---

## FAQ

### Q: 为什么当前 0.85 显存已经用了 85GB？

实际显存占用（from nvidia-smi）比 `--gpu-memory-utilization` 的数学值略高，因为包含模型加载、激活值等额外开销。0.85 × 96GB ≈ 82GB + 模型开销 ≈ 85GB。

### Q: prefix-caching 在 Agent 场景为什么重要？

多个 Agent 共享相同的 system prompt（如工具定义、角色设定）。Prefix caching 可以避免重复计算这些 token 的 KV cache，显著降低首 token 延迟。

### Q: 调大 gpu-memory-utilization 会不会 OOM？

风险存在，但可控。建议从 0.90 开始，运行 24 小时后检查 `vllm_fp8 report` 中的 KV Cache usage peak。如果 peak > 95%，再考虑降低。
