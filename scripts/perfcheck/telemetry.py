"""L3 telemetry — 生产遥测层（纯读 /metrics + 历史 CSV）.

两个数据源：
  * 实时 /metrics    当前进程计数（TTFT/e2e/ITL 的 sum+count、prefix 命中、
                     KV 占用、running/waiting、spec_decode 验收/草稿 token）。
  * 历史 CSV         ~/vllm-logs/metrics-YYYY-MM-DD.log（scraper 每秒采样，
                     列格式固定），用于看"一天/一周的趋势与负载分布"。

注意：vLLM 的 *_seconds_sum/count 是**本进程启动以来的累计值**，不是瞬时。
看"现在多快"要取两个采样点的差（差分），看"平均多快"用累计 sum/count。
"""

from __future__ import annotations

import os
import re
import time
import urllib.request

PORT = 9070
BASE = f"http://127.0.0.1:{PORT}"


def _parse_metrics_text(text: str) -> dict[str, float]:
    """Prometheus 文本 → {指标名: 值}（纯函数，单测直接喂文本）.

    坑 1：值可能是科学计数法（2.17e+06）→ 字符类必须含 +；
    坑 2：同名多标签指标（request_success_total{finished_reason=...}）按系列求和，
    只留最后一个系列会把 length/stop 混丢（曾致 requests_total=0）。
    """
    out = {}
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        m = re.match(r'^(\S+?)(?:\{[^}]*\})?\s+([-+eE\d.]+)$', line)
        if m:
            try:
                out[m.group(1)] = out.get(m.group(1), 0.0) + float(m.group(2))
            except ValueError:
                pass
    return out


def _fetch_metrics() -> dict[str, float]:
    try:
        with urllib.request.urlopen(f"{BASE}/metrics", timeout=15) as r:
            return _parse_metrics_text(r.read().decode())
    except Exception:
        return {}


def snapshot() -> dict:
    """当前累计型指标 + 派生均值."""
    m = _fetch_metrics()
    g = lambda k: m.get(k, 0.0)
    ttft_sum, ttft_cnt = g("vllm:time_to_first_token_seconds_sum"), g("vllm:time_to_first_token_seconds_count")
    itl_sum, itl_cnt = g("vllm:inter_token_latency_seconds_sum"), g("vllm:inter_token_latency_seconds_count")
    e2e_sum, e2e_cnt = g("vllm:e2e_request_latency_seconds_sum"), g("vllm:e2e_request_latency_seconds_count")
    q_sum, q_cnt = g("vllm:request_queue_time_seconds_sum"), g("vllm:request_queue_time_seconds_count")
    p_sum, p_cnt = g("vllm:request_prefill_time_seconds_sum"), g("vllm:request_prefill_time_seconds_count")
    d_sum, d_cnt = g("vllm:request_decode_time_seconds_sum"), g("vllm:request_decode_time_seconds_count")
    return {
        "ts": time.time(),
        "avg_ttft_s": round(ttft_sum / ttft_cnt, 3) if ttft_cnt else None,
        "avg_tpot_s": round(itl_sum / itl_cnt, 5) if itl_cnt else None,
        "avg_itl_tok_s": round(1.0 / (itl_sum / itl_cnt), 1) if itl_cnt else None,
        "avg_e2e_s": round(e2e_sum / e2e_cnt, 3) if e2e_cnt else None,
        "avg_queue_s": round(q_sum / q_cnt, 3) if q_cnt else None,
        "avg_prefill_s": round(p_sum / p_cnt, 3) if p_cnt else None,
        "avg_decode_s": round(d_sum / d_cnt, 3) if d_cnt else None,
        "requests_total": int(g("vllm:request_success_total")),
        "gen_tokens_total": int(g("vllm:generation_tokens_total")),
        "prompt_tokens_total": int(g("vllm:prompt_tokens_total")),
        "prefix_hit_rate": round(g("vllm:prefix_cache_hits_total") / g("vllm:prefix_cache_queries_total"), 4)
            if g("vllm:prefix_cache_queries_total") else None,
        "kv_cache_usage_perc": g("vllm:kv_cache_usage_perc"),
        "running": int(g("vllm:num_requests_running")),
        "waiting": int(g("vllm:num_requests_waiting")),
        # 投机解码：只在 --speculative-config 打开后才有非零值
        "spec_draft_tokens": int(g("vllm:spec_decode_num_draft_tokens_total")),
        "spec_accepted_tokens": int(g("vllm:spec_decode_num_accepted_tokens_total")),
    }


def acceptance_rate(window_snapshots: list[dict]) -> float | None:
    """由两个 snapshot 差分算 spec_decode 验收率（0-1）.

    这是"投机手段是否真的赢"的唯一硬指标：
      < 0.5  基本是白干甚至亏（草稿本身有算力成本）
      0.5-0.7 边际，看算力富余
      > 0.8  明确正收益
    """
    if len(window_snapshots) < 2:
        return None
    a, b = window_snapshots[0], window_snapshots[-1]
    d_draft = b["spec_draft_tokens"] - a["spec_draft_tokens"]
    d_acc = b["spec_accepted_tokens"] - a["spec_accepted_tokens"]
    if d_draft <= 0:
        return None
    return round(d_acc / d_draft, 4)


def daily_csv_rows(date_str: str, logs_dir: str | None = None) -> list[dict]:
    """读 ~/vllm-logs/metrics-<date>.log 的一行行采样（CSV）."""
    logs_dir = logs_dir or os.path.expanduser("~/vllm-logs")
    path = os.path.join(logs_dir, f"metrics-{date_str}.log")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        lines = f.read().splitlines()
    if not lines:
        return []
    # 第 1 行是 "# " 前缀的注释表头
    if lines[0].startswith("#"):
        header = [c.strip() for c in lines[0][1:].split(",")]
        body = lines[1:]
    else:
        header = [c.strip() for c in lines[0].split(",")]
        body = lines[1:]
    rows = []
    for ln in body:
        parts = [p.strip() for p in ln.split(",")]
        if len(parts) != len(header):
            continue
        rows.append(dict(zip(header, parts)))
    return rows


def day_summary(date_str: str, logs_dir: str | None = None) -> dict:
    """一天 CSV 的负载画像：峰值并发、TTFT/ITL 分布、prefix 命中、GPU 占用."""
    rows = daily_csv_rows(date_str, logs_dir)
    if not rows:
        return {"date": date_str, "n_samples": 0}
    f = lambda k: [float(r[k]) for r in rows if r.get(k) not in (None, "", "0")]
    running = f("req_running")
    waiting = f("req_waiting")
    kv = f("kv_cache_pct")
    gpu = f("gpu_util_pct")
    ph = [r["prefix_hits"] for r in rows if r.get("prefix_hits")]
    pq = [r["prefix_queries"] for r in rows if r.get("prefix_queries")]
    def pct(xs, p):
        if not xs:
            return None
        xs = sorted(xs)
        i = min(len(xs) - 1, int(p * len(xs)))
        return round(xs[i], 3)
    return {
        "date": date_str,
        "n_samples": len(rows),
        "running_p50": pct(running, 0.5), "running_max": max(running) if running else 0,
        "waiting_max": max(waiting) if waiting else 0,
        "kv_p50": pct(kv, 0.5), "kv_max": pct(kv, 1.0),
        "gpu_util_p50": pct(gpu, 0.5), "gpu_util_max": pct(gpu, 1.0),
        "prefix_hit_rate": round(sum(map(float, ph)) / sum(map(float, pq)), 4) if ph and pq else None,
    }
