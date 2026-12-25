"""L2 probe — 受控微基准层（只读安全：只发小请求，不碰进程生命周期）.

对运行中的 vLLM (127.0.0.1:9070) 发最小可控请求，测：
  solo decode      单流 warm TPOT → tok/s（最干净的 decode 信号）
  cold prefill     全新前缀的 TTFT → prefill tok/s（算力信号）
  concurrent decode N 并发每请求 tok/s + 聚合 tok/s（批处理摊薄信号）

设计原则：
  * 计数 delta 用 content+reasoning（Qwen3.8 的 reasoning-parser 会把
    token 放进 reasoning 字段，只看 content 会漏）。
  * warm = 丢弃首个 delta（首个 delta 混了调度/首 kernel）。
  * temperature=0 保证确定性；max_tokens 设小以省时。
  * 这些只发小请求，属于 AGENTS.md "纯读 metrics/发小请求的测量"，
    不需要 Phase1 停模型 / Phase3 恢复。真正的 A/B（换 flag/换引擎）
    不在这层，在 verdict.ab 里走三阶段生命周期。
"""

from __future__ import annotations

import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

PORT = 9070
BASE = f"http://127.0.0.1:{PORT}"
KEY = "sk-vllm-local"


def _chat_stream(model: str, prompt: str, max_tokens: int, extra: dict | None = None,
                 timeout: float = 600.0):
    """流式 chat，返回 (ttft, [每 delta 间隔 s], e2e, n_delta, usage).

    计数 content+reasoning+reasoning_content（proxy 走 LiteLLM 时叫
    reasoning_content）。**tok/s 不要用 delta 数除**：投机解码开启后
    vLLM 会把多个 token 合并进一个 SSE chunk（实测 MTP 下 ~2 token/chunk），
    delta 计数会低报 ~2×；真值用 usage.completion_tokens（见 _warm_tps）。

    timeout: 单请求硬超时（socket 级）。"挂起不吐数据"就是靠它变成一次
    可判定的失败，而不是让测试挂到天荒地老（2026-10-13 的现场）。
    usage 里额外塞 `_text`（content+reasoning 全文），供正确性判据使用。
    """
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
        **(extra or {}),
    }).encode()
    req = urllib.request.Request(
        f"{BASE}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {KEY}"},
    )
    t0 = time.time()
    first = None
    prev = None
    deltas = []
    n_tok = 0
    text_parts: list[str] = []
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
            ch = choices[0].get("delta", {})
            if ch.get("content") or ch.get("reasoning") or ch.get("reasoning_content"):
                n_tok += 1
                text_parts.append("".join(str(ch.get(k) or "")
                                          for k in ("content", "reasoning", "reasoning_content")))
                now = time.time()
                if first is None:
                    first = now
                elif prev is not None:
                    deltas.append(now - prev)
                prev = now
    ttft = (first - t0) if first else 0.0
    usage = dict(usage)
    usage["_text"] = "".join(text_parts)
    return ttft, deltas, time.time() - t0, n_tok, usage


def _warm_tps(deltas, usage: dict | None = None):
    """warm decode tok/s（丢首个 delta，它混了调度/首 kernel）.

    有 usage 时按"每 chunk 平均 token 数"校正——投机解码（MTP/ngram）下
    vLLM 每 SSE chunk 可含多个 token，纯 delta 间隔会低报真实吞吐。
    """
    if not deltas:
        return 0.0
    warm = deltas[1:] if len(deltas) > 1 else deltas
    if not warm:
        return 0.0
    avg = sum(warm) / len(warm)
    if not avg:
        return 0.0
    tok_per_chunk = 1.0
    if usage:
        total = usage.get("completion_tokens")
        if total:
            # (delta 数 + 首 chunk) ≈ chunk 总数
            tok_per_chunk = total / (len(deltas) + 1)
    return tok_per_chunk / avg


def probe_solo(model: str = "Qwen3.6-27B-FP8", n: int = 220) -> dict:
    ttft, deltas, e2e, cnt, usage = _chat_stream(
        model,
        "Write a Python function that returns the nth Fibonacci number "
        "iteratively, with a docstring. No explanation.",
        n,
    )
    return {"mode": "solo_decode", "n": cnt, "ttft_s": round(ttft, 3),
            "warm_tok_s": round(_warm_tps(deltas, usage), 1), "e2e_s": round(e2e, 2),
            "completion_tokens": usage.get("completion_tokens"),
            "true_tok_s": round(usage.get("completion_tokens", 0) / e2e, 1) if e2e else None}


def probe_solo_long_ctx(model: str = "Qwen3.6-27B-FP8", n: int = 150, approx_ctx: int = 2500) -> dict:
    """长上下文 solo decode：验证 KV 读取成本是否随 ctx 增长（混合注意力下应几乎不涨）."""
    big = "The mitochondria is the powerhouse of the cell because it produces " \
          "ATP through oxidative phosphorylation. " * (approx_ctx // 4)
    ttft, deltas, e2e, cnt, usage = _chat_stream(
        model, big + "\nNow write 120 words about why repetition aids memorization.", n)
    return {"mode": "solo_decode_long_ctx", "approx_ctx": len(big) // 4,
            "n": cnt, "ttft_s": round(ttft, 3),
            "warm_tok_s": round(_warm_tps(deltas, usage), 1), "e2e_s": round(e2e, 2),
            "completion_tokens": usage.get("completion_tokens"),
            "true_tok_s": round(usage.get("completion_tokens", 0) / e2e, 1) if e2e else None}


def probe_cold_prefill(model: str = "Qwen3.6-27B-FP8", approx_tok: int = 8000) -> dict:
    unit = "The mitochondria is the powerhouse of the cell because it " \
           "produces ATP through oxidative phosphorylation. "
    # ~8000 tok ≈ 8000*4 = 32K chars
    big = unit * (approx_tok // 4)
    ttft, deltas, e2e, cnt, usage = _chat_stream(
        model, big + "\nAnswer with the single digit 7.", 5)
    return {"mode": "cold_prefill", "approx_prompt_tok": len(big) // 4,
            "ttft_s": round(ttft, 3),
            "prefill_tok_s": round((len(big) // 4) / ttft, 0) if ttft else 0.0,
            "e2e_s": round(e2e, 2)}


def probe_concurrent(model: str = "Qwen3.6-27B-FP8", batch: int = 4, n: int = 120) -> dict:
    def one(i):
        return _chat_stream(model, f"Worker {i}: write exactly 100 short words "
                                   f"about ocean life. No explanation.", n)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=batch) as ex:
        results = list(ex.map(lambda i: one(i), range(batch)))
    wall = time.time() - t0
    per = []
    total = 0
    for ttft, deltas, e2e, cnt, usage in results:
        tps = _warm_tps(deltas, usage)
        total += usage.get("completion_tokens") or cnt
        per.append(round(tps, 1))
    return {"mode": "concurrent_decode", "batch": batch,
            "wall_s": round(wall, 2),
            "per_req_tok_s": per,
            "per_req_tok_s_avg": round(sum(per) / len(per), 1) if per else 0.0,
            "aggregate_tok_s": round(total / wall, 1) if wall else 0.0,
            "total_tok": total}


def run_all(model: str = "Qwen3.6-27B-FP8", do_concurrent: bool = True) -> list:
    out = []
    out.append(probe_solo(model))
    out.append(probe_solo_long_ctx(model))
    out.append(probe_cold_prefill(model))
    if do_concurrent:
        out.append(probe_concurrent(model, 4))
    return out
