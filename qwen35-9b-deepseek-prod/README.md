# Qwen3.5-9B-DeepSeek-V4-Flash — vLLM Deployment

**Model:** Qwen3.5-9B-DeepSeek-V4-Flash
**Base:** Qwen3.5-9B 架构 + DeepSeek V4 Flash 蒸馏
**Format:** HuggingFace `.safetensors` (BF16, ~18.2 GB)
**Hardware:** NVIDIA Blackwell RTX PRO 6000 (96 GB GDDR7)
**vLLM:** 0.21.0 (TRITON_ATTN)

---

## Overview

DeepSeek V4 Flash 的知识蒸馏到 Qwen3.5-9B 架构的版本。继承了 Qwen3.5 的混合注意力架构 (linear_attention + full_attention) 和多模态能力。

| 项目 | 值 |
|------|-----|
| 参数 | 9B (hybrid MoE) |
| 层数 | 32 (混合: 3 linear + 1 full attention) |
| 注意力 | 16 heads, 4 KV heads (GQA) |
| 隐藏维度 | 4096 |
| KV cache | ~64 KB/token (BF16) |
| 上下文 | 原生 262,144 tokens |
| 端口 | **9074** |

## 用法

```bash
# CLI
qwen35-9b-deepseek start|stop|status|restart

# 测试
curl http://localhost:9074/v1/models
curl -X POST http://localhost:9074/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model": "Qwen3.5-9B-DeepSeek-V4-Flash", "messages": [{"role": "user", "content": "你好"}], "max_tokens": 100}'
```

## 与 Qwen3.5-9B 的差异

| 特性 | Qwen3.5-9B | Qwen3.5-9B-DeepSeek-V4-Flash |
|------|:----------:|:---------------------------:|
| 架构 | 相同 (Qwen3.5 hybrid) | 相同 |
| 端口 | 9072 | 9074 |
| Proxy | 15722 | 15724 |
| 训练 | 原始 Qwen3.5 | DeepSeek V4 Flash 蒸馏 |
| 行为 | 通用助手 | DeepSeek V4 风格回复 |
