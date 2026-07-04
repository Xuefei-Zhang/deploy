# Qwen2.5-14B-Instruct-1M — vLLM Deployment

**Model:** [Qwen2.5-14B-Instruct-1M](https://huggingface.co/Qwen/Qwen2.5-14B-Instruct-1M)
**Architecture:** Qwen2 标准 Transformer，14B 参数
**Format:** HuggingFace `.safetensors` (BF16, ~28 GB)
**Hardware:** NVIDIA Blackwell RTX PRO 6000 (96 GB GDDR7)
**vLLM:** 0.21.0 (TRITON_ATTN)

---

## Overview

Qwen2.5-14B-Instruct-1M 是阿里 Qwen 团队发布的**原生 1M 上下文**模型，无需 YaRN 扩展即可支持超长文档理解。

| 项目 | 值 |
|------|-----|
| 参数 | 14B (dense) |
| 层数 | 48 |
| 注意力 | 40 heads, 8 KV heads (GQA) |
| 隐藏维度 | 5120 |
| KV cache | ~96 KB/token (BF16), ~48 KB/token (FP8) |
| 上下文 | 原生 1,010,000 tokens |
| 端口 | **9073** |

## 部署模式

### 默认模式 (128K context)
```bash
qwen25-14b-1m start
```
- gpu-mem-util: 0.55 → 与其他模型共存
- KV cache: ~22 GB → ~230K tokens
- Proxy: 15723 → 9073

### 长上下文模式 (512K context)
```bash
# 先停止默认模式，再启动 1M 模式
qwen25-14b-1m stop
cd ~/deploy/qwen25-14b-1m-prod && ./start-1m.sh
```
- gpu-mem-util: 0.80 → 独占 GPU
- KV cache (FP8): ~46 GB → ~960K tokens
- 占用大部分显存，不适合与其他模型共存

## 用法

```bash
# CLI
qwen25-14b-1m start|stop|status|restart

# 测试
curl http://localhost:9073/v1/models
curl -X POST http://localhost:9073/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model": "Qwen2.5-14B-Instruct-1M", "messages": [{"role": "user", "content": "你好"}], "max_tokens": 100}'
```

## 注意

- 无单独的 `chat_template.jinja` — vLLM 自动使用 tokenizer_config.json 内嵌模板
- 使用 `--kv-cache-dtype fp8` 减少 KV cache 显存占用
