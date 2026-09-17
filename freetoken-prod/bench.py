#!/usr/bin/env python3
"""A/B benchmark: TTFT + throughput against an OpenAI-compatible endpoint.

Usage:
    python3 bench.py --base-url http://localhost:9070/v1 --model Qwen3.6-27B-FP8 --concurrency 1

Sends `concurrency` identical chat requests (streaming), reports per-request
TTFT / total / tokens, and an aggregate. Stdlib only.
"""
import argparse
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# Short prompt: lets the reasoning model finish thinking AND emit answer body
# within max_tokens, so both reasoning and content chunks are exercised.
PROMPT = "用两三句话解释什么是 radix tree, 给一个插入 'cat','car' 的小例子。"


def one_request(base_url: str, model: str, max_tokens: int) -> dict:
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": max_tokens,
        "stream": True,
        "temperature": 0,
    }).encode()
    req = urllib.request.Request(
        base_url + "/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    ttft = None
    n_content = 0
    n_reasoning = 0
    with urllib.request.urlopen(req, timeout=300) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                continue
            choices = obj.get("choices") or []
            if choices:
                delta = choices[0].get("delta") or {}
                # Qwen3.x reasoning models stream thinking text outside
                # delta.content — vLLM uses delta.reasoning, FreeToken uses
                # delta.reasoning_content. Accept both so TTFT/chunks are
                # comparable across engines.
                reasoning = delta.get("reasoning") or delta.get("reasoning_content")
                if delta.get("content"):
                    if ttft is None:
                        ttft = time.time() - t0
                    n_content += 1
                elif reasoning:
                    if ttft is None:
                        ttft = time.time() - t0
                    n_reasoning += 1
    total = time.time() - t0
    return {
        "ttft": ttft,
        "total": total,
        "chunks": n_content + n_reasoning,
        "content_chunks": n_content,
        "reasoning_chunks": n_reasoning,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://localhost:9070/v1")
    ap.add_argument("--model", default="Qwen3.6-27B-FP8")
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--max-tokens", type=int, default=256)
    args = ap.parse_args()

    results = []
    with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        results = list(ex.map(
            lambda _: one_request(args.base_url, args.model, args.max_tokens),
            range(args.concurrency),
        ))

    ttfts = [r["ttft"] for r in results if r["ttft"] is not None]
    totals = [r["total"] for r in results]
    chunks = sum(r["chunks"] for r in results)
    content_chunks = sum(r["content_chunks"] for r in results)
    reasoning_chunks = sum(r["reasoning_chunks"] for r in results)
    wall = max(totals) if totals else 0.0
    print(json.dumps({
        "base_url": args.base_url,
        "model": args.model,
        "concurrency": args.concurrency,
        "max_tokens_per_req": args.max_tokens,
        "per_request": [
            {
                "ttft_s": round(r["ttft"], 3) if r["ttft"] else None,
                "total_s": round(r["total"], 3),
                "content_chunks": r["content_chunks"],
                "reasoning_chunks": r["reasoning_chunks"],
            }
            for r in results
        ],
        "agg": {
            "ttft_p50_s": round(sorted(ttfts)[len(ttfts) // 2], 3) if ttfts else None,
            "wall_s": round(wall, 3),
            "total_content_chunks": content_chunks,
            "total_reasoning_chunks": reasoning_chunks,
            "total_chunks": chunks,
            "throughput_chunks_per_s": round(chunks / wall, 2) if wall else None,
        },
    }, indent=2))


if __name__ == "__main__":
    main()
