"""L4 verdict — 对照裁决层：把实测和理论/基线放在一起下结论.

两种裁决：
  1. efficiency  实测 ÷ roofline 理论  → "离物理上限多远"
  2. ab_compare  配置 B 相对基线 A      → "这个改动是增益/中性/回退"

A/B 协议（必须遵守，否则数字不可比）：
  * 同工况：同一 prompt 集、同一并发、同一 max_tokens、温度 0。
  * 同环境：同一 vLLM 版本、同一显存水位（KV 占用差 >10pp 要重测）。
  * 各 ≥3 次取中位（decode 抖动大，均值会被冷启动污染）。
  * 换 flag/换引擎 = 占 9070 → 走 AGENTS.md 三阶段生命周期
    （Phase1 记录现状 / Phase2 timeout 300 / Phase3 恢复原模型），
    perfcheck 只负责把两组数字收进来算 delta，不负责启停。
"""

from __future__ import annotations

import json
import statistics
import time


def efficiency_report(theory: dict, measured: dict) -> dict:
    """theory/measured 键对齐后逐项算效率%.  判读：<60 配置问题, 60-85 正常, >90 复核理论."""
    out = {}
    for k in theory:
        if k in measured and theory[k]:
            eff = measured[k] / theory[k] * 100
            verdict = ("REVIEW-THEORY" if eff > 90 else
                       "OK" if eff >= 60 else
                       "CONFIG-ISSUE" if eff >= 40 else "BROKEN")
            out[k] = {"theory": round(theory[k], 1),
                      "measured": round(measured[k], 1),
                      "efficiency_pct": round(eff, 1),
                      "verdict": verdict}
    return out


def ab_compare(baseline: list[dict], candidate: list[dict],
               metric: str = "warm_tok_s",
               neutral_band: float = 5.0) -> dict:
    """两组重复测量（list of dict，含 metric 键）→ 中位 + delta + 裁决.

    neutral_band: |delta%| 在此范围内记 NEUTRAL（噪声带，默认 ±5%）。
    投机解码另看 acceptance_rate（见 telemetry.acceptance_rate）：
      验收率 < 0.5 → 即使 tok/s 微涨也不值得（草稿算力成本 + 复杂度）。
    """
    def med(rows):
        xs = [r[metric] for r in rows if r.get(metric) is not None]
        return statistics.median(xs) if xs else None
    b, c = med(baseline), med(candidate)
    if b is None or c is None or not b:
        return {"metric": metric, "baseline": b, "candidate": c,
                "delta_pct": None, "verdict": "NO-DATA"}
    delta = (c - b) / b * 100
    verdict = ("GAIN" if delta > neutral_band else
               "REGRESSION" if delta < -neutral_band else
               "NEUTRAL")
    return {"metric": metric,
            "baseline_median": round(b, 2),
            "candidate_median": round(c, 2),
            "delta_pct": round(delta, 2),
            "neutral_band_pct": neutral_band,
            "verdict": verdict,
            "note": "NEUTRAL 的常见原因：投机解码净收益随验收率 α 塌缩（MTP N=1 的 α*≈δ/t0，本机 δ 双锚 0.05-0.31；EAGLE N=4 ≈0.23，δ=1.5ms 模型）；用 telemetry/spec 的 spec_decode 验收率判别，见 docs/perfcheck-verification-framework.md §4"}


def render_markdown(title: str, sections: list[tuple[str, dict | list]],
                    assets: dict | None = None) -> str:
    """把各层结果拼成一份可归档的 Markdown 报告."""
    L = [f"# {title}", "",
         f"> 生成: {time.strftime('%Y-%m-%d %H:%M:%S')}  工具: perfcheck v0.1", ""]
    if assets:
        hw, mo = assets.get("hardware", {}), assets.get("model", {})
        L += ["## L0 资产（事实输入）", "",
              f"- GPU: {hw.get('name')} × {hw.get('gpu_count')}, "
              f"{hw.get('memory_total_gib', 0):.0f} GiB, "
              f"带宽 {hw.get('memory_bandwidth_gbs')} GB/s (标称)",
              f"- 权重: {mo.get('weight_bytes_gib', 0):.2f} GiB ({mo.get('weight_bytes_source')}), "
              f"MTP 头 {mo.get('mtp_head_bytes_gib', 0):.2f} GiB, "
              f"层 {mo.get('layer_types')}", ""]
    for name, body in sections:
        L.append(f"## {name}")
        L.append("")
        is_eff = (isinstance(body, dict) and body and
                  all(isinstance(v, dict) and "efficiency_pct" in v for v in body.values()))
        if is_eff:
            L.append("| 指标 | 理论 | 实测 | 效率 | 判读 |")
            L.append("|---|---|---|---|---|")
            for k, v in body.items():
                L.append(f"| {k} | {v.get('theory')} | {v.get('measured')} | "
                         f"{v.get('efficiency_pct')}% | {v.get('verdict')} |")
        else:
            L.append("```json")
            L.append(json.dumps(body, ensure_ascii=False, indent=1))
            L.append("```")
        L.append("")
    L += ["---", "*报告仅含只读测量；任何 A/B 改动须走 AGENTS.md 测试生命周期。*", ""]
    return "\n".join(L)
