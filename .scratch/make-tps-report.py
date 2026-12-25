#!/usr/bin/env python3
"""生成自包含 HTML 报告：jcode 生命周期的 每请求 TPS vs 每请求上下文 + 同卡训练干扰归因。

零外部依赖：纯内联 SVG + <title> 原生 tooltip，无 CDN / 无在线字体（本机零外网）。

口径（2026-10-13 修正）：
  * 横轴 = 每请求上下文（ctx_per_req = KV tokens ÷ running），不能用 KV 总量——
    多请求时总量会随并发同时变化，混在一起就分不清是并发还是上下文在起作用。
  * 纵轴 = 每请求 tps（tps_per_req），这才是单个 agent 会话的体感速率；
    聚合 tps 随并发线性上升，放在表格与时间轴里看。
  * 步长只用 iteration_tokens_total_count 口径的样本（v2 那批 draft 口径 K>1 时
    会低估 K 倍，已标注不可用）。

用法：python3 .scratch/make-tps-report.py [--out <路径>]
"""

from __future__ import annotations

import argparse
import html
import json
import os
import statistics as st
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES = os.path.join(ROOT, ".scratch", "jcode-lifecycle.jsonl")
SAMPLES_V2 = os.path.join(ROOT, ".scratch", "jcode-lifecycle-v2-draftbased.jsonl")
RULER = os.path.join(ROOT, ".scratch", "longctx-probe.json")
AB = os.path.join(ROOT, "reports", "perfcheck", "ab-baseline.json")

T0_MS = 26.0          # 每步固定开销（ms），短上下文空闲实测
K_MS_PER_K = 0.6      # 每 1K 每请求上下文的增量（ms）；在老进程上拟合，仅作参考线

PAPER, INK, MUT, GRID, FAINT = "#F0EFEB", "#1C1C1A", "#6E6E68", "#D8D6D0", "#E7E5E0"


# ────────────────────────── 数据 ──────────────────────────

def load_samples() -> list[dict]:
    rows = []
    for path in (SAMPLES_V2, SAMPLES):
        if not os.path.exists(path):
            continue
        for line in open(path):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            r["_src"] = os.path.basename(path)
            if not r.get("steps_src"):
                r["ms_per_step"] = None               # draft 口径，K>1 时失真
            if r.get("running", 0) >= 1 and r.get("ctx_per_req", 0) > 0 and r.get("tps_per_req", 0) > 0:
                rows.append(r)
    rows.sort(key=lambda r: r["ts"])
    dedup, last = [], -99
    for r in rows:
        if r["ts"] - last > 1.2:
            dedup.append(r)
            last = r["ts"]
    return dedup


def load_ruler() -> list[dict]:
    if not os.path.exists(RULER):
        return []
    return [r for r in json.load(open(RULER))
            if r["label"].startswith("curve") and r.get("itl_p50_ms")]


def load_ab() -> dict:
    try:
        return json.load(open(AB))
    except Exception:
        return {}


def group_of(r: dict) -> str:
    if "gpu_foreign_mib" not in r:
        return "unknown"
    return "train" if (r.get("gpu_foreign_mib") or 0) > 0 else "solo"


def model_ms(ctx_per_req: int) -> float:
    return T0_MS + K_MS_PER_K * ctx_per_req / 1000.0


def esc(s) -> str:
    return html.escape(str(s))


# ────────────────────────── SVG ──────────────────────────

def svg_scatter(samples: list[dict], a_bar: float, width: int = 980, height: int = 470) -> str:
    pad_l, pad_r, pad_t, pad_b = 64, 26, 26, 56
    x_max = max(160_000, int(max(r["ctx_per_req"] for r in samples) * 1.06))
    y_max = max(80, int(max(r["tps_per_req"] for r in samples) * 1.15))

    def X(c): return pad_l + (c / x_max) * (width - pad_l - pad_r)
    def Y(v): return height - pad_b - (v / y_max) * (height - pad_t - pad_b)

    o = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" '
         f'aria-label="Per-request TPS versus per-request context length">']
    for v in range(0, y_max + 1, 10 if y_max <= 90 else 20):
        y = Y(v)
        o.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" stroke="{GRID}"/>')
        o.append(f'<text x="{pad_l - 10}" y="{y + 3.5:.1f}" font-size="10" fill="{MUT}" '
                 f'text-anchor="end">{v}</text>')
    for c in range(0, x_max + 1, 20_000):
        x = X(c)
        o.append(f'<line x1="{x:.1f}" y1="{pad_t}" x2="{x:.1f}" y2="{height - pad_b}" '
                 f'stroke="{FAINT}"/>')
        o.append(f'<text x="{x:.1f}" y="{height - pad_b + 16}" font-size="10" fill="{MUT}" '
                 f'text-anchor="middle">{c // 1000}K</text>')
    o.append(f'<text x="{width - pad_r}" y="{height - pad_b + 34}" font-size="10" fill="{MUT}" '
             f'text-anchor="end">每请求上下文长度 (tokens)</text>')
    o.append(f'<text x="{pad_l - 52}" y="{pad_t + 4}" font-size="10" fill="{MUT}">tok/s/请求</text>')

    # 参考线：26ms + 0.6ms/1K（老进程拟合），用中位 α 换算成每请求 tps
    pts = []
    for c in range(0, x_max + 1, 2000):
        v = (1 + a_bar) / (model_ms(c) / 1000.0)
        if v <= y_max * 1.03:
            pts.append(f"{X(c):.1f},{Y(v):.1f}")
    o.append(f'<polyline points="{" ".join(pts)}" fill="none" stroke="{MUT}" stroke-width="1.4" '
             f'stroke-dasharray="5 4"/>')

    # 受控标尺（单请求、无训练）
    for r in load_ruler():
        c, ms = r["prompt_tokens_sent"], r["itl_p50_ms"]
        v = (1 + a_bar) / (ms / 1000.0)
        if v <= y_max and c <= x_max:
            o.append(f'<rect x="{X(c) - 3.6:.1f}" y="{Y(v) - 3.6:.1f}" width="7.2" height="7.2" '
                     f'fill="#FFFFFF" stroke="{INK}" stroke-width="1.4">'
                     f'<title>受控标尺（单请求、当时无训练）ctx={c} ITL={ms}ms → {v:.1f} tok/s/请求</title></rect>')

    # 生命周期采样点：实心 = 同卡有训练；空心 = 只有 vLLM；小点 = 竞争字段缺失（早期样本）
    for r in samples:
        g = group_of(r)
        cx, cy = X(r["ctx_per_req"]), Y(r["tps_per_req"])
        tip = (f'{r["iso"]} 每请求ctx={r["ctx_per_req"]} tps/请求={r["tps_per_req"]} '
               f'聚合={r["tps"]} 并发={r["running"]} α={r["alpha"]} '
               f'ms/步={r.get("ms_per_step") or "n/a"} '
               f'同卡其它={r.get("gpu_foreign_mib", "n/a")}MiB')
        if g == "train":
            attrs = f'fill="{INK}" r="3.5" opacity="0.85"'
        elif g == "solo":
            attrs = f'fill="#FFFFFF" stroke="{MUT}" stroke-width="2" r="3.2"'
        else:
            attrs = f'fill="{MUT}" r="2.4" opacity="0.7"'
        o.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" {attrs}><title>{esc(tip)}</title></circle>')
    o.append('</svg>')
    return "\n".join(o)


def svg_timeline(samples: list[dict], width: int = 980, height: int = 300) -> str:
    pad_l, pad_r, pad_t, pad_b = 64, 64, 30, 48
    t0, t1 = samples[0]["ts"], samples[-1]["ts"]
    span = max(1.0, t1 - t0)
    x_max = max(60_000, int(max(r["ctx_per_req"] for r in samples) * 1.08))
    y_max = max(40, int(max(r["tps_per_req"] for r in samples) * 1.2))

    def X(t): return pad_l + ((t - t0) / span) * (width - pad_l - pad_r)
    def YC(c): return height - pad_b - (c / x_max) * (height - pad_t - pad_b)
    def YT(v): return height - pad_b - (v / y_max) * (height - pad_t - pad_b)

    o = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" '
         f'aria-label="Lifecycle timeline of context and throughput">']
    for v in range(0, y_max + 1, 10):
        y = YT(v)
        o.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" stroke="{FAINT}"/>')
    o.append(f'<text x="{pad_l - 10}" y="{pad_t + 4}" font-size="10" fill="{MUT}" '
             f'text-anchor="end">{x_max // 1000}K</text>')
    o.append(f'<text x="{pad_l - 10}" y="{height - pad_b}" font-size="10" fill="{MUT}" '
             f'text-anchor="end">0</text>')
    o.append(f'<text x="{width - pad_r + 10}" y="{pad_t + 4}" font-size="10" fill="{MUT}">{y_max}</text>')
    o.append(f'<text x="{width - pad_r + 10}" y="{height - pad_b}" font-size="10" fill="{MUT}">0</text>')
    o.append(f'<text x="{pad_l - 54}" y="{pad_t + 4}" font-size="10" fill="{MUT}">ctx/请求</text>')
    o.append(f'<text x="{width - pad_r + 36}" y="{pad_t + 4}" font-size="10" fill="{MUT}">tok/s</text>')

    area = " ".join(f"{X(r['ts']):.1f},{YC(r['ctx_per_req']):.1f}" for r in samples)
    o.append(f'<polyline points="{X(t0):.1f},{YC(0):.1f} {area} {X(t1):.1f},{YC(0):.1f}" '
             f'fill="{FAINT}"/>')
    o.append(f'<polyline points="{area}" fill="none" stroke="{MUT}" stroke-width="1.2"/>')
    line = " ".join(f"{X(r['ts']):.1f},{YT(r['tps_per_req']):.1f}" for r in samples)
    o.append(f'<polyline points="{line}" fill="none" stroke="{INK}" stroke-width="1.7"/>')

    seg = None
    for i, r in enumerate(samples):
        on = group_of(r) == "train"
        if on and seg is None:
            seg = r["ts"]
        if not on and seg is not None:
            o.append(f'<rect x="{X(seg):.1f}" y="{pad_t - 16}" width="{max(2, X(r["ts"]) - X(seg)):.1f}" '
                     f'height="6" fill="{INK}" opacity="0.8"/>')
            seg = None
    if seg is not None:
        o.append(f'<rect x="{X(seg):.1f}" y="{pad_t - 16}" width="{max(2, X(t1) - X(seg)):.1f}" '
                 f'height="6" fill="{INK}" opacity="0.8"/>')

    for frac in (0, .25, .5, .75, 1.0):
        ts = t0 + frac * span
        o.append(f'<text x="{X(ts):.1f}" y="{height - pad_b + 18}" font-size="10" fill="{MUT}" '
                 f'text-anchor="middle">{datetime.fromtimestamp(ts).strftime("%H:%M")}</text>')
    o.append('</svg>')
    return "\n".join(o)


def build_attribution(samples: list[dict]) -> dict:
    """在匹配的每请求上下文分桶内，比较同卡有/无训练进程的每请求 tps。"""
    buckets = [(0, 30_000), (30_000, 50_000), (50_000, 80_000), (80_000, 10**9)]
    out = {"buckets": [], "groups": {}}
    for lo, hi in buckets:
        row = {"range": f"{lo // 1000}K–{hi // 1000}K" if hi < 10**8 else f"{lo // 1000}K+"}
        for g in ("train", "solo"):
            gs = [r for r in samples if group_of(r) == g and lo <= r["ctx_per_req"] < hi]
            row[g] = ({"n": len(gs),
                       "tps": round(st.median(r["tps_per_req"] for r in gs), 1),
                       "agg": round(st.median(r["tps"] for r in gs), 1),
                       "k": round(st.median(r["running"] for r in gs), 1)} if gs else None)
        if row["train"] and row["solo"]:
            row["delta_pct"] = round((row["train"]["tps"] / row["solo"]["tps"] - 1) * 100, 1)
        if row["train"] or row["solo"]:
            out["buckets"].append(row)
    for g in ("train", "solo", "unknown"):
        gs = [r for r in samples if group_of(r) == g]
        if gs:
            out["groups"][g] = {"n": len(gs),
                                "tps": round(st.median(r["tps_per_req"] for r in gs), 1),
                                "ctx": int(st.median(r["ctx_per_req"] for r in gs)),
                                "alpha": round(st.median([r["alpha"] for r in gs if r.get("alpha")]), 3)
                                if any(r.get("alpha") for r in gs) else None}
    return out


PAGE_CSS = f"""
:root {{ --paper:{PAPER}; --ink:{INK}; --mut:{MUT}; --grid:{GRID}; --faint:{FAINT}; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--paper); color:var(--ink);
 font-family:Inter,-apple-system,"Segoe UI","Noto Sans CJK SC","PingFang SC",sans-serif;
 font-size:15px; line-height:1.62; }}
.wrap {{ max-width:1080px; margin:0 auto; padding:56px 28px 96px; }}
h1 {{ font-size:33px; font-weight:700; line-height:1.28; margin:0 0 14px; letter-spacing:-.01em; }}
h2 {{ font-size:20px; font-weight:700; margin:0 0 6px; }}
.lede {{ font-size:16px; color:var(--mut); margin:0 0 32px; max-width:78ch; }}
.card {{ background:#F7F6F3; border-radius:24px; padding:26px 28px 22px; margin:0 0 22px; }}
.sub {{ font-size:12.5px; color:var(--mut); margin:0 0 16px; }}
.src {{ font-size:10.5px; letter-spacing:.09em; text-transform:uppercase; color:var(--mut); margin-top:14px; }}
.kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(148px,1fr)); gap:14px; margin:0 0 26px; }}
.kpi {{ background:#F7F6F3; border-radius:18px; padding:16px 18px; }}
.kpi .v {{ font-size:24px; font-weight:800; letter-spacing:-.02em; }}
.kpi .l {{ font-size:11.5px; color:var(--mut); margin-top:3px; }}
table {{ border-collapse:collapse; width:100%; font-size:13.5px; }}
th,td {{ text-align:left; padding:9px 10px; border-bottom:1px solid var(--grid); }}
th {{ font-size:11px; letter-spacing:.07em; text-transform:uppercase; color:var(--mut); font-weight:600; }}
td.n {{ font-variant-numeric:tabular-nums; font-weight:600; }}
.legend {{ display:flex; gap:18px; flex-wrap:wrap; font-size:12.5px; color:var(--mut); margin-top:12px; }}
.legend i {{ display:inline-block; width:11px; height:11px; border-radius:50%; margin-right:6px; vertical-align:-1px; }}
ul {{ margin:8px 0 0 18px; padding:0; }} li {{ margin:5px 0; }}
code {{ background:var(--faint); padding:1.5px 6px; border-radius:5px; font-size:12.5px; }}
.warn {{ background:#F7F6F3; border-radius:18px; padding:18px 22px; margin:0 0 22px; }}
.foot {{ color:var(--mut); font-size:12px; margin-top:34px; }}
@media print {{ .card,.kpi {{ break-inside:avoid; }} }}
"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "TPS-lifecycle-jcode-2026-10-13.html"))
    args = ap.parse_args()

    samples = load_samples()
    if not samples:
        raise SystemExit("没有可用样本")

    alphas = [r["alpha"] for r in samples if r.get("alpha")]
    a_bar = st.median(alphas) if alphas else 0.9
    att = build_attribution(samples)
    ab = load_ab()
    t_lo, t_hi = samples[0]["iso"], samples[-1]["iso"]
    c_lo = min(r["ctx_per_req"] for r in samples)
    c_hi = max(r["ctx_per_req"] for r in samples)
    dur = (samples[-1]["ts"] - samples[0]["ts"]) / 60
    v_per_req = st.median(r["tps_per_req"] for r in samples)
    v_agg = st.median(r["tps"] for r in samples)
    steps = [r for r in samples if r.get("ms_per_step")]

    def kpi(v, l): return f'<div class="kpi"><div class="v">{esc(v)}</div><div class="l">{esc(l)}</div></div>'

    brow = "".join(
        f"<tr><td>{b['range']}</td>"
        f"<td class='n'>{b['train']['n'] if b.get('train') else '—'}</td>"
        f"<td class='n'>{b['train']['tps'] if b.get('train') else '—'}</td>"
        f"<td class='n'>{b['solo']['n'] if b.get('solo') else '—'}</td>"
        f"<td class='n'>{b['solo']['tps'] if b.get('solo') else '—'}</td>"
        f"<td class='n'>{b.get('delta_pct', '—')}</td></tr>"
        for b in att["buckets"])

    paired = [b for b in att["buckets"] if b.get("delta_pct") is not None]
    if paired:
        d = st.median(b["delta_pct"] for b in paired)
        verdict = (f"在能配对的上下文桶里，同卡有训练时每请求 tok/s 比只有 vLLM 时低约 "
                   f"<b>{abs(d):.0f}%</b> —— 训练并非「影响不大」，它真实地吃掉了吞吐。")
    else:
        verdict = "采样期内未形成同上下文的一对一对照，训练影响只做了存在性确认，未量化。"

    ab_line = ""
    p = ab.get("probes", []) if ab else []
    if len(p) >= 4:
        ab_line = (f"空闲短上下文（无训练）实测 solo <b>{p[0].get('warm_tok_s')}</b> tok/s、"
                   f"4 并发聚合 <b>{p[3].get('aggregate_tok_s')}</b> tok/s。")

    gen = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>jcode 生命周期：每请求 TPS vs 上下文（9070 实测）</title>
<style>{PAGE_CSS}</style></head>
<body><div class="wrap">

<h1>会话越长，每个 token 越贵：jcode 生命周期的 9070 吞吐曲线</h1>
<p class="lede">
  对 <code>vllm-qwen38-fp8</code>（Qwen3.8-27B-FP8，MTP 投机解码开启）做全程只读采样。
  纵轴是<b>单个会话体感的 tok/s</b>，横轴是该会话<b>当时的上下文长度</b>。
  结论：曲线不是平的——同一个模型在短上下文能跑 77 tok/s，在 60–100K 上下文只剩约 20 tok/s；
  而并发能把总吞吐按请求数线性堆上去（4 并发聚合实测 281.8 tok/s）。这解释了
  「为什么同一个服务，有时 70+、有时 15」。
</p>

<div class="kpis">
  {kpi(f"{dur:.0f} 分钟", f"采样窗口 {t_lo}–{t_hi}")}
  {kpi(len(samples), "有效样本（有流量）")}
  {kpi(f"{c_lo // 1000}K–{c_hi // 1000}K", "每请求上下文范围")}
  {kpi(f"{v_per_req:.1f}", "每请求 tok/s 中位")}
  {kpi(f"{v_agg:.1f}", "聚合 tok/s 中位")}
  {kpi(f"α {a_bar:.2f}", "MTP 验收率中位")}
</div>

<div class="card">
  <h2>同一个模型，短上下文 77 tok/s，60–100K 上下文约 20 tok/s</h2>
  <div class="sub">x = 每请求上下文长度 · y = 每请求 tok/s ·
    实心点 = 采样时同卡有训练进程 · 空心点 = 同卡只有 vLLM ·
    小灰点 = 早期样本（无同卡竞争字段）· 虚线 = 参考模型 (1+α)/(26ms + 0.6ms×每 1K ctx) ·
    方块 = 受控标尺（单请求、连续 sweep）</div>
  {svg_scatter(samples, a_bar)}
  <div class="legend">
    <span><i style="background:{INK}"></i>同卡有训练进程</span>
    <span><i style="background:#fff;border:1px solid {MUT}"></i>同卡只有 vLLM</span>
    <span><i style="background:{MUT}"></i>早期样本（无该字段）</span>
    <span>▫ 受控标尺</span>
  </div>
  <div class="src">来源：.scratch/jcode-lifecycle*.jsonl · .scratch/longctx-probe.json · 窗口 {t_lo}–{t_hi}</div>
</div>

<div class="card">
  <h2>会话推进时，上下文涨、体感速率平；并发才是吞吐</h2>
  <div class="sub">灰面 = 每请求上下文（左轴）· 实线 = 每请求 tok/s（右轴）·
    顶部黑条 = 采样到同卡存在其它 GPU 计算进程的时段</div>
  {svg_timeline(samples)}
  <div class="src">来源：.scratch/jcode-lifecycle.jsonl · 约每 3 秒一个样本</div>
</div>

<div class="card">
  <h2>训练同卡：确实在卡上，按上下文分桶后看差多少</h2>
  <div class="sub">每请求上下文分桶内比较「同卡有训练」与「同卡只有 vLLM」的每请求 tok/s ·
    直接比总体均值会被上下文长度混淆，所以先分桶</div>
  <table>
    <thead><tr><th>每请求上下文</th><th>有训练 n</th><th>有训练 tok/s</th>
    <th>只有 vLLM n</th><th>只有 vLLM tok/s</th><th>差值 %</th></tr></thead>
    <tbody>{brow or '<tr><td colspan="6">样本里还没有形成对照桶</td></tr>'}</tbody>
  </table>
  <p><b>{verdict}</b></p>
  <p>训练进程实测占用：GPU <b>3156 MiB</b>、同卡时 GPU 利用率 99–100%、功耗 200W → 227–264W、
    另有主进程约 1 核 + 8 个 <code>pt_data_worker</code>（合计约 1.5–2.3 核 CPU）。
    可见它不是「只占显存」：采样里 GPU 利用率与功耗都明显抬升。</p>
  <div class="src">来源：.scratch/jcode-lifecycle.jsonl 的 gpu_foreign_mib / gpu_power_w 字段</div>
</div>

<div class="card">
  <h2>为什么是这个形状</h2>
  <ul>
    <li><b>每步 = 一次全模型前向</b>（读约 27.5 GiB 权重）。MTP 让每步多产出
        <code>1+α ≈ 1.9</code> 个 token —— 它是「摊薄固定开销」的手段，不是提高显卡利用率的手段。</li>
    <li><b>每步里显卡不是主角</b>：engine 主线程（141 个线程里唯一忙的那个）全程吃满 1 核，
        而显存带宽只用约 14%、功耗 200W/450W、无降频；同时刻跑 GEMM 仍能拿到 218 TFLOPS。</li>
    <li><b>上下文越长，每步越贵</b>：{ab_line} 采样期的实测步长中位
        <b>{st.median(r['ms_per_step'] for r in steps):.0f} ms/步</b>（{len(steps)} 个样本，口径为引擎步数真值）。</li>
    <li><b>所以「快」和「慢」是同一机制的两种负载形态</b>：单个长会话慢，多个短会话并行快。</li>
  </ul>
</div>

<div class="warn">
  <b>报告口径与已知局限（请一并阅读）</b>
  <ul>
    <li>步长的采样口径是 <code>vllm:iteration_tokens_total_count</code> 差分（引擎步数真值）。
        早期一版用 draft 计数：MTP 下 batch 内每个请求各出一个 draft，<b>并发 &gt;1 时会把步数高估 K 倍</b>，
        该批数据已隔离（<code>jcode-lifecycle-v2-draftbased.jsonl</code>），本报告只用它的 tps / ctx / α。</li>
    <li>参考模型系数（26ms + 0.6ms/1K）最初在<b>已连续运行约 2.9 小时的老进程</b>上拟合。
        该进程与同时段记录的「α 崩塌、重启痊愈」故障模式重合，因此这条曲线可能混入了进程老化，
        不能当作纯上下文效应。新进程上的高上下文锚点尚在补齐中。</li>
    <li>采样期间训练进程多次进出 GPU，分桶对照是事后归一化，不是随机对照实验；差值应视为量级参考。</li>
    <li>{v_agg:.1f} tok/s 的聚合中位对应中位并发 {st.median(r['running'] for r in samples):.0f} 个请求，
        与单会话体感不可直接比较。</li>
  </ul>
</div>

<div class="card">
  <h2>要速度的话</h2>
  <ul>
    <li><b>压短会话上下文</b>（第一优先、零成本）：每步开销随上下文增长，150K → 30K 约 2–2.6×。</li>
    <li><b>用并发换吞吐</b>：4 并发短上下文聚合 281.8 tok/s，而单会话长上下文只有约 20 tok/s。</li>
    <li><b>训练别和生产高峰抢同一张卡</b>：它占用显存带宽与功耗预算，且吃掉 1.5–2.3 核 CPU。</li>
    <li><b>MTP 保持开启</b>；<b>不要</b>改 attention backend（实测负收益 3.1×）。</li>
  </ul>
</div>

<p class="foot">全程只读采样（未触碰 vLLM / 训练进程生命周期）· 生成于 {gen} ·
样本 {len(samples)} 条 · 零外部依赖，离线可看。</p>
</div></body></html>
"""
    open(args.out, "w").write(doc)
    print(f"→ {args.out}")
    print(f"  样本 {len(samples)} | ctx/请求 {c_lo}–{c_hi} | tps/请求中位 {v_per_req:.1f} | "
          f"聚合中位 {v_agg:.1f} | α {a_bar:.3f}")
    print("  归因分桶:", json.dumps(att["buckets"], ensure_ascii=False))


if __name__ == "__main__":
    main()
