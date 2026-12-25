#!/usr/bin/env python3
"""Fault-localization ruler: does decode step time degrade with context length?

Purpose (2026-10-13 investigation): production 9070 serves ~15 tok/s while an
opencode session holds a ~150K-token context, but the same process serves
73-78 tok/s on short contexts. perfcheck's roofline says ctx131K should still
be ~53 tok/s raw (~92 with MTP), so the gap is unexplained and needs a ruler
that can be re-run identically before/after a config A/B.

What it measures per run (all read-only; one small request, no restart):
  * prompt_tokens actually sent (usage) — exact context length
  * TTFT (prefill segment)
  * ITL p50 (ms per SSE chunk) and true ms/step from server counters
  * engine-core CPU% sampled while generating (CPU-bound vs GPU-bound split)
  * KV cache usage before/after

Usage:
    python3 .scratch/longctx-probe.py --tokens 2000
    python3 .scratch/longctx-probe.py --tokens 150000
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import statistics
import sys
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from perfcheck import segments as SG  # noqa: E402

MODEL = "Qwen3.6-27B-FP8"
ENGINE_PID_FILE = "/tmp/deploy-engine-pid"
OUT = os.path.join(ROOT, ".scratch", "longctx-probe.json")
CLK = os.sysconf("SC_CLK_TCK")


def engine_pid() -> int:
    """Engine-core PID: prefer the explicit file, else the GPU compute app."""
    if os.path.exists(ENGINE_PID_FILE):
        return int(open(ENGINE_PID_FILE).read().strip())
    import subprocess
    out = subprocess.run(
        ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
        capture_output=True, text=True).stdout.split()
    return int(out[0]) if out else 0


def cpu_ticks(pid: int) -> float:
    if not pid:
        return 0.0
    try:
        f = open(f"/proc/{pid}/stat").read().split()
        return (int(f[13]) + int(f[14])) / CLK
    except Exception:
        return 0.0


def build_prompt(target_tokens: int, copies: int | None = None) -> str:
    """Long coherent prompt: real project docs repeated with distinct section marks.

    Distinct markers keep most blocks cold (prefix cache can't collapse the
    whole prompt), while the text stays natural so the model keeps generating.
    `copies` is the reliable knob; the actual token count is reported from the
    server's usage.prompt_tokens (char-based estimates were ~9x off here).
    """
    sources = [os.path.join(ROOT, "AGENTS.md")]
    sources += sorted(glob.glob(os.path.join(ROOT, "docs", "*.md")))[:4]
    blob = []
    for p in sources:
        try:
            blob.append(open(p, encoding="utf-8", errors="ignore").read())
        except Exception:
            pass
    text = "\n".join(blob) or ("alpha beta gamma delta " * 1000)
    if copies is None:
        # ~3.6 chars/token nominal; caller re-checks against the reported tokens.
        copies = max(1, int(target_tokens * 3.6) // max(1, len(text)))
    parts = [f"\n\n=== SECTION {i:04d} (id {i * 7919}) ===\n{text}" for i in range(copies)]
    return ("Read the following reference material, then follow the instruction at the end.\n"
            + "".join(parts)
            + "\n\nInstruction: write a ~60 token summary of the material above.")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tokens", type=int, default=2000, help="target prompt tokens (rough)")
    ap.add_argument("--copies", type=int, default=None, help="doc copies (precise knob; overrides --tokens)")
    ap.add_argument("--gen", type=int, default=80, help="max_tokens to generate")
    ap.add_argument("--label", default="", help="run label written into the result")
    ap.add_argument("--idle-timeout", type=float, default=0.0,
                    help="wait for an idle window first (0 = don't wait)")
    args = ap.parse_args()

    prompt = build_prompt(args.tokens, args.copies)
    if args.idle_timeout:
        ok, waited = SG.wait_idle(args.idle_timeout)
        print(f"idle_window={ok} waited={waited:.1f}s", file=sys.stderr)

    pid = engine_pid()
    cpu_samples: list[tuple[float, float]] = []
    stop = threading.Event()

    def sampler() -> None:
        last_t = time.time()
        last_c = cpu_ticks(pid)
        while not stop.is_set():
            time.sleep(1.0)
            now, c = time.time(), cpu_ticks(pid)
            dt = now - last_t
            if dt > 0:
                cpu_samples.append((now, 100.0 * (c - last_c) / dt))
            last_t, last_c = now, c

    before = SG.snapshot()
    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    t0 = time.time()
    cli = SG._chat_stream(SG.BASE, SG.DIRECT_KEY, MODEL, prompt, args.gen, timeout=600)
    t1 = time.time()
    stop.set()
    th.join(timeout=2)
    after = SG.snapshot()

    itl_ms = [x * 1000 for x in cli["itl_s"]]
    warm = itl_ms[1:] if len(itl_ms) > 1 else itl_ms
    usage = cli.get("usage") or {}
    out_tok = usage.get("completion_tokens") or 0
    prompt_tok = usage.get("prompt_tokens") or 0

    dr = after.get("vllm:spec_decode_num_draft_tokens_total", 0) - before.get("vllm:spec_decode_num_draft_tokens_total", 0)
    gn = after.get("vllm:generation_tokens_total", 0) - before.get("vllm:generation_tokens_total", 0)
    step_s = dr / (t1 - t0) if dr else 0.0
    gen_cpu = [v for _, v in cpu_samples if v > 0]

    res = {
        "label": args.label or f"tokens={args.tokens}",
        "prompt_tokens_sent": prompt_tok,
        "completion_tokens": out_tok,
        "ttft_s": round(cli.get("client_ttft_s") or 0.0, 3),
        "e2e_s": round(t1 - t0, 2),
        "itl_p50_ms": round(statistics.median(warm), 1) if warm else None,
        "ms_per_step_server": round(1000 / step_s, 1) if step_s else None,
        "steps_per_s_server": round(step_s, 2),
        "tok_per_step": round(gn / (dr or 1), 3) if dr else None,
        "tok_s_true": round(out_tok / (t1 - t0), 1) if out_tok else None,
        "engine_cpu_pct_max": round(max(gen_cpu), 1) if gen_cpu else None,
        "engine_cpu_pct_median": round(statistics.median(gen_cpu), 1) if gen_cpu else None,
        "engine_pid": pid,
        "kv_pct_before": round(before.get("vllm:kv_cache_usage_perc", 0) * 100, 2),
        "kv_pct_after": round(after.get("vllm:kv_cache_usage_perc", 0) * 100, 2),
        "n_delta_chunks": cli.get("n_delta_chunks"),
    }
    history = []
    if os.path.exists(OUT):
        try:
            history = json.load(open(OUT))
        except Exception:
            history = []
    history.append(res)
    json.dump(history, open(OUT, "w"), ensure_ascii=False, indent=1)
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
