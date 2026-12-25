"""L1b spec — 投机解码经济学：净收益模型 + 方法目录 + 验收率 α 实测协议.

回答三个问题（全部用本机可测的数字，不引博客）：
  Q1 "MTP 加了为什么没变化？" → cost model：N=1 草稿的净收益天花板低，
     且盈亏平衡点 α* 附近收益≈0，落在并发噪声带里 → "没变化"是物理预期。
  Q2 "dflash 为什么要下载模型？" → 源码事实：eagle/eagle3/dflash 走
     draft_model_config（method 参数是草稿 checkpoint 路径），checkpoint
     不在目标权重里 → 必须下载/训练；而 mtp 的 model 指向目标模型自身。
  Q3 "不下载能怎么加速？" → 零下载清单：mtp（头在盘上）/ ngram_gpu /
     suffix / 调度参数（见 METHODS 目录与 docs）。

成本模型（Leviathan et al. 2023 的标准式，按本机 anchor 校准）：
  每步 = draft N 个候选（N 次草稿步，每步 δ）+ target 一次 verify
         （M=1+N，权重只读一遍 ≈ t0）→ 期望产出 1+a+…+a^N 个 token
  净加速 = E[tokens]·t0 / (t0 + N·δ)
  盈亏平衡 α*：E[α]·t0 = t0+N·δ 的解（二分求根）

本机 anchor（2026-10-13 实测，solo 空窗）：
  t0 = 1/51.1 tok/s = 19.6 ms；权重读 27.44 GiB ÷ 1792 GB/s = 15.3 ms
  → decode 是纯 memory-bound，投机解码摊薄的正是这 15.3 ms。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, asdict, field

# ────────────────────────── 成本模型 ──────────────────────────

@dataclass
class StepCost:
    """一步投机迭代的成本/产出输入."""
    t0_ms: float          # target 单步（权重读一遍）毫秒
    draft_ms: float      # 草稿单步毫秒（含 kernel/调度固定开销）
    n: int = 1           # 每步草稿 token 数
    alpha: float = 0.5   # 每草稿 token 验收率（链式近似）


def expected_tokens_per_step(alpha: float, n: int) -> float:
    """期望每步产出 token 数 = 1+a+…+a^n（bonus token + 被接受的草稿）."""
    if n <= 0:
        return 1.0
    if alpha >= 1.0:
        return 1.0 + n
    if alpha <= 0.0:
        return 1.0
    return (1.0 - alpha ** (n + 1)) / (1.0 - alpha)


def spec_speedup(c: StepCost) -> float:
    """净加速倍数（>1 = 赚，<1 = 亏）.

    净加速 = E[tokens]·t0 / (t0 + N·δ)
    t0 是 target 每步权重读一遍的成本——它同时出现在分子（被摊薄的对象）
    和分母（verify 成本），这就是"投机解码只赚权重读取"的账。
    """
    return expected_tokens_per_step(c.alpha, c.n) * c.t0_ms / (c.t0_ms + c.n * c.draft_ms)


def breakeven_alpha(t0_ms: float, draft_ms: float, n: int,
                    tol: float = 1e-4) -> float | None:
    """盈亏平衡验收率 α*：spec_speedup = 1 的解（[0,1] 二分）."""
    if n <= 0:
        return None
    lo, hi = 0.0, 1.0
    if spec_speedup(StepCost(t0_ms, draft_ms, n, 1.0)) <= 1.0:
        return None            # 即使 100% 验收也不赚 → 无解
    while hi - lo > tol:
        mid = (lo + hi) / 2
        if spec_speedup(StepCost(t0_ms, draft_ms, n, mid)) < 1.0:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2, 3)


def draft_step_ms(draft_bytes_gib: float, mem_bw_gbs: float,
                  overhead_ms: float = 2.5) -> float:
    """草稿单步成本模型：

    δ = 草稿权重字节 ÷ 带宽 + 每步固定开销（kernel 发射/调度/CUDA graph 外的小 GEMM 低效）。
    固定开销是实测不到的（未开 MTP），给默认值 + 敏感性区间，别当精确值用。
    """
    return draft_bytes_gib * 2**30 / (mem_bw_gbs * 1e9) * 1000 + overhead_ms


def net_speedup_table(t0_ms: float, draft_ms: float, n: int,
                      alphas=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0)
                      ) -> list[dict]:
    rows = []
    be = breakeven_alpha(t0_ms, draft_ms, n)
    for a in alphas:
        sp = spec_speedup(StepCost(t0_ms, draft_ms, n, a))
        rows.append({"alpha": a, "net_speedup_x": round(sp, 3),
                     "net_pct": round((sp - 1) * 100, 1),
                     "verdict": ("GAIN" if sp > 1.05 else
                                 "LOSS" if sp < 0.95 else "NEUTRAL")})
    return {"breakeven_alpha": be, "n": n, "draft_ms": round(draft_ms, 2),
            "t0_ms": round(t0_ms, 2), "rows": rows}


# ────────────────────────── 方法目录 ──────────────────────────
# 每条方法的"是否需下载"都以 vLLM 0.21.0 源码 + 本机磁盘事实为准：
#   speculative.py __post_init__：mtp → model = target_model_config.model
#   （指向目标模型自身，MTP 头就在同一目录的 mtp.safetensors 里）；
#   eagle/eagle3/dflash → 需要 draft_model_config（model = 草稿 checkpoint 路径）。

METHODS: list[dict] = [
    {
        "name": "mtp",
        "vllm_method": "mtp",
        "needs_download": False,
        "weights_source": "目标模型自带 mtp.safetensors（本机实测 0.44 GiB，1 层）",
        "default_n": 1,
        "draft_gib": None,          # 由调用方填实测 MTP 头字节
        "verdict_rule": "α ≥ α*(≈δ/t0) 才赚；N=1 天花板 (1+α)/(1+δ/t0)",
        "notes": "vLLM 源码：method=mtp 时 model 取 target 自身路径，零下载。"
                 "num_speculative_tokens>1 会在同一 MTP 层上多次前向（源码 warning）",
    },
    {
        "name": "ngram_gpu",
        "vllm_method": "ngram_gpu",
        "needs_download": False,
        "weights_source": "无草稿权重（在 prompt+已生成 token 里做 n-gram 匹配）",
        "default_n": 5,
        "draft_gib": 0.0,
        "verdict_rule": "α 取决于输出对 prompt 的重复度；agent 流量（89.5% 前缀命中）通常不低",
        "notes": "vllm/v1/spec_decode/ngram_proposer_gpu.py：GPU 向量化 unfold+argmax，"
                 "零权重读取，草稿成本≈纯 kernel 开销",
    },
    {
        "name": "suffix",
        "vllm_method": "suffix",
        "needs_download": False,
        "weights_source": "无草稿权重（后缀树推测，动态长度）",
        "default_n": 8,
        "draft_gib": 0.0,
        "verdict_rule": "同 ngram，树结构每步猜测数动态",
        "notes": "vllm/v1/spec_decode/suffix_decoding.py（Arctic Inference 实现）；"
                 "每步动态猜测长度，对重复模式比固定 n-gram 更激进",
        "extra_dep": "arctic_inference（pip 包，本机 venv 未装 → 需先 pip install）",
    },
    {
        "name": "eagle3",
        "vllm_method": "eagle3",
        "needs_download": True,
        "weights_source": "外部训练的 draft head checkpoint（Qwen3.8-27B 需有对应发布件）",
        "default_n": 4,
        "draft_gib": 0.44,
        "verdict_rule": "α≥0.23 即赚（N=4 摊薄 5 个候选）；上限 ~2-3×",
        "notes": "需 --speculative-config '{\"method\":\"eagle3\",\"model\":\"<path>\"}'；"
                 "无对应 Qwen3.8 公开件则等于要自己训（DSpark/DeepSpec）",
    },
    {
        "name": "dflash",
        "vllm_method": "dflash",
        "needs_download": True,
        "weights_source": "外部训练的 draft checkpoint（DFlash 专用格式）",
        "default_n": 6,
        "draft_gib": 0.44,
        "verdict_rule": "parallel_drafting=True，一次出 N 个候选；收益取决于发布件质量",
        "notes": "speculative.py：method=dflash 时 parallel_drafting=True，"
                 "且必须给 model=草稿路径（None 直接报错）→ 必须下载/训练",
    },
    {
        "name": "draft_model",
        "vllm_method": "draft_model",
        "needs_download": True,
        "weights_source": "一个小的完整 draft 模型（自回归）",
        "default_n": 4,
        "draft_gib": 3.0,
        "verdict_rule": "小模型整步前向，δ 大；通常不如 head 类",
        "notes": "如用 Qwen3.5-9B  draft 27B——需另外一份权重",
    },
]


def method_table(t0_ms: float, mem_bw_gbs: float, alpha_measured: float | None,
                 mtp_head_gib: float, overhead_ms: float = 2.5,
                 ngram_draft_ms: float = 1.5) -> list[dict]:
    """把每种方法在同一把尺子下过一遍：需下载？δ？α*？实测 α 下净收益？."""
    rows = []
    for m in METHODS:
        if m["name"] == "mtp":
            d = draft_step_ms(mtp_head_gib, mem_bw_gbs, overhead_ms)
            n = m["default_n"]
        elif m["name"] in ("ngram_gpu", "suffix"):
            d = ngram_draft_ms
            n = m["default_n"]
        else:
            d = draft_step_ms(m["draft_gib"] or 0.44, mem_bw_gbs, overhead_ms)
            n = m["default_n"]
        be = breakeven_alpha(t0_ms, d, n)
        net = spec_speedup(StepCost(t0_ms, d, n, alpha_measured)) \
            if alpha_measured is not None else None
        rows.append({
            **{k: m.get(k) for k in ("name", "needs_download", "weights_source",
                                     "notes", "verdict_rule")},
            "n": n,
            "draft_ms": round(d, 2),
            "breakeven_alpha": be,
            "net_at_measured_alpha_pct": round((net - 1) * 100, 1) if net else None,
            "net_at_alpha1_pct": round((spec_speedup(
                StepCost(t0_ms, d, n, 1.0)) - 1) * 100, 1),
        })
    return rows


# ────────────────────────── α 实测协议 ──────────────────────────
def measure_alpha(window_s: float = 30.0, interval_s: float = 2.0,
                  port: int = 9070) -> dict:
    """窗口内采样 /metrics 的投机解码指标 → 实测验收率 α / 接受长度.

    这正是"投机解码到底有没有生效/赢没赢"的唯一硬指标：
      draft_delta/verify_delta == 0 → 没开（或没走到 draft 路径）→ 先查配置
      有活动                       → α + 接受长度，对照 breakeven 判赢亏

    窗口内应放真实流量（agent 在跑），或另开终端发请求；纯空窗 NO-DATA。

    **引擎自适应（2026-10-14 补，踩坑记录）**：原实现只读 vLLM 的
    `vllm:spec_decode_num_*_total` 累计计数器。SGLang 不暴露这两个名字
    （它的 spec 指标是 `sglang:spec_accept_length/rate` gauge +
    `sglang:spec_verify_calls_total` 累计计数器）→ 在 SGLang 上恒
    draft_delta=0 → 恒报 NOT-ENABLED，**假警报**（已有 agent 据此得出
    "投机解码没生效"的错误结论，而同服务日志里它自己的请求 meta_info 明写
    spec_num_proposed_drafts=15939 / spec_num_correct_drafts=4138）。
    现在按指标名前缀自动识别引擎；vLLM 路径输出保持原样。
    """
    import re
    import urllib.request

    def _fetch() -> str:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics",
                                        timeout=15) as r:
                return r.read().decode()
        except Exception:
            return ""

    def _spec() -> tuple[float, float, str]:
        """读 /metrics → (draft, accepted, engine)；engine ∈ vllm/sglang/unknown。

        先判引擎再看值：vLLM 计数器可差分，SGLang 是窗口均值 gauge，
        混读会出假警报。
        """
        text = _fetch()
        draft = acc = 0.0
        engine = "unknown"
        for line in text.splitlines():
            if line.startswith("#"):
                continue
            if engine == "unknown" and line.startswith("sglang:"):
                engine = "sglang"
            elif engine == "unknown" and line.startswith("vllm:"):
                engine = "vllm"
            for name in ("vllm:spec_decode_num_draft_tokens_total",
                         "vllm:spec_decode_num_accepted_tokens_total"):
                if line.startswith(name):
                    try:
                        v = float(re.split(r"\s+", line)[-1])
                    except ValueError:
                        continue
                    if "draft" in name:
                        draft = v
                    else:
                        acc = v
        return draft, acc, engine

    def _sglang_gauges() -> dict:
        """SGLang spec  gauge 组 + verify 累计计数器（读不到返回空 dict）。"""
        out = {}
        for line in _fetch().splitlines():
            if line.startswith("#") or not line.startswith("sglang:"):
                continue
            for key in ("spec_accept_length", "spec_accept_rate",
                        "spec_num_draft_tokens", "spec_verify_calls_total"):
                if line.startswith(f"sglang:{key}"):
                    try:
                        out[key] = float(re.split(r"\s+", line)[-1])
                    except ValueError:
                        pass
        return out

    d0, a0, engine = _spec()
    t0 = time.time()

    if engine == "sglang":
        # gauge 是窗口均值（无需差分）；verify_calls_total 差一分活动性，
        # 证明 draft 路径真的在跑（这正是原实现在 SGLang 上误报的根源）。
        g0 = _sglang_gauges()
        v0 = g0.get("spec_verify_calls_total", 0.0)
        samples = [(round(time.time() - t0, 1), v0)]
        while time.time() - t0 < window_s:
            time.sleep(interval_s)
            samples.append((round(time.time() - t0, 1),
                            _sglang_gauges().get("spec_verify_calls_total", 0.0)))
        g1 = _sglang_gauges()
        d_verify = max(0.0, samples[-1][1] - samples[0][1])
        accept_len = g1.get("spec_accept_length")
        accept_rate = g1.get("spec_accept_rate")
        n_draft = g1.get("spec_num_draft_tokens")
        base = {"window_s": window_s, "samples": len(samples), "engine": engine,
                "accept_length": accept_len, "num_draft_tokens": n_draft}
        if d_verify <= 0 and not (accept_len or accept_rate):
            return {**base, "draft_delta": 0.0, "accepted_delta": 0.0,
                    "alpha": None, "verdict": "NOT-ENABLED",
                    "meaning": "窗口内 sglang:spec_verify_calls_total 无增长 → "
                               "投机解码未开启或未生效；先确认启动参数有 "
                               "--speculative-algorithm 且草稿模型加载成功"}
        if d_verify <= 0:
            return {**base, "draft_delta": 0.0, "accepted_delta": 0.0,
                    "alpha": accept_rate, "verdict": "NO-DATA",
                    "meaning": "窗口内无请求（verify 调用零增长），仅有存量 "
                               "gauge 读数；放真实流量再测"}
        meaning = (f"SGLang 投机解码活动中：Δverify_calls={int(d_verify)}；"
                   f"α（=sglang:spec_accept_rate，accepted÷drafted 同义）"
                   f"={accept_rate}；每步接受长度={accept_len}"
                   f"（不开投机为 1.0）；草稿窗={n_draft}。")
        if accept_len is not None and accept_len <= 1.01:
            meaning += "⚠️ 接受长度≈1：草稿几乎全不被接受，等同没开。"
        return {**base, "draft_delta": int(d_verify), "accepted_delta": None,
                "alpha": accept_rate, "verdict": "OK", "meaning": meaning}

    samples = [(round(time.time() - t0, 1), d0, a0)]
    while time.time() - t0 < window_s:
        time.sleep(interval_s)
        d, a, _ = _spec()
        samples.append((round(time.time() - t0, 1), d, a))
    d1, a1 = samples[-1][1], samples[-1][2]
    dd, da = max(0.0, d1 - d0), max(0.0, a1 - a0)
    if dd <= 0:
        return {
            "window_s": window_s, "samples": len(samples), "engine": engine,
            "draft_delta": dd, "accepted_delta": da,
            "alpha": None,
            "verdict": "NOT-ENABLED",
            "meaning": "窗口内没有草稿 token 产生 → 投机解码未开启或未生效；"
                       "先确认 vLLM 启动参数里有 --speculative-config",
        }
    return {
        "window_s": window_s, "samples": len(samples), "engine": engine,
        "draft_delta": dd, "accepted_delta": da,
        "alpha": round(da / dd, 4),
        "verdict": "OK",
        "meaning": "α = Δaccepted/Δdraft；与 breakeven_alpha 比较决定该手段是否值得留",
    }


def mtp_diagnosis(t0_ms: float, mtp_head_gib: float, mem_bw_gbs: float,
                  alpha_measured: float | None = None,
                  overhead_band_ms: tuple[float, float] = (1.0, 4.0),
                  draft_fraction_of_t0: float = 0.3) -> dict:
    """"MTP 加了没变化"的结构化解释 + δ 双锚敏感性区间.

    草稿步 δ 是唯一测不到的输入（没开 MTP 就没有实测），给两个锚：
      * bytes 锚：0.44GiB 权重读 ÷ 带宽 + kernel 固定开销(1-4ms) —— 乐观下界
      * fraction 锚：社区 vLLM 实测"草稿步 ≈ 0.3×target 步" —— 经验上界
    盈亏平衡 α* = δ/t0（N=1）；净收益 =(1+α)/(1+δ/t0)。
    本机 solo 噪声带 ±14%（38-51 tok/s）、并发 ±20% —— |净收益| 小于带的
    变化在 A/B 里不可分辨，这就是"没变化"的物理形态。
    """
    w_ms = mtp_head_gib * 2**30 / (mem_bw_gbs * 1e9) * 1000
    d_bytes = (w_ms + overhead_band_ms[0], w_ms + overhead_band_ms[1])
    d_frac = draft_fraction_of_t0 * t0_ms
    be_band = (d_bytes[0] / t0_ms, d_frac / t0_ms)

    def net_at(a, d):
        return round((spec_speedup(StepCost(t0_ms, d, 1, a)) - 1) * 100, 1)

    out = {
        "t0_ms": round(t0_ms, 2),
        "mtp_head_gib": round(mtp_head_gib, 3),
        "mtp_head_read_ms": round(w_ms, 3),
        "draft_ms_bytes_anchor": [round(d_bytes[0], 2), round(d_bytes[1], 2)],
        "draft_ms_fraction_anchor": round(d_frac, 2),
        "breakeven_alpha_band": [round(be_band[0], 3), round(be_band[1], 3)],
        "n": 1,
        "noise_band_pct": 14,
        "net_pct_at_alpha": {
            str(a): {"bytes_lo": net_at(a, d_bytes[0]),
                     "bytes_hi": net_at(a, d_bytes[1]),
                     "fraction": net_at(a, d_frac)}
            for a in (0.2, 0.3, 0.5, 0.7, 1.0)
        },
        "measured_alpha": alpha_measured,
        "verdict": None,
        "why_invisible": None,
    }
    if alpha_measured is None:
        out["why_invisible"] = (
            f"N=1 草稿只把一遍权重读取摊到 ≤2 个 token：净收益上限 "
            f"(1+α)/(1+δ/t0)，δ 双锚下 α=1 也只有 "
            f"{net_at(1.0, d_frac):+.0f}%~{net_at(1.0, d_bytes[0]):+.0f}%；"
            f"而本机 solo 实测噪声带 ±14%、并发邻居进来后 ±20% —— "
            f"小于带的收益在 A/B 里根本不可分辨。"
            f"所以“没变化”= 物理预期，不是配置错误；"
            f"先用 `perfcheck alpha` 确认它真的开着并测出 α。")
    else:
        out["verdict"] = (
            "NET-GAIN" if net_at(alpha_measured, d_bytes[0]) > 14 else
            "NET-LOSS" if net_at(alpha_measured, d_frac) < -14 else "MARGINAL")
        out["why_invisible"] = (
            f"实测 α={alpha_measured} → 净收益 {net_at(alpha_measured, d_frac):+.0f}%"
            f"（fraction 锚）~ {net_at(alpha_measured, d_bytes[0]):+.0f}%"
            f"（bytes 锚）。与 ±14% 噪声带比较即得是否可测。")
    return out
