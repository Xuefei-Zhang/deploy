"""L2b segments — 请求级断点分段测量（server 计数器差分 + 客户端墙钟）.

把请求按 vLLM 自己的账切成 queue → prefill → decode 三段，每段给出：
  绝对秒数 | 占 e2e 比例 | 该段速度(tok/s) | 对 roofline 理论的效率% + 判读

两套时间源互补（不可互替）：
  * server 计数器差分：/metrics 的 *_seconds_sum/_count 在请求前后取差。
    这是 vLLM 引擎内部记的真值，不受客户端网络/解析影响。
  * 客户端墙钟：从建连到 [DONE] 的全链路时间（含 LiteLLM proxy 转发）。
    与 server 差 = proxy + 网络 + SSE 客户端开销。

分段定义（vLLM 0.21 指标，均已在生产 /metrics 验证存在）：
  queue     vllm:request_queue_time_seconds_*      排队等调度的墙钟
  prefill   vllm:request_prefill_time_seconds_*    前缀计算（冷=全算/热=只算 suffix）
  decode    vllm:request_decode_time_seconds_*     逐 token 生成循环
  TTFT      vllm:time_to_first_token_seconds_*     ≈ queue + prefill
  TPOT      vllm:time_per_output_token_seconds_*   decode 单步均值

两类分段探针（互不可替，各自规避对方的污染）：
  probe_prefill  随机 token id 列表做 prompt（天然冷前缀，长度精确到 token）
                 —— 但随机 id 是无意义文本，模型很快 EOS，只能测 prefill 段。
  probe_decode   种子化唯一英文文本 prompt（长、自然、每 run 不同 → 冷前缀）
                 —— 模型正常持续生成，用来测 decode 段 + ITL 分位数。

多标签计数器注意：request_success_total 等带 finished_reason 标签，
差分必须**按标签系列求和**，只取最后一个系列会把 length/stop 混丢
（曾导致 requests_counted=0 的 bug，见 _fetch 的聚合处理）。

防污染协议（只读安全的延伸）：
  * 每条测量前轮询 num_requests_running/waiting，等空窗（--idle-wait）；
    等不到就记录 busy=True，该样本可信度降级（不丢弃，标注）。
  * Δrequest_success_total 与预期请求数比对，多出来的就是邻居混入
    （contamination），据此打折解读。
  * 只发小请求/读计数器，不碰进程生命周期（AGENTS.md 只读边界）。

用法：
    python3 -m perfcheck segments                    # prefill+decode 两段全景
    python3 -m perfcheck segments --via-proxy        # 追加直连 vs 过 proxy 对比
    python3 -m perfcheck segments --sweep 1,2,4,8    # 并发扫描（段随负载移动）
    python3 -m perfcheck segments --csv 2026-10-12   # 历史 CSV 分段构成
"""

from __future__ import annotations

import json
import os
import random
import re
import statistics
import time
import urllib.request

PORT = 9070
PROXY_PORT = 15721
BASE = f"http://127.0.0.1:{PORT}"
PROXY_BASE = f"http://127.0.0.1:{PROXY_PORT}"
DIRECT_KEY = "sk-vllm-local"
PROXY_KEY = "sk-litellm-proxy"

# —— /metrics 计数器名（vLLM 0.21 实测存在；缺失的键按 0 处理） ——
SUM_COUNTERS = {
    "queue": "vllm:request_queue_time_seconds_sum",
    "prefill": "vllm:request_prefill_time_seconds_sum",
    "decode": "vllm:request_decode_time_seconds_sum",
    "ttft": "vllm:time_to_first_token_seconds_sum",
    "tpot": "vllm:inter_token_latency_seconds_sum",
    "e2e": "vllm:e2e_request_latency_seconds_sum",
    "inference": "vllm:request_inference_time_seconds_sum",
}
CNT_COUNTERS = {
    "queue": "vllm:request_queue_time_seconds_count",
    "prefill": "vllm:request_prefill_time_seconds_count",
    "decode": "vllm:request_decode_time_seconds_count",
    "ttft": "vllm:time_to_first_token_seconds_count",
    "tpot": "vllm:inter_token_latency_seconds_count",
    "e2e": "vllm:e2e_request_latency_seconds_count",
}
TOTAL_COUNTERS = [
    "vllm:request_success_total",          # 带 finished_reason 标签 → 按系列求和
    "vllm:prompt_tokens_total",
    "vllm:generation_tokens_total",
    "vllm:spec_decode_num_draft_tokens_total",
    "vllm:spec_decode_num_accepted_tokens_total",
    "vllm:prefix_cache_hits_total",
    "vllm:prefix_cache_queries_total",
]
GAUGES = [
    "vllm:num_requests_running",
    "vllm:num_requests_waiting",
    "vllm:kv_cache_usage_perc",
]
ALL_KEYS = list(SUM_COUNTERS.values()) + list(CNT_COUNTERS.values()) \
    + TOTAL_COUNTERS + GAUGES


# ────────────────────────── 底层：metrics 差分 ──────────────────────────

def _parse_metrics_text(text: str) -> dict[str, float]:
    """Prometheus 文本 → {指标名: 值}（纯函数，单测直接喂文本）.

    两个坑都在这里处理：
      1. 值可能是科学计数法（2.177269e+06）——字符类必须含正负号和 e/E；
      2. 同名多标签指标（request_success_total{finished_reason=stop/length/...}）
         按系列求和，只留最后一个系列会把一部分请求混丢。
    """
    out: dict[str, float] = {}
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        m = re.match(r'^(\S+?)(?:\{[^}]*\})?\s+([-+eE\d.]+)$', line)
        if m and m.group(1) in ALL_KEYS:
            try:
                out[m.group(1)] = out.get(m.group(1), 0.0) + float(m.group(2))
            except ValueError:
                pass
    return out


def fetch_metrics() -> dict[str, float]:
    return _parse_metrics_text(
        urllib.request.urlopen(f"{BASE}/metrics", timeout=15).read().decode()
        if _reachable() else "")


def _reachable() -> bool:
    try:
        urllib.request.urlopen(f"{BASE}/metrics", timeout=5).read(1)
        return True
    except Exception:
        return False


def snapshot() -> dict:
    """取一组分段计数器快照（sum 与 count 分开，差分时才知道均值）."""
    snap = fetch_metrics()
    snap["ts"] = time.time()
    return snap


def _diff(a: dict, b: dict, key: str) -> float:
    return max(0.0, b.get(key, 0.0) - a.get(key, 0.0))


def _diff_sum_count(a: dict, b: dict, seg: str) -> tuple[float, int]:
    return _diff(a, b, SUM_COUNTERS[seg]), int(_diff(a, b, CNT_COUNTERS[seg]))


def wait_idle(timeout_s: float = 60.0, poll_s: float = 1.0) -> tuple[bool, float]:
    """等 running+waiting 归零。返回 (是否等到, 已等待秒数).

    等不到不丢样本：调用方把 idle_window=False 写进结果，读者据此打折。
    """
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        m = fetch_metrics()
        if m.get("vllm:num_requests_running", 0.0) <= 0 \
                and m.get("vllm:num_requests_waiting", 0.0) <= 0:
            return True, time.time() - t0
        time.sleep(poll_s)
    return False, time.time() - t0


# ────────────────────────── 底层：请求收发 ──────────────────────────

def _stream_request(base: str, key: str, body: dict, timeout: int = 600) -> dict:
    """通用流式请求；返回客户端时间轴 + usage（server 记的 token 数）."""
    req = urllib.request.Request(
        f"{base}{body.pop('_endpoint', '/v1/completions')}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    t0 = time.time()
    stamps: list[float] = []       # 每个含内容 delta 的到达时刻
    usage: dict = {}
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            d = line[5:].strip()
            if d == "[DONE]":
                break
            try:
                o = json.loads(d)
            except Exception:
                continue
            if o.get("usage"):
                usage = o["usage"]
                continue
            choices = o.get("choices") or []
            if not choices:
                continue
            ch = choices[0]
            # chat 的 delta 在 .delta，completion 的在 .text；
            # reasoning 字段直连 vLLM 叫 reasoning、过 LiteLLM 叫 reasoning_content
            delta = ch.get("delta") or {}
            has_content = bool(delta.get("content") or delta.get("reasoning")
                               or delta.get("reasoning_content")
                               or ch.get("text"))
            if has_content:
                stamps.append(time.time())
    e2e = time.time() - t0
    itl = [b - a for a, b in zip(stamps, stamps[1:])]
    return {
        "client_ttft_s": round(stamps[0] - t0, 4) if stamps else None,
        "client_e2e_s": round(e2e, 4),
        "itl_s": itl,
        "n_delta_chunks": len(stamps),
        "usage": usage,
    }


def _completions_stream(base: str, key: str, model: str, prompt,
                        max_tokens: int, timeout: int = 600) -> dict:
    body = {
        "_endpoint": "/v1/completions",
        "model": model,
        "prompt": prompt,
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    return _stream_request(base, key, body, timeout)


def _chat_stream(base: str, key: str, model: str, text: str,
                 max_tokens: int, timeout: int = 600) -> dict:
    body = {
        "_endpoint": "/v1/chat/completions",
        "model": model,
        "messages": [{"role": "user", "content": text}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    return _stream_request(base, key, body, timeout)


# 唯一文本词表（种子化洗牌 → 每次不同的冷前缀，但仍是自然英文 → 模型持续生成）
_WORDS = ("alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu "
          "nu xi omicron pi rho sigma tau upsilon phi chi psi omega river mountain "
          "harbor lantern compass meadow cedar falcon orbit ember quartz willow").split()


def unique_text_prompt(n_words: int, seed: int) -> str:
    """种子化唯一英文 prompt（每 seed 不同 → 前缀必冷；自然文本 → 正常生成）."""
    rng = random.Random(seed)
    return " ".join(rng.choice(_WORDS) for _ in range(n_words)) + \
        "\nWrite a short paragraph about the words above."


def random_prompt_ids(n_tokens: int, seed: int, vocab_lo: int = 1000,
                      vocab_hi: int = 150000) -> list[int]:
    """种子化随机 token id —— 保证冷前缀（prefix cache 不可能命中）.

    Qwen vocab ≈ 151936；[1000, 150000) 避开特殊 token 区。
    注意：随机 id 是无意义文本，模型很快 EOS → 只用于 prefill 段测量。
    """
    rng = random.Random(seed)
    return [rng.randint(vocab_lo, vocab_hi) for _ in range(n_tokens)]


# ────────────────────────── 统计小工具 ──────────────────────────

def percentiles(xs: list[float], ps=(0.5, 0.95, 0.99)) -> dict:
    """分位数（输入秒，输出 ms）."""
    if not xs:
        return {}
    s = sorted(xs)
    return {f"p{int(p * 100)}": round(s[min(len(s) - 1, int(round(p * (len(s) - 1))))] * 1000, 1)
            for p in ps}


def _verdict(eff: float | None, kind: str) -> str | None:
    """效率判读（与 verdict.efficiency_report 同阈值，按段类型分）."""
    if eff is None:
        return None
    if kind == "prefill":          # 算力 roofline：>100% = 锚偏保守
        return ("REVIEW-THEORY(锚偏保守)" if eff > 100 else
                "OK" if eff >= 40 else "BROKEN")
    return ("REVIEW-THEORY" if eff > 90 else      # 带宽 roofline
            "OK" if eff >= 60 else
            "CONFIG-ISSUE" if eff >= 40 else "BROKEN")


def _segment_row(name: str, seconds: float, e2e_s: float,
                 speed: float | None = None, efficiency: float | None = None,
                 kind: str = "decode", source: str = "server-counter") -> dict:
    return {
        "segment": name,
        "seconds": round(seconds, 4),
        "share_pct": round(seconds / e2e_s * 100, 1) if e2e_s else None,
        "speed_tok_s": round(speed, 1) if speed else None,
        "efficiency_pct": round(efficiency, 1) if efficiency else None,
        "verdict": _verdict(efficiency, kind),
        "source": source,
    }


def _finalize(before: dict, after: dict, cli: dict, *,
              cold: bool, via_proxy: bool, waited: float, idle_ok: bool,
              expected_reqs: int, label: str,
              roofline: dict | None) -> dict:
    """计数器差分 → 分段行 + 客户端对照（所有探针共用）."""
    q_s, q_n = _diff_sum_count(before, after, "queue")
    p_s, p_n = _diff_sum_count(before, after, "prefill")
    d_s, d_n = _diff_sum_count(before, after, "decode")
    ttft_s, _ = _diff_sum_count(before, after, "ttft")
    tpot_sum, tpot_n = _diff_sum_count(before, after, "tpot")
    e2e_s, _ = _diff_sum_count(before, after, "e2e")
    n_req = int(_diff(before, after, "vllm:request_success_total"))
    d_prompt = _diff(before, after, "vllm:prompt_tokens_total")
    d_gen = _diff(before, after, "vllm:generation_tokens_total")
    ph = _diff(before, after, "vllm:prefix_cache_hits_total")
    pq = _diff(before, after, "vllm:prefix_cache_queries_total")
    sp_draft = _diff(before, after, "vllm:spec_decode_num_draft_tokens_total")
    sp_acc = _diff(before, after, "vllm:spec_decode_num_accepted_tokens_total")

    usage = cli.get("usage") or {}
    prompt_tok = int(usage.get("prompt_tokens") or d_prompt or 0)
    gen_tok = int(usage.get("completion_tokens") or d_gen or 0)

    prefill_tps = (prompt_tok / p_s) if p_s > 0 and prompt_tok else None
    decode_tps = ((gen_tok - 1) / d_s) if d_s > 0 and gen_tok > 1 else None
    prefill_eff = (prefill_tps / roofline["prefill_tok_s"] * 100
                   if prefill_tps and roofline and roofline.get("prefill_tok_s") else None)
    decode_eff = (decode_tps / roofline["decode_solo_tok_s"] * 100
                  if decode_tps and roofline and roofline.get("decode_solo_tok_s") else None)
    itl_ms = [d * 1000 for d in cli["itl_s"]]
    tpot_ms = (tpot_sum / tpot_n * 1000) if tpot_n else (
        (d_s / max(gen_tok - 1, 1) * 1000) if d_s else None)

    cli_e2e = cli["client_e2e_s"]
    overhead_s = round(cli_e2e - e2e_s, 4) if cli_e2e and e2e_s else None
    return {
        "mode": label,
        "via_proxy": via_proxy,
        "cold": cold,
        "idle_window": idle_ok,
        "idle_waited_s": round(waited, 1),
        "prompt_tokens": prompt_tok,
        "gen_tokens": gen_tok,
        "requests_counted": n_req,
        "contamination": max(0, n_req - expected_reqs),   # >0 = 邻居流量混入
        "segments": [
            _segment_row("queue", q_s, e2e_s),
            _segment_row("prefill", p_s, e2e_s, prefill_tps, prefill_eff, kind="prefill"),
            _segment_row("decode", d_s, e2e_s, decode_tps, decode_eff),
        ],
        "summary": [
            _segment_row("TTFT(queue+prefill)", ttft_s, e2e_s),
            _segment_row("e2e", e2e_s, e2e_s),
        ],
        "tpot_ms_server": round(tpot_ms, 2) if tpot_ms else None,
        "client": {
            "ttft_s": cli["client_ttft_s"],
            "e2e_s": cli_e2e,
            "itl_ms": percentiles(cli["itl_s"]),
            "itl_mean_ms": round(statistics.mean(itl_ms), 2) if itl_ms else None,
            "n_delta_chunks": cli["n_delta_chunks"],
            "overhead_vs_server_s": overhead_s,
            "overhead_share_pct": round(overhead_s / cli_e2e * 100, 1)
                if overhead_s is not None and cli_e2e else None,
        },
        "prefix_cache": {
            "hits": ph, "queries": pq,
            "hit_rate": round(ph / pq, 4) if pq else None,
        },
        "spec": {"draft_tokens": sp_draft, "accepted_tokens": sp_acc},
    }


# ────────────────────────── 探针 1：prefill 段 ──────────────────────────

def probe_prefill(model: str, prompt_tokens: int = 1024, seed: int = 20261013,
                  idle_wait: bool = True, idle_timeout: float = 60.0,
                  roofline: dict | None = None) -> dict:
    """冷 prefill 段：随机 token id prompt（精确长度 + 必冷前缀）.

    随机 id 是无意义文本 → 模型很快 EOS → 只能信 prefill/queue 段；
    decode 段要用 probe_decode（自然文本）才准。
    """
    ok, waited = wait_idle(idle_timeout) if idle_wait else (True, 0.0)
    prompt_ids = random_prompt_ids(prompt_tokens, seed)
    before = snapshot()
    cli = _completions_stream(BASE, DIRECT_KEY, model, prompt_ids, 2)
    after = snapshot()
    row = _finalize(before, after, cli, cold=True, via_proxy=False,
                    waited=waited, idle_ok=ok, expected_reqs=1,
                    label="segmented_prefill", roofline=roofline)
    row["approx_prompt_tokens"] = prompt_tokens     # usage.prompt_tokens 是精确值
    row["prefix_miss_confirmed"] = row["prefix_cache"]["queries"] > 0 \
        and row["prefix_cache"]["hits"] == 0
    return row


# ────────────────────────── 探针 2：decode 段 ──────────────────────────

def probe_decode(model: str, gen_tokens: int = 120, ctx_words: int = 200,
                 seed: int = 20261013, idle_wait: bool = True,
                 idle_timeout: float = 60.0, roofline: dict | None = None) -> dict:
    """decode 段：唯一自然文本 prompt（冷前缀）+ 正常生成.

    ctx_words 控制 prompt 词数（≈词数×1.3 token）；gen_tokens 生成长度。
    ITL 分位数（p50/p95/p99）在这里出——均值会被首个 delta 污染。
    """
    ok, waited = wait_idle(idle_timeout) if idle_wait else (True, 0.0)
    prompt = unique_text_prompt(ctx_words, seed)
    before = snapshot()
    cli = _chat_stream(BASE, DIRECT_KEY, model, prompt, gen_tokens)
    after = snapshot()
    row = _finalize(before, after, cli, cold=True, via_proxy=False,
                    waited=waited, idle_ok=ok, expected_reqs=1,
                    label="segmented_decode", roofline=roofline)
    row["warm_tok_s"] = _warm_tps(cli["itl_s"], cli.get("usage"))
    return row


def _warm_tps(itl: list[float], usage: dict | None = None) -> float | None:
    """warm decode tok/s：丢第一个 delta（混了调度/首 kernel 抖动）.

    有 usage 时按每 chunk 平均 token 数校正——投机解码下每 SSE chunk 可含
    多个 token（实测 MTP ≈2/chunk），纯 delta 间隔会低报 ~2×。
    """
    if not itl:
        return None
    warm = itl[1:] if len(itl) > 1 else itl
    avg = sum(warm) / len(warm)
    if not avg:
        return None
    tok_per_chunk = 1.0
    if usage:
        total = usage.get("completion_tokens")
        if total:
            tok_per_chunk = total / (len(itl) + 1)
    return round(tok_per_chunk / avg, 1)


# ────────────────────────── 探针 3：并发扫描 ──────────────────────────

def concurrent_segmented(model: str, batch: int, ctx_words: int = 200,
                         gen_tokens: int = 120, seed: int = 20261013,
                         roofline: dict | None = None) -> dict:
    """batch 并发分段（aggregate：计数器差分跨 batch 个请求叠加，段值取平均）.

    用唯一自然文本 prompt（冷前缀 + 正常持续生成）；
    随机 token id 会早 EOS，只适合 prefill 探针、不能用在这里。
    """
    from concurrent.futures import ThreadPoolExecutor

    def one(i):
        prompt = unique_text_prompt(ctx_words, seed + i)
        return _completions_stream(BASE, DIRECT_KEY, model, prompt, gen_tokens)

    before = snapshot()
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=batch) as ex:
        results = list(ex.map(one, range(batch)))
    wall = time.time() - t0
    after = snapshot()

    q_s, _ = _diff_sum_count(before, after, "queue")
    p_s, _ = _diff_sum_count(before, after, "prefill")
    d_s, _ = _diff_sum_count(before, after, "decode")
    e2e_s, _ = _diff_sum_count(before, after, "e2e")
    d_prompt = _diff(before, after, "vllm:prompt_tokens_total")
    d_gen = _diff(before, after, "vllm:generation_tokens_total")
    n_req = int(_diff(before, after, "vllm:request_success_total"))
    n = max(n_req, 1)

    itls = [d for r in results for d in r["itl_s"]]
    agg_tps = (d_gen / wall) if wall else None
    eff = None
    if agg_tps and roofline:
        bkey = f"decode_batch{min(batch, 8)}_agg_tok_s"
        btheory = roofline.get(bkey)
        if btheory:
            eff = round(agg_tps / btheory * 100, 1)
    # 每请求 tok/s：warm（丢首 delta）
    per_req = [r for r in (_warm_tps(x["itl_s"], x.get("usage")) for x in results) if r]
    return {
        "mode": "concurrent_segmented",
        "batch": batch,
        "wall_s": round(wall, 2),
        "requests_counted": n_req,
        "contamination": max(0, n_req - batch),
        "segments": [
            _segment_row("queue", q_s / n, e2e_s / n),
            _segment_row("prefill", p_s / n, e2e_s / n,
                         d_prompt / p_s if p_s else None, kind="prefill"),
            _segment_row("decode", d_s / n, e2e_s / n,
                         (d_gen - n) / d_s if d_s else None),
        ],
        "aggregate_tok_s": round(agg_tps, 1) if agg_tps else None,
        "aggregate_efficiency_pct": eff,
        "per_req_tok_s": per_req,
        "per_req_tok_s_avg": round(statistics.mean(per_req), 1) if per_req else None,
        "itl_ms": percentiles(itls),
        "total_gen_tokens": int(d_gen),
        "note": "并发段值为 batch 内平均（sum/batch）；聚合 tok/s 按 wall clock；"
                "唯一文本 prompt（冷前缀+正常生成），非随机 token id",
    }


# ────────────────────────── proxy 开销分解 ──────────────────────────

def _get_path(d, path: str):
    cur = d
    for p in path.split("."):
        cur = cur[p] if not p.isdigit() else cur[int(p)]
    return cur


def proxy_overhead(model: str, gen_tokens: int = 120, repeat: int = 3,
                   roofline: dict | None = None) -> dict:
    """同一请求直连 9070 vs 过 LiteLLM 15721 → proxy 侧的每段增量.

    各 repeat≥3 次取中位数。e2e 差 = proxy 转发 + 协议转换 + 二次网络跳；
    TTFT 差 ≈ proxy 首包处理增量；server decode 段一致 = backend 未被 proxy 改变。
    """
    rows = {"direct": [], "via_proxy": []}
    for i in range(repeat):
        for name, (base, key, via) in {
            "direct": (BASE, DIRECT_KEY, False),
            "via_proxy": (PROXY_BASE, PROXY_KEY, True),
        }.items():
            prompt = unique_text_prompt(200, 20261013 + i)
            before = snapshot()
            cli = _chat_stream(base, key, model, prompt, gen_tokens)
            after = snapshot()
            rows[name].append(_finalize(
                before, after, cli, cold=True, via_proxy=via, waited=0.0,
                idle_ok=True, expected_reqs=1, label=f"proxy_{name}",
                roofline=roofline))

    med = lambda rs, path: round(statistics.median(
        [_get_path(r, path) for r in rs]), 4)
    return {
        "mode": "proxy_overhead",
        "repeat": repeat,
        "direct_e2e_s": med(rows["direct"], "client.e2e_s"),
        "proxy_e2e_s": med(rows["via_proxy"], "client.e2e_s"),
        "proxy_overhead_s": round(med(rows["via_proxy"], "client.e2e_s")
                                  - med(rows["direct"], "client.e2e_s"), 4),
        "direct_ttft_s": med(rows["direct"], "client.ttft_s"),
        "proxy_ttft_s": med(rows["via_proxy"], "client.ttft_s"),
        "ttft_overhead_s": round(med(rows["via_proxy"], "client.ttft_s")
                                 - med(rows["direct"], "client.ttft_s"), 4),
        "server_decode_s": {
            "direct": med(rows["direct"], "segments.2.seconds"),
            "via_proxy": med(rows["via_proxy"], "segments.2.seconds"),
        },
        "interpretation": "e2e/ttft overhead ≈ proxy 转换+转发成本；"
                          "server 段一致说明 backend 未被 proxy 改变",
    }


# ────────────────────────── 历史 CSV 分段 ──────────────────────────

def csv_history(date_str: str, logs_dir: str | None = None) -> dict:
    """从 ~/vllm-logs/metrics-<date>.log 算当日分段构成（累计差 → 段均值）.

    CSV 列（scraper 写的是进程累计值）：取末行−首行得当日增量，
    再除以请求数得到"平均一个请求的各段耗时与占比"。
    """
    logs_dir = logs_dir or os.path.expanduser("~/vllm-logs")
    path = os.path.join(logs_dir, f"metrics-{date_str}.log")
    if not os.path.exists(path):
        return {"date": date_str, "n_samples": 0}
    lines = [l for l in open(path).read().splitlines() if l and not l.startswith("#")]
    if len(lines) < 2:
        return {"date": date_str, "n_samples": len(lines)}
    header = [c.strip() for c in lines[0].split(",")]
    first = dict(zip(header, lines[1].split(",")))
    last = dict(zip(header, lines[-1].split(",")))
    f = lambda r, k: float(r.get(k, 0) or 0)
    d = lambda k: max(0.0, f(last, k) - f(first, k))

    n_req = d("e2e_cnt")
    if not n_req:
        return {"date": date_str, "n_samples": len(lines), "requests": 0}
    ttft_s = d("ttft_sum") / n_req
    queue_s = d("queue_sum") / n_req
    prefill_s = d("prefill_t_sum") / n_req
    decode_s = d("decode_t_sum") / n_req
    e2e_s = d("e2e_sum") / n_req
    itl_cnt = d("itl_cnt") or 1
    return {
        "date": date_str,
        "n_samples": len(lines),
        "requests": int(n_req),
        "avg_e2e_s": round(e2e_s, 2),
        "segments_avg_s": {
            "queue": round(queue_s, 3), "prefill": round(prefill_s, 3),
            "decode": round(decode_s, 3),
        },
        "segments_share_pct": {
            "queue": round(queue_s / e2e_s * 100, 1) if e2e_s else None,
            "prefill": round(prefill_s / e2e_s * 100, 1) if e2e_s else None,
            "decode": round(decode_s / e2e_s * 100, 1) if e2e_s else None,
        },
        "avg_ttft_s": round(ttft_s, 3),
        "avg_tpot_ms": round(d("itl_sum") / itl_cnt * 1000, 2),
        "avg_prefill_tok_s": round(d("prompt_tokens") / prefill_s, 0) if prefill_s else None,
        "avg_decode_tok_s": round(d("gen_tokens") / decode_s, 1) if decode_s else None,
        "prompt_tokens_total": int(d("prompt_tokens")),
        "gen_tokens_total": int(d("gen_tokens")),
        "prefix_hit_rate": round(d("prefix_hits") / d("prefix_queries"), 4)
            if d("prefix_queries") else None,
    }
