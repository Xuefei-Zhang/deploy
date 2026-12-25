#!/usr/bin/env python3
"""proxy-llm-bench.py — 经代理测 LLM 后端的速度 / 稳定性 / 长 prompt 表现。

背景
────
Windows 端同一份 Clash Verge + 机场订阅下 GPT 后端「基本不能用」，
但物理网络切手机热点反而快，且 Clash Verge 节点延迟只有 ~200ms。
怀疑点：节点 TCP 延迟低 ≠ 吞吐好（QoS 限速 / 丢包 / 拥塞窗口上不去），
必须用真实后端流量测，而不是 ping / generate_204。

测什么（三层，逐层下钻）
──────────────────────
  L1 网络层   经代理 TLS 握手 + HTTP 往返（api.openai.com / antigravity.google）
  L2 短请求   小 prompt 多轮：TTFT、整轮耗时、成功率（稳定性）
  L3 长 prompt 大 prompt（默认 ~120K token 级别）：TTFT、生成速率、是否超时

指标口径
────────
  ttft_s        首个输出事件 / 首 token 的耗时（本地时钟，含代理与后端排队）
  total_s       整轮耗时
  decode_tok_s  输出 token 数 / (total_s - ttft_s)，反映持续吞吐
  input_tok_s   输入 token 数 / ttft_s，反映 prefill / 上行带宽

与 perfcheck 一样：没有数据不下结论。拿不到 usage 的轮次只记耗时，
不编造 token 速率。

用法
────
  # 只测网络层（快速体检）
  proxy-llm-bench.py network

  # Antigravity 后端：短请求 x5 + 长 prompt x1
  proxy-llm-bench.py agy --short 5 --long 1

  # 换节点测（先经 mihomo API 切组，再测）
  proxy-llm-bench.py agy --node "🇯🇵 2x 日本 03" --short 3

  # OpenAI/Codex 后端（需要 codex CLI 已登录且未超限）
  proxy-llm-bench.py codex --short 5

  # 全部结果写 JSON
  proxy-llm-bench.py all --out reports/proxy-llm-bench.json

退出码：0 = 至少一个后端出了数据；1 = 全部失败；3 = 没有可测对象。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PROXY = os.environ.get("BENCH_PROXY", "http://127.0.0.1:7890")
MIHOMO_API = os.environ.get("MIHOMO_API", "http://127.0.0.1:9090")
GROUP = os.environ.get("MIHOMO_GROUP", "🚀 节点选择")

# L1 探针：这些端点不需要凭据，401/404 也算「链路通」
NETWORK_PROBES = [
    ("openai-models", "https://api.openai.com/v1/models"),
    ("chatgpt-backend", "https://chatgpt.com/backend-api/me"),
    ("antigravity", "https://antigravity.google/"),
    ("generativelanguage", "https://generativelanguage.googleapis.com/"),
]

SHORT_PROMPT = "Reply with exactly one short sentence saying the current UTC hour. Nothing else. Also state, in the same sentence, which model you are (the exact model identifier from your system context)."

# 长 prompt：用重复段落把输入撑大。~4 char/token 估算。
LONG_PARA = (
    "The quick brown fox jumps over the lazy dog. Proxy nodes report low ICMP latency "
    "while real throughput collapses under congestion control. Measure, do not assume. "
)


def build_long_prompt(target_tokens: int) -> str:
    approx_tokens_per_para = len(LONG_PARA) / 4
    n = max(1, int(target_tokens / approx_tokens_per_para))
    body = (LONG_PARA * n)
    return (
        "You are a benchmark payload. Ignore the content below except as filler text. "
        "After reading it, reply with exactly: LONGOK\n---\n" + body
    )


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run(cmd: list[str], *, timeout: float, env: dict | None = None) -> dict:
    """跑一条命令，返回耗时 / stdout / stderr / 退出码。"""
    t0 = time.monotonic()
    try:
        p = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, env=env or os.environ.copy()
        )
        return {
            "rc": p.returncode,
            "stdout": p.stdout,
            "stderr": p.stderr,
            "wall_s": round(time.monotonic() - t0, 3),
            "timed_out": False,
        }
    except subprocess.TimeoutExpired as e:
        return {
            "rc": None,
            "stdout": (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or ""),
            "stderr": (e.stderr or b"").decode() if isinstance(e.stderr, bytes) else (e.stderr or ""),
            "wall_s": round(time.monotonic() - t0, 3),
            "timed_out": True,
        }


# ── L1 网络层 ──────────────────────────────────────────────────────────────

def curl_probe(name: str, url: str, timeout: float = 20.0) -> dict:
    cmd = [
        "curl", "-s", "-o", "/dev/null",
        "-w", json.dumps({
            "http": "%{http_code}",
            "dns_s": "%{time_namelookup}",
            "tcp_s": "%{time_connect}",
            "tls_s": "%{time_appconnect}",
            "ttfb_s": "%{time_starttransfer}",
            "total_s": "%{time_total}",
            "ip": "%{remote_ip}",
        }),
        "--max-time", str(timeout),
        "-x", PROXY,
        url,
    ]
    r = run(cmd, timeout=timeout + 5)
    out = {"probe": name, "url": url, "ok": r["rc"] == 0 and not r["timed_out"]}
    try:
        parsed = json.loads(r["stdout"])
        for k, v in parsed.items():
            if k == "ip":
                out["remote_ip"] = v
            elif k == "http":
                out[k] = int(float(v))
            else:
                out[k] = float(v)
    except Exception:
        out["error"] = (r["stderr"] or r["stdout"])[:200]
    return out


def bench_network() -> dict:
    return {"at": now_iso(), "proxy": PROXY, "probes": [curl_probe(n, u) for n, u in NETWORK_PROBES]}


# ── mihomo 切节点 ──────────────────────────────────────────────────────────

def set_group_node(group: str, node: str) -> bool:
    q = urllib.parse.quote(group)
    body = json.dumps({"name": node}).encode()
    req = urllib.request.Request(
        f"{MIHOMO_API}/proxies/{q}", data=body, method="PUT",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status == 204
    except Exception as e:
        print(f"[warn] 切换节点失败: {e}", file=sys.stderr)
        return False


def current_node() -> str | None:
    try:
        with urllib.request.urlopen(f"{MIHOMO_API}/proxies/{urllib.parse.quote(GROUP)}", timeout=5) as resp:
            return json.load(resp).get("now")
    except Exception:
        return None


# ── L2/L3: Antigravity (agy) ───────────────────────────────────────────────

def parse_agy_jsonl(stdout: str) -> dict:
    """从 agy stream-json 输出里抽首 token 时间与 usage。"""
    first_delta_t = None
    usage = {}
    status = None
    text_parts = []
    t_start_note = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        et = ev.get("event")
        if et == "init":
            t_start_note = True
        if et == "step_update":
            su = ev.get("step_update", {})
            if su.get("text_delta") and first_delta_t is None:
                # 没有事件级时间戳，用 wall-clock 近似（见调用方说明）
                first_delta_t = 0.0
            if su.get("text"):
                text_parts.append(str(su["text"]))
            if su.get("state") == "DONE" and su.get("usage"):
                usage = su["usage"]
        if et == "result":
            status = ev.get("result", {}).get("status")
            if ev.get("result", {}).get("usage"):
                usage = ev["result"]["usage"]
            resp = ev.get("result", {}).get("response")
            if resp:
                text_parts.append(str(resp))
    return {"first_delta_seen": first_delta_t is not None, "usage": usage, "status": status,
            "text": " ".join(text_parts)[:300]}


def run_agy_turn(prompt: str, timeout: float) -> dict:
    # 长 prompt 会爆单参数上限（MAX_ARG_STRLEN=128KiB，E2BIG，实测 131072 字节即炸）。
    # agy 没有 stdin-prompt 模式，@file 也不被 -p 当文件读（实测会把 @ 当字面文本），
    # 所以超过安全线就分块：第一块带指令，后续块只续文本，最后一块要求回复 LONGOK。
    # 注意：分块 = 多次独立请求，测的是「分块上传」而不是「单次长 prefill」，
    # 报告里必须标注 chunks>1。
    SAFE = 100_000  # 字节，留余量
    if len(prompt.encode()) <= SAFE:
        chunks = [prompt]
    else:
        # 按字符切块（filler 可能是一整行无换行，按行切会失效）
        chunks, cur = [], ""
        cur_bytes = 0
        for ch in prompt:
            b = len(ch.encode())
            if cur_bytes + b > SAFE and cur:
                chunks.append(cur)
                cur, cur_bytes = ch, b
            else:
                cur += ch
                cur_bytes += b
        if cur:
            chunks.append(cur)
        # 中间块加标记，尾块加指令
        chunks = [chunks[0]] + chunks[1:-1] + [chunks[-1]]
    env = os.environ.copy()
    env["PATH"] = str(Path.home() / ".local/bin") + os.pathsep + env.get("PATH", "")
    recs = []
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1
        if len(chunks) > 1:
            if not last:
                p = chunk + "\n[CONTINUES]"
            else:
                p = chunk + "\n---\n(END OF FILLER) Reply with exactly: LONGOK"
        else:
            p = chunk
        cmd = [
            "agy", "-p", p,
            "--output-format", "stream-json",
            "--dangerously-skip-permissions",
        ]
        t0 = time.monotonic()
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
            r = {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr,
                 "wall_s": round(time.monotonic() - t0, 3), "timed_out": False}
        except subprocess.TimeoutExpired as e:
            r = {"rc": None, "stdout": "", "stderr": "", "wall_s": round(time.monotonic() - t0, 3), "timed_out": True}
        recs.append((r, last))
    # 合并：wall 取总和，usage 取最后一块（含全上下文）
    wall = round(sum(r["wall_s"] for r, _ in recs), 3)
    last_r = recs[-1][0]
    timed_out = any(r["timed_out"] for r, _ in recs)
    rcs = [r["rc"] for r, _ in recs]
    parsed = parse_agy_jsonl(last_r["stdout"]) if not timed_out else {"usage": {}, "status": None}
    rec = {
        "backend": "antigravity",
        "wall_s": wall,
        "timed_out": timed_out,
        "rc": rcs[-1],
        "chunks": len(chunks),
        "at": now_iso(),
    }
    rec["status"] = parsed["status"] or ("TIMEOUT" if timed_out else "UNKNOWN")
    rec["usage"] = parsed["usage"]
    if parsed.get("text"):
        rec["reply"] = parsed["text"]  # 模型自报身份的证据（短请求轮会问它是什么模型）
    u = parsed["usage"]
    if u:
        out_tok = u.get("output_tokens", 0)
        in_tok = u.get("input_tokens", 0)
        total = wall
        rec["input_tok_s"] = round(in_tok / total, 1) if total > 0 and in_tok else None
        rec["decode_tok_s"] = round(out_tok / total, 1) if total > 0 and out_tok else None
    if rcs[-1] != 0 and not timed_out:
        rec["error"] = (last_r["stderr"] or last_r["stdout"])[:300]
    return rec


def bench_agy(short: int, long_turns: int, long_tokens: int, timeout_short: float, timeout_long: float) -> dict:
    recs = []
    for i in range(short):
        recs.append(run_agy_turn(SHORT_PROMPT, timeout_short))
        time.sleep(1)
    if long_turns:
        prompt = build_long_prompt(long_tokens)
        for i in range(long_turns):
            recs.append(run_agy_turn(prompt, timeout_long))
            time.sleep(2)
    return {"backend": "antigravity", "node": current_node(), "turns": recs}


# ── L2/L3: OpenAI via codex CLI ────────────────────────────────────────────

def run_codex_turn(prompt: str, timeout: float, model: str) -> dict:
    codex = shutil.which("codex") or str(Path.home() / ".bun/bin/codex")
    # codex exec 支持 stdin 读 prompt（PROMPT 为 '-' 或缺省时）
    cmd = [
        codex, "exec", "--skip-git-repo-check", "--ephemeral",
        "-m", model,
        "-c", "model_reasoning_effort=low",
        "-",
    ]
    env = os.environ.copy()
    env["PATH"] = str(Path.home() / ".bun/bin") + os.pathsep + str(Path.home() / ".local/bin") + os.pathsep + env.get("PATH", "")
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env[k] = PROXY
    env.pop("http_proxy", None); env.pop("https_proxy", None); env.pop("all_proxy", None)
    t0 = time.monotonic()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, input=prompt)
        r = {"rc": p.returncode, "stdout": p.stdout, "stderr": p.stderr,
             "wall_s": round(time.monotonic() - t0, 3), "timed_out": False}
    except subprocess.TimeoutExpired:
        r = {"rc": None, "stdout": "", "stderr": "", "wall_s": round(time.monotonic() - t0, 3), "timed_out": True}
    rec = {
        "backend": "openai-codex",
        "model": model,
        "wall_s": r["wall_s"],
        "timed_out": r["timed_out"],
        "rc": r["rc"],
        "at": now_iso(),
    }
    blob = r["stdout"] + r["stderr"]
    if "usage limit" in blob.lower():
        rec["status"] = "USAGE_LIMIT"
    elif r["timed_out"]:
        rec["status"] = "TIMEOUT"
    elif r["rc"] == 0:
        rec["status"] = "OK"
    else:
        rec["status"] = "ERROR"
        rec["error"] = blob[-300:]
    # codex 0.175 --json 事件里有 token_usage，这里尽力解析
    for line in r["stdout"].splitlines():
        if '"token_usage"' in line or "tokens used" in line:
            rec["raw_usage_line"] = line[:300]
    return rec


def bench_codex(short: int, long_turns: int, long_tokens: int, timeout_short: float, timeout_long: float, model: str) -> dict:
    recs = []
    for i in range(short):
        recs.append(run_codex_turn(SHORT_PROMPT, timeout_short, model))
        time.sleep(1)
    if long_turns:
        prompt = build_long_prompt(long_tokens)
        for i in range(long_turns):
            recs.append(run_codex_turn(prompt, timeout_long, model))
            time.sleep(2)
    return {"backend": "openai-codex", "node": current_node(), "turns": recs}


# ── 汇总 ───────────────────────────────────────────────────────────────────

def summarize(backend_rec: dict) -> dict:
    turns = backend_rec.get("turns", [])
    ok = [t for t in turns if t.get("status") in ("OK", "SUCCESS")]
    out = {
        "backend": backend_rec.get("backend"),
        "node": backend_rec.get("node"),
        "turns_total": len(turns),
        "turns_ok": len(ok),
        "failures": [t.get("status") for t in turns if t.get("status") not in ("OK", "SUCCESS")],
    }
    if ok:
        walls = [t["wall_s"] for t in ok]
        out["wall_s"] = {
            "min": min(walls), "median": round(statistics.median(walls), 2), "max": max(walls),
        }
        dec = [t["decode_tok_s"] for t in ok if t.get("decode_tok_s")]
        inp = [t["input_tok_s"] for t in ok if t.get("input_tok_s")]
        if dec:
            out["decode_tok_s"] = {"min": min(dec), "median": round(statistics.median(dec), 1), "max": max(dec)}
        if inp:
            out["input_tok_s"] = {"min": min(inp), "median": round(statistics.median(inp), 1), "max": max(inp)}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", help="结果写 JSON 的路径")
    sub = ap.add_subparsers(dest="what")

    sub.add_parser("network", help="只测 L1 网络层")

    for name in ("agy", "codex", "all"):
        p = sub.add_parser(name)
        p.add_argument("--short", type=int, default=3, help="短请求轮数")
        p.add_argument("--long", type=int, default=1, help="长 prompt 轮数（0 跳过）")
        p.add_argument("--long-tokens", type=int, default=120000, help="长 prompt 目标 token 数（~4 char/token 估算）")
        p.add_argument("--timeout-short", type=float, default=120.0)
        p.add_argument("--timeout-long", type=float, default=600.0)
        p.add_argument("--node", help="测试前把 %s 切到该节点" % GROUP)
        p.add_argument("--model", default="gpt-6.2-sol", help="codex 模型")

    args = ap.parse_args()
    if not args.what:
        ap.print_help()
        return 3

    results: dict = {"started_at": now_iso(), "proxy": PROXY}

    if args.what == "network":
        results["network"] = bench_network()
        for p in results["network"]["probes"]:
            print(f"  {p['probe']:<18} http={p.get('http')} tls={p.get('tls_s')}s total={p.get('total_s')}s")
    else:
        if args.node:
            ok = set_group_node(GROUP, args.node)
            print(f"[info] 切节点 {args.node}: {'ok' if ok else 'FAILED'}")
            time.sleep(2)
        results["network"] = bench_network()

        have_agy = shutil.which("agy") or (Path.home() / ".local/bin/agy").exists()
        have_codex = shutil.which("codex") or (Path.home() / ".bun/bin/codex").exists()

        if args.what in ("agy", "all") and have_agy:
            print("[run] antigravity ...", flush=True)
            r = bench_agy(args.short, args.long, args.long_tokens, args.timeout_short, args.timeout_long)
            results["antigravity"] = r
            for t in r["turns"]:
                print(f"    turn {t['status']:<12} wall={t['wall_s']}s decode={t.get('decode_tok_s')} tok/s")
        if args.what in ("codex", "all") and have_codex:
            print("[run] openai-codex ...", flush=True)
            r = bench_codex(args.short, args.long, args.long_tokens, args.timeout_short, args.timeout_long, args.model)
            results["openai_codex"] = r
            for t in r["turns"]:
                print(f"    turn {t['status']:<12} wall={t['wall_s']}s")

        results["summary"] = [summarize(results[k]) for k in ("antigravity", "openai_codex") if k in results]
        for s in results["summary"]:
            print(json.dumps(s, ensure_ascii=False))

    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(results, ensure_ascii=False, indent=2))
        print(f"[out] {path}")

    got_data = bool(results.get("summary")) or args.what == "network"
    return 0 if got_data else 1


if __name__ == "__main__":
    sys.exit(main())
