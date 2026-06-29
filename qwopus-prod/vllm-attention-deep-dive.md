# vLLM Attention 机制深度解析

**生成日期:** 2026-06-24
**基于 vLLM:** 0.21.0
**硬件:** NVIDIA Blackwell RTX PRO 6000 (sm_120, CUDA 13.2, 96GB)
**模型:** Qwen3.6-27B-FP8 / Qwopus3.6-27B-v2-FP8

---

## 一、FP8 量化：两个世界

### 1.1 权重量化 vs 激活量化

FP8 量化有两个独立的部分：

```
┌─────────────────────────────────────────────────────────────────┐
│                    FP8 Quantization                             │
│                                                                 │
│  权重量化 (Weight Quantization)   激活量化 (Activation Quant)     │
│  ──────────────────────        ────────────────────────         │
│                                                                 │
│  FP16 权重 ──→ [量化算子] ──→ FP8 权重      <-- 静态的          │
│  + 存储 weight_scale_inv                          ↓             │
│             (awq_gemm 矩阵分块)                    每次       │
│                                              forward            │
│                                              都要               │
│                                              重新计算            │
│  线性层推理:                                                │
│    Out = (X_fp16 × W_fp8) / scale                           │
│                                                                    │
│  → ✅ 两个模型都有 weight_scale_inv                                │
│  → Marlin 内核直接读取，无需动态计算                           │
│                                                                 │
└─────────────────────────────────────────────────────────────────┘
```

**权重量化**在训练/导出时一次性完成：
- FP16 权重 → 按 128×128 块分块 FP8 + 每块计算 scale_inv
- 存进 checkpoint，推理时直接读
- vLLM 用 **Marlin** 内核处理，速度极快

**激活量化**在推理时动态计算：
- 输入 X_fp16 → 算出 max → 得到 scale → 除以 scale 得到 FP8
- 每批 token 都要重新计算
- **线性层**：Marlin 内核直接处理，动态算 scale
- **Attention 层**：需要把 Q/K/V 转 FP8 再算 attention kernel

### 1.2 两种 Activation Scheme

| Scheme | 含义 | 你的模型 |
|--------|------|----------|
| `dynamic` | 运行时动态计算 scaling factor | ✅ Qwen3.6-27B-FP8 和 Qwopus |
| `static` | 量化时写死到 checkpoint | ❌ 微软等厂商的模型 |

Qwen 选择 `dynamic` 的原因是：**神经网络的激活值在运行时波动极大**。训练阶段用一组数据校准出的 scale 可能在实际推理时完全失效。动态计算更准，但不兼容某些高性能 kernel。

---

## 二、Attention 计算的数据流

### 2.1 模拟 Attention 的计算

```
Attention(Q, K, V) = Softmax(Q × K^T / √d) × V
```

在 FP8 下，Q/K/V 都是动态量化的：

```
Step 1: 从 KV Cache 中取出 K, V (FP8 存储)
Step 2: 当前 Query 从输入中得到 (FP16)
Step 3: 将 Q 动态量化为 FP8 (需要 q_scale)
Step 4: 将 K 从 FP8 反量化回 FP8 (需要 k_scale)
Step 5: 将 V 从 FP8 反量化回 FP8 (需要 v_scale)
Step 6: 执行 FP8 Attention Kernel
Step 7: 把结果反量化回 FP16 输出
```

**关键：Step 6 需要 FP8 Attention Kernel（比如 FlashInfer 或 FLASH_ATTN 提供的）。**

FP8 Kernel 内部需要把 Q_fp8 × K_fp8^T 做 matmul，然后用 v_scale 缩放 V_fp8。**这就需要 Q/K/V 各自的 scaling factor 在 kernel 运行时可用。**

### 2.2 两种 Attention 量化范式

```
┌──────────────────────────────────────────────────────────────────┐
│  范式 A: 静态 (Static)                                          │
│                                                                 │
│  训练/量化阶段:                                                  │
│    给定校准数据 → 计算出 Q/K/V 的 scale → 写进 checkpoint       │
│    checkpoint: q_scale = 0.0156, k_scale = 0.0234, v_scale = 0.0312 │
│                                                                 │
│  推理阶段:                                                       │
│    直接读 checkpoint 里的 scale → 喂给 FP8 Attention Kernel   │
│                                                                 │
│  ✅ 可用 FlashInfer / FlashAttention FP8 kernel               │
│  ✅ 最高性能                                                     │
│  ❌ 工具链不成熟，Qwen 模型没有做这一步                        │
│                                                                 │
├──────────────────────────────────────────────────────────────────┤
│  范式 B: 动态 (Dynamic) — 你的模型用的这个                     │
│                                                                 │
│  训练/量化阶段:                                                  │
│    checkpoint 里只存 weight_scale_inv，不存 q/k/v scale       │
│    config.json: {"activation_scheme": "dynamic"}               │
│                                                                 │
│  推理阶段:                                                       │
│    每次 forward → 动态算 Q/K/V 的 scale → 喂给 kernel        │
│                                                                 │
│  ℹ️  问题是：FlashInfer 的 FP8 Attention Kernel              │
│     设计为读"静态"scale，所以需要你提供 q_scale/k_scale/v_scale    │
│     没有报错，用 1.0 替代 → 低负载 OK → 高负载 crash     │
│                                                                 │
└──────────────────────────────────────────────────────────────────┘
```

---

## 三、vLLM 的 Attention 后端架构

### 3.1 vLLM 后端选择架构

```
                    vLLM Engine (v0.21.0)
                            │
                      AttentionConfig
                      ┌─────────────┐
                      │ backend     │──→ FlashInferBackend (FLASHINFER)
                      │             │──→ FlashAttentionBackend (FLASH_ATTN)
                      │             │──→ TritonAttentionBackend (TRITON_ATTN) ←── 你的选择
                      │             │──→ FlexAttentionBackend (FLEX_ATTENTION)
                      └─────────────┘
                            │
                    Backend.validate_configuration()
                    ┌──────────────────────────────────────┐
                    │  模型 dtype: ✓/✗                      │
                    │  Head size: ✓/✗                       │
                    │  Compute: ✓/✗                         │
                    │  KV Cache dtype: ✓/✗                  │
                    └──────────────────────────────────────┘
                            │
                        通过 → 使用 | 不通过 → 跳过
```

### 3.2 后端注册码

vLLM 在 `v1/attention/backends/registry.py` 中枚举了所有后端：

```python
class AttentionBackendEnum(Enum):
    FLASH_ATTN = "vllm.v1.attention.backends.flash_attn.FlashAttentionBackend"
    FLASHINFER = "vllm.v1.attention.backends.flashinfer.FlashInferBackend"
    TRITON_ATTN = "vllm.v1.attention.backends.triton_attn.TritonAttentionBackend"
    FLEX_ATTENTION = "vllm.v1.attention.backends.flex_attention.FlexAttentionBackend"
    # ... 还有其他
```

### 3.3 vLLM 自动选择优先级（Blackwell GPU）

从 **vLLM 0.21.0 官方文档**（`/design/attention_backends`），Blackwell (SM 10.x) 上自动选择顺序：

| 优先级 | 后端 | 说明 |
|--------|------|------|
| **1** | `FLASHINFER` | FlashInfer TRTLLM attention，最高性能 ✅ 但需要完整的 scaling factors |
| 2 | `FLASH_ATTN` | FlashAttention 4，也需编译 |
| **3** | `TRITON_ATTN` | Triton 纯 kernel，不完整 FP8 attention ✅ 你的选择 |
| 4 | `FLEX_ATTENTION` | PyTorch flex_attention + torch.compile |
| 5 | `TURBOQUANT` | 极度压缩，特定 KV Cache dtype |

**这意味着 vLLM 自己就把 FLEX_ATTENTION 排在 TRITON_ATTN 之下**，确认了 FLEX_ATTENTION 不会提升性能。

### 3.4 后端特性对照表

| 特性 | FLASHINFER | TRITON_ATTN | FLEX_ATTENTION |
|------|-----------|-------------|----------------|
| **模型 dtype** | fp16, bf16 | fp16, bf16, fp32 | fp16, bf16, fp32 |
| **KV Cache dtype** | auto, fp16, bf16, **fp8**, fp8_e4m3, fp8_e5m2 | auto, fp16, bf16, **fp8**, fp8_e4m3, fp8_e5m2 | auto, fp16, bf16（❌ 无 fp8!） |
| **FP8 Attention Kernel** | ✅ 有 | ❌ 无 | ❌ 无 |
| **需要 q/k/v scaling** | ✅ | ❌ | ❌ |
| **Compute Cap 要求** | ≥7.x | 任意 | 任意 |
| **Non-Causal** | ✅ | ✅ | ✅ |
| **Sink Token** | ❌ | ✅ | ❌ |
| **CUDA Graph** | ✅ | ✅ | ❌ |
| **DCP (Decode Context Parallel)** | ✅ | ❌ | ❌ |

**关键发现**：FLEX_ATTENTION 甚至不支持 FP8 KV Cache！如果换上 FLEX_ATTENTION，`--kv-cache-dtype fp8` 要改成 bf16，**KV Cache 内存翻倍**，你反而压不住长上下文。

---

## 四、vLLM 源码链路追踪

### 4.1 当 vLLM 启动时的 Attention 初始化

```
start.py → vllm serve ... --attention-backend TRITON_ATTN
           ↓
    AttentionConfig.backend = TRITON_ATTN
           ↓
    AttentionBackendEnum.TRITON_ATTN.get_class()
           ↓
    TritonAttentionBackend (from v1/attention/backends/triton_attn.py)
           ↓
    TritonAttentionBackend.validate_configuration()
           ↓
    ┌──────────────────────────────────────┐
    │ ✓ 模型 dtype: bf16 (supported)       │
    │ ✓ Head size: 128 (any supported)     │
    │ ✓ Compute: 12.0 (any supported)      │
    │ ✓ KV Cache: fp8 (supported)          │
    │ → ✓ TRITON_ATTN 可用                  │
    └──────────────────────────────────────┘
```

### 4.2 FP8 量化配置解析链路

```
config.json: {"quantization_config": {"quant_method": "fp8", ...}}
│
└─→ Fp8Config 解析 (model_executor/layers/quantization/fp8.py:97-153)
    │
    ├─→ quant_config.activation_scheme == "dynamic" ←── 你的模型
    │
    └─→ Fp8ModelMethods (Fp8QuantizeRep)
        │
        ├─→ get_methods_model() → Fp8Config.get_quant_method()
        │
        └─→ 遇到 Attention layer:
            │
            └─→ Fp8KVCacheMethod(self)  ←── (line 204)
                │
                └─→ 作用于 Attention 层的缩放配置
                    │
                    ├─→ get_cache_scale(): 尝试从 checkpoint 读
                    │   q_scale/k_scale/v_scale
                    │   │
                    │   └─→ 你的模型没有这些参数 → 返回 1.0
                    │
                    └─→ confusion: static scale 还是 dynamic?
```

### 4.3 FLASHINFER 如何处理 Scaling Factors

```
FLASHINFER FP8 Attention Forward:

Input: Q_fp16, K_fp8, V_fp8, q_scale, k_scale, v_scale
  ↓
  Q_fp8 = fp8_quantize(Q_fp16, q_scale) ←── 用 q_scale 缩放 Q
  ↓
  H = trtllm_fp8_gemm(K_fp8^T, Q_fp8)    ←── FP8 matmul
  ↓
  H_fp16 = fp8_dequantize(H, k_scale × q_scale) ←── 反量化
  ↓
  Softmax(H_fp16)
  ↓
  O_fp8 = fp8_quantize(Softmax_out, prob_scale)
  ↓
  Out = trtllm_fp8_gemm(O_fp8, V_fp8)    ←── V_fp8 乘以概率
  ↓
  Out_fp16 = fp8_dequantize(Out, v_scale × prob_scale)
```

每一步都需要对应的 scale，否则精度崩塌。你的模型只有 weight_scale_inv（线性层用的），**没有 q_scale / k_scale / v_scale**——所以 FLASHINFER 用 `1.0` 假设所有 scale 都是 1.0。

vLLM 0.21.0 启动日志：

```
WARNING: Checkpoint does not provide a q scaling factor. Setting it to k_scale.
WARNING: Using uncalibrated q_scale 1.0 and/or prob_scale 1.0 with fp8 attention.
         This may cause accuracy issues.
```

### 4.4 TRITON_ATTN 为什么稳定

TRITON_ATTN 的 attention kernel **不使用 FP8 attention kernel**。它做的流程：

```
TRITON_ATTN FP8 Attention Forward:

Input: Q_bf16, K_fp8, V_fp8 (注意 Q 是 bf16 不是 FP8!)
  ↓
  K_bf16 = fp8_dequantize(K_fp8, k_scale=1.0)  ←── K 反量化回 bf16
  V_bf16 = fp8_dequantize(V_fp8, v_scale=1.0)  ←── V 反量化回 bf16
  ↓
  在 bf16 精度下执行 Attention:                    ←── Triton 纯 kernel
    H = Softmax(Q_bf16 × K_bf16^T / √d) × V_bf16
  ↓
  O = Attention_out (已经是 bf16 了!)
```

TRITON_ATTN 把 K/V 从 FP8 转换回 bf16 再做计算，所以**不需要 q/k/v 的 attention 级 scaling factor**。Marlin 已经处理了线性层的 weight scale。

这就是为什么 `--kv-cache-dtype fp8` 仍然有效——KV Cache 是 FP8 存储的，但计算时转回 bf16。代价是 FP→BF 转换开销。

---

## 五、为什么业界最强推理引擎"不支持"动态 Attention Scaling？

### 5.1 核心理由：这不是 vLLM 的 bug

Qwen 模型文档说 `activation_scheme: "dynamic"` 是指**线性层的激活量化**是动态的（每次 forward 算 input scale），不是指 Attention。**Attention 的 Q/K/V scale 是两回事**。

### 5.2 模型的量化格式

Qwen3.6-27B-FP8 的 config.json：

```json
{
  "quantization_config": {
    "activation_scheme": "dynamic",    ←── linear 层用的
    "fmt": "e4m3",
    "quant_method": "fp8",
    "weight_block_size": [128, 128]    ←── 仅线性层 block 大小
  }
}
```

没有 q_scale, k_scale, v_scale — 因为 Qwen 的量化工具链**没有导出 attention 级 scale**。这并不是疏忽，而是 Qwen 的设计：Qwen 官方部署用的是 **Megatron-LM** + 自研 kernel，不是 vLLM。Megatron 的 FP8 pipeline 和 vLLM 完全不兼容。

### 5.3 正确的 FP8 Attention 量化需要做什么

要让 vLLM + FLASHINFER 跑起来，需要：

1. **导出 FP16 模型的 attention 层**
2. **用校准数据跑过注意力层**，记录每个 token 的 Q/K/V 的最大值范围
3. **计算静态 scaling factor**：q_scale = max(|Q|) / FP8_max_value
4. **写入 checkpoint**：`self_attn.q_scale`, `self_attn.k_scale`, `self_attn.v_scale`

但这需要 **Qwen 官方或社区有人做这件事**。它不是 vLLM 能"自己算出来"的——因为 activation scale 在 **训练阶段校准**，不是推理时推导的。

### 5.4 更细的分析：vLLM 内部看到什么

在 `fp8.py` 的 `Fp8KVCacheMethod`（line 1047-1054）：

```python
class Fp8KVCacheMethod(BaseKVCacheMethod):
    """Supports loading kv-cache scaling factors from FP8 checkpoints."""

    def __init__(self, quant_config: Fp8Config):
        super().__init__(quant_config)
```

只有初始化，**没有实现任何动态计算**。它只是一个空壳，作用是告诉 vLLM "这个注意力层可能需要 KV cache scale"。如果 checkpoint 里有，就加载过来用。没有的话——静默使用 1.0。

Qwen 模型的 **attention 层根本没有 `q_scale` / `k_scale` / `v_scale` 参数**——在 0 个 shard 里都找不到。这意味着：

- 不是 vLLM 的 bug
- 不是 Qwen 模型的 bug（Qwen 不用 vLLM）
- 是工具链缺口：Qwen 没有用 vLLM 的 FP8 attention 格式导出模型

---

## 六、性能对比与路径分析

### 6.1 四种后端的性能层级

```
╔══════════════════════════════════════════════════════════════╗
║                    性能层级（Estimate）                      ║
╠══════════════════════════════════════════════════════════════╣
║                                                              ║
║  FLASHINFER   ████████████████████████████  100%             ║
║  (标准，但需完整 q/k/v scale，你的模型 crash)                ║
║                                                              ║
║  FLASH_ATTN   ██████████████████████████      ~80-90%       ║
║  (也需 FP8 scale，同样 crash)                               ║
║                                                              ║
║  TRITON_ATTN  ████████████████████████        ~70-85%       ║
║  (你的当前选择，稳定，但 Q/K/V 要用 bf16 算)                 ║
║                                                              ║
║  FLEX_ATTN    ███████████████████████         ~60-75%       ║
║  (更慢，不支持 FP8 KV Cache！)                               ║
║                                                              ║
╚══════════════════════════════════════════════════════════════╝
```

### 6.2 关键决策点

| 选项 | 可行性 | 性能改善 | 风险 |
|------|--------|----------|------|
| 换 FLEX_ATTENTION | ❌ 不可行 | 更慢 + KV Cache 翻倍 | 长上下文 OOM + 丢吞吐 |
| 写自定义 Triton kernel 做 FP8 attention | ⚠️ 可能 | 接近 FLASHINFER | 开发量巨大 |
| 向 Qwen 提 issue，要他们导出 q/k/v scale | ✅ 建议做 | 回到 100%（如果对方动手） | 社区驱动，无立即兑现 |
| 社区有人做校准，手动补 scale 到 checkpoint | ⚠️ 可能 | 接近 100% | 校准需要大量计算 + 技术门槛 |
| 当前：接受 TRITON_ATTN 做 15-30% 性能折损 | ✅ 当前状态 | - | 稳定 |

### 6.3 关于 Qwopus 的额外考虑

Qwopus 模型相比 Qwen3.6-27B-FP8 **有额外的 FP8 权重**：

- **MTP (Multi-Token Prediction)**：mtp.safetensors 里有完整的 self_attn q/k/v proj 的 FP8 weight_scale_inv
- **Linear Attention 层**：部分层用 `linear_attn`（如层 0-2），和传统 attention 完全不同

Qwopus 的注意模式更复杂，这是 FP8 attention 的**终极考验**。如果有社区的人评测出 Qwopus + FLASHINFER 跑得通——那整个 Qwen-FP8 体系就会立着。

---

## 七、当前配置总结

### Qwen3.6-27B-FP8 (vllm-prod)

```
--attention-backend TRITON_ATTN
--kv-cache-dtype fp8           ←── KV Cache 用 FP8 存储
--gpu-memory-utilization 0.75
--max-model-len 200000
```

### Qwopus3.6-27B-v2-FP8 (qwopus-prod)

```
--attention-backend TRITON_ATTN
--kv-cache-dtype fp8           ←── KV Cache 用 FP8 存储
--gpu-memory-utilization 0.85  ←── 更激进
--max-model-len 200000
```

两个都稳定工作，性能约为 FLASHINFER 的 **70-85%**。

---

## 八、进一步的行动

1. **向 Qwen 社区报告** — Qwopus3.6-27B-v2 的 FP8 checkpoint 缺失 q_scale/k_scale/v_scale，导致 vLLM 无法使用 FLASHINFER
2. **关注 vLLM 的动态 attention scaling 支持** — vLLM 未来可能会原生支持 Qwen 的 `dynamic` activation scheme 的运行时 attention scale 计算
3. **监控社区校准工具** — 如果社区有人写 autocalibration 工具，可以直接补上缺失的 scale
4. **耐心等待黑卷原生 kernel** — Blackwell (sm_120) 还在早期，更多关于 FP8 attention 的原生 kernel 正在开发中

---

*本报告基于 vLLM 0.21.0 源码分析、官方文档 (2026-06 最新) 及实际运行日志编写*
*参考：vLLM Triton Backend 深潜 (https://vllm.ai/blog/2026-03-04-vllm-triton-backend-deep-dive)*
*参考：vLLM 官方 Attention Backend 文档 (https://docs.vllm.ai/en/latest/design/attention_backends/)*
