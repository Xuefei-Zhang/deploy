"""L1 theory — roofline 物理上限层.

只回答一个问题：给定 (硬件带宽/算力, 模型字节, 工况 batch/ctx)，
"物理上最多能快多少"？  产出：
  * decode 单流/并发 tok/s 上限（带宽受限）
  * prefill tok/s 上限（算力受限）
  * 每步 decode 需要读多少字节（权重 + KV），据此判断瓶颈类型

roofline 核心：
  decode（batch=1）是 memory-bound：每生成 1 token 要把
    全部"活跃权重"从 HBM 读一遍 + 读历史 KV。
    tok/s ≈ 带宽 ÷ 每 token 读取字节
  并发（batch=B）decode 仍是 memory-bound 但权重只读一遍被 B 个请求
    摊薄 → 聚合吞吐随 B 上升（直到算力或 KV 带宽成为新瓶颈）。
  prefill 是 compute-bound：一次性算 N 个 token 的 attention+MLP，
    token/s ≈ 有效算力 ÷ 每 token FLOPs。

关键陷阱（本框架专门防御）：
  1. 混合注意力模型（Qwen3.5/3.8 27B = 16 full + 48 linear）：
     linear 层是固定 SSM 状态，**不随 ctx 增长**，decode 时不计 KV 读取。
     老 roofline 公式"ctx × 每 token KV × 全部层"会严重高估长上下文代价。
  2. FP8 KV (kv_cache_dtype=fp8) 把 KV 读取字节砍半。
  3. 权重字节用 language-only（28.75 GiB 里减 visual 0.86 GiB），
     且 MTP 头 (0.44 GiB) 默认 dormant，不占 decode 读取路径。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class RooflineInputs:
    mem_bw_gbs: float            # GBytes/s (HBM 有效带宽，标称)
    weight_gib: float            # decode 每步必读的"活跃权重" GiB
    kv_bytes_per_token: float    # 单 token 历史 KV 字节（linear 层已排除）
    flops_per_token: float       # prefill 单 token FLOPs（用 flops_model() 算，别拍脑袋 2×P）
    compute_tflops: float        # 有效算力 TFLOPS


@dataclass
class Arch:
    """混合注意力架构参数（从 config.json + 权重 shape 来，别手填）.

    mlp_params / attn_params 是**实测**参数量（safetensors 扫描），
    因此 flops 精确，不依赖"linear≈2h²"这类近似。
    """
    n_layers: int
    n_full_attn: int
    mlp_params: float          # 单 MLP 模块参数量（gate+up+down）
    full_attn_params: float    # 单 full-attention 层投影参数量
    lin_attn_params: float     # 单 linear-attention 层（GDN 投影+状态）参数量


def flops_per_token_arch(a: Arch) -> float:
    """单 token 前向 FLOPs = 2 × (按层类型加权的投影+MLP 参数量).

    MLP: 每层都过 → n_layers × mlp_params
    attention: full 层 × n_full_attn + linear 层 × (n_layers−n_full_attn)
    attention 的 O(ctx·d) softmax 项在 prefill 时按 2×h×ctx 计（这里略，
    因为本机 ctx 下它 <5%；要精确可加 attn_qkv_ctx 项）。
    """
    mlp_flops = 2 * a.n_layers * a.mlp_params
    attn_flops = 2 * (a.n_full_attn * a.full_attn_params
                      + (a.n_layers - a.n_full_attn) * a.lin_attn_params)
    return mlp_flops + attn_flops


def flops_per_token_for_active(active_params: float) -> float:
    """退化估计（无架构信息时）：prefill 每 token 约 2× 活跃参数 FLOPs."""
    return 2.0 * active_params


def decode_bytes_per_token(weight_gib: float, ctx: int,
                           kv_bytes_per_token: float) -> float:
    """batch=1 每生成 1 token 需从 HBM 读的字节.

    = 活跃权重(1 遍) + 历史 KV 读取(≈ ctx × 每 token KV).
    """
    w = weight_gib * 2**30
    return w + ctx * kv_bytes_per_token


def decode_solo_toks(inp: RooflineInputs, ctx: int = 8192) -> float:
    """单流 decode 理论上限 tok/s（带宽 roofline）."""
    bpt = decode_bytes_per_token(inp.weight_gib, ctx, inp.kv_bytes_per_token)
    return (inp.mem_bw_gbs * 1e9) / bpt


def decode_batch_agg_toks(inp: RooflineInputs, batch: int, ctx: int = 8192) -> float:
    """并发 batch 的聚合 decode 上限.

    权重读一次摊到 batch 个请求；KV 每个请求各读自己的 ctx。
    聚合 tok/s ≈ 带宽 ÷ (权重/B + 单请求 KV)。
    B→∞ 时逼近 带宽 ÷ 单请求KV（纯 KV 带宽上限）。
    """
    w = inp.weight_gib * 2**30 / batch
    kv = ctx * inp.kv_bytes_per_token
    return (inp.mem_bw_gbs * 1e9) / (w + kv)


def decode_per_req_at_batch(inp: RooflineInputs, batch: int, ctx: int = 8192) -> float:
    """并发 batch 下单个请求的 decode tok/s = 聚合 ÷ batch."""
    return decode_batch_agg_toks(inp, batch, ctx) / batch


def prefill_toks(inp: RooflineInputs) -> float:
    """prefill 理论上限 tok/s —— **算力 roofline（天花板中的天花板）**.

    prefill 与 decode 的物理机制不同：
      decode  batch=1：每个 token 把全部权重读一遍 → 每 token 读 27.4 GiB
               → 上限 = 带宽 ÷ 权重字节 ≈ 60 tok/s（memory-bound，贴得近）
      prefill batch=N：N 个 token 一起过同一份权重，权重读取摊薄到 N，
               瓶颈变成 GEMM 算力 → 上限 = 有效算力 ÷ 每 token FLOPs

    注意：本上限假设"模型 GEMM 跑满大 GEMM 的算力"。实际模型前向是
    几十个中等 GEMM（M=batch, K/N=hidden 量级）+ attention + 逐层同步。
    实测锚（本机 batch=1 冷 prefill）：3889 tok/s ÷ 6570 ≈ **59%**，
    健康（GEMM 大 + FP8 融合 kernel 好）。若换引擎/后端后掉到 <40%
    才说明有 kernel 级问题。该比值随 batch 增大继续上升。
    """
    return (inp.compute_tflops * 1e12) / inp.flops_per_token


def efficiency_measured(theory: float, measured: float) -> float:
    return (measured / theory * 100.0) if theory else float("nan")


def classify_bound(weight_gib: float, ctx: int, kv_bytes_per_token: float,
                   mem_bw_gbs: float, compute_tflops: float,
                   flops_per_token: float) -> str:
    """判断给定工况是 memory-bound 还是 compute-bound.

    比较"读 1 token 权重的时间" vs "算 1 token 的 FLOPs 时间"。
    """
    t_mem = (weight_gib * 2**30 + ctx * kv_bytes_per_token) / (mem_bw_gbs * 1e9)
    t_comp = flops_per_token / (compute_tflops * 1e12)
    return "memory-bound" if t_mem > t_comp else "compute-bound"


def flops_per_token_for_active(active_params: int) -> float:
    """prefill 每 token 约 2× 活跃参数 FLOPs（权重乘加）。"""
    return 2.0 * active_params
