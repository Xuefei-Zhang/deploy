#!/usr/bin/env python3
"""jcode 会话生命周期采样器 — 每 N 秒记一次 9070 的分段遥测，产出 TPS-vs-上下文 曲线数据。

只读：读 /metrics + /proc，不发任何请求，不碰进程生命周期。

关键换算：
  * 上下文长度 ≈ kv_cache_usage_perc × KV_CACHE_TOKENS / max(1, num_requests_running)
    （单会话时即该会话的上下文；多会话时是平均上下文）
  * 每步耗时 = 1 / draft 增量速率（MTP 下 1 draft = 1 个 engine step）
  * TPS = (1+α) / 每步耗时；α = Δaccepted / Δdraft
  * engine CPU% 取自 GPU compute app 进程的 utime+stime 差分

用法：
    python3 .scratch/jcode-lifecycle.py                 # 默认 3s 间隔、90 分钟
    python3 .scratch/jcode-lifecycle.py --interval 2 --minutes 180
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from perfcheck import segments as SG  # noqa: E402

OUT = os.path.join(ROOT, ".scratch", "jcode-lifecycle.jsonl")
CLK = os.sysconf("SC_CLK_TCK")
KV_CACHE_TOKENS = 1_465_818     # journal: "GPU KV cache size: 1,465,818 tokens"


def engine_pid() -> int:
    """GPU compute app = engine core 进程；服务重启后会变，需定期重解析。"""
    apps = gpu_apps()
    vllm = [a for a in apps if "VLLM" in a["name"].upper() or "vllm" in a["name"]]
    return vllm[0]["pid"] if vllm else (apps[0]["pid"] if apps else 0)


def gpu_apps() -> list[dict]:
    """卡上所有 compute 进程（vLLM + 可能的训练/其它）。用来识别同卡干扰。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        return []
    apps = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3 and parts[0].isdigit():
            apps.append({"pid": int(parts[0]), "name": parts[1], "mem_mib": int(float(parts[2]))})
    return apps


def gpu_state() -> dict:
    """卡级遥测：功耗/利用率是判断“同卡是不是真在干活”的最直接证据。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,utilization.memory,memory.used,power.draw",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10).stdout.strip()
        u, um, m, p = [x.strip() for x in out.split(",")]
        return {"gpu_util": int(float(u)), "gpu_mem_util": int(float(um)),
                "gpu_mem_used_mib": int(float(m)), "gpu_power_w": float(p)}
    except Exception:
        return {"gpu_util": None, "gpu_mem_util": None, "gpu_mem_used_mib": None, "gpu_power_w": None}


def iter_steps() -> float | None:
    """引擎步数真值：vllm:iteration_tokens_total_count（直方图观测数 = 引擎步数）。

    不能用 draft 计数代替！MTP 下 batch 里每个序列各出一个 draft token，
    K>1 时会把步数高估 K 倍（曾把 ms/步 低估 K 倍，详见 2026-10-13 调查）。
    perfcheck 的 ALL_KEYS 不含这个指标，所以这里自己解析。
    """
    try:
        import urllib.request, re
        txt = urllib.request.urlopen(f"{SG.BASE}/metrics", timeout=10).read().decode()
    except Exception:
        return None
    total, seen = 0.0, False
    for line in txt.splitlines():
        if line.startswith("#") or "iteration_tokens_total_count" not in line:
            continue
        m = re.match(r'^\S+?\s+([-+eE\d.]+)$', line)
        if m:
            total += float(m.group(1)); seen = True
    return total if seen else None


def other_cpu_pct(engine: int, exclude: set[int]) -> float:
    """非 vLLM、非采样器自身的 CPU 占用总和（训练及其 dataloader 都算这里）。

    取的是累计 CPU 时间的一次快照，需调用方差分；这里返回瞬时不可得，
    所以用 /proc/<pid>/stat 的单次读数在行内差分（见 main 的 prev 快照）。
    """
    total = 0.0
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) in exclude or int(pid) == engine:
            continue
        try:
            f = open(f"/proc/{pid}/stat").read().split()
            if f[2] == "Z":
                continue
            total += (int(f[13]) + int(f[14])) / CLK
        except Exception:
            pass
    return total


def cpu_ticks(pid: int) -> float:
    if not pid:
        return 0.0
    try:
        f = open(f"/proc/{pid}/stat").read().split()
        return (int(f[13]) + int(f[14])) / CLK
    except Exception:
        return 0.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--minutes", type=float, default=90.0)
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()

    deadline = time.time() + args.minutes * 60
    pid = engine_pid()
    exclude = {os.getpid(), os.getppid()}
    prev = SG.snapshot()
    prev_cpu, prev_t = cpu_ticks(pid), time.time()
    prev_other = other_cpu_pct(pid, exclude)
    prev_iter = iter_steps()
    n = 0
    print(f"# sampling -> {args.out} (interval={args.interval}s, up to {args.minutes:.0f} min, engine pid={pid})",
          flush=True)

    with open(args.out, "a") as fh:
        while time.time() < deadline:
            time.sleep(args.interval)
            n += 1
            if n % 20 == 1:                      # 每 ~60s 重解析，容忍服务重启
                newpid = engine_pid()
                if newpid and newpid != pid:
                    pid, prev_cpu = newpid, cpu_ticks(newpid)
                    print(f"# engine pid -> {pid}", flush=True)
            try:
                cur = SG.snapshot()
            except Exception as e:
                print(f"# metrics fetch failed: {e}", flush=True)
                continue
            now = time.time()
            dt = max(1e-6, cur["ts"] - prev["ts"])
            d = lambda k: cur.get(k, 0.0) - prev.get(k, 0.0)      # noqa: E731

            draft, acc = d("vllm:spec_decode_num_draft_tokens_total"), \
                d("vllm:spec_decode_num_accepted_tokens_total")
            gen = d("vllm:generation_tokens_total")
            prm = d("vllm:prompt_tokens_total")
            it = iter_steps()
            dsteps = (it - prev_iter) if (it is not None and prev_iter is not None) else None
            # 真实引擎步速（与 batch 内请求数无关）；拿不到就退回 draft 口径并标注
            if dsteps and dsteps > 0:
                steps_s = dsteps / dt
            else:
                steps_s = draft / dt if draft > 0 else 0.0
            cpu_now, cpu_dt = cpu_ticks(pid), max(1e-6, now - prev_t)
            other_now = other_cpu_pct(pid, exclude)
            apps = gpu_apps()
            gs = gpu_state()
            run = cur.get("vllm:num_requests_running", 0.0)
            kv_pct = cur.get("vllm:kv_cache_usage_perc", 0.0)
            kv_tok = kv_pct * KV_CACHE_TOKENS

            row = {
                "ts": round(now, 3),
                "iso": datetime.now().strftime("%H:%M:%S"),
                "kv_pct": round(kv_pct * 100, 3),
                "ctx_tokens": int(kv_tok),
                "ctx_per_req": int(kv_tok / run) if run >= 1 else 0,
                "running": int(run),
                "waiting": int(cur.get("vllm:num_requests_waiting", 0.0)),
                "tps": round(gen / dt, 2),                 # 聚合输出 tok/s
                "tps_per_req": round(gen / dt / run, 2) if run >= 1 else 0.0,
                "prefill_tps": round(prm / dt, 1),
                "steps_s": round(steps_s, 2),
                "ms_per_step": round(1000 / steps_s, 1) if steps_s else 0,
                "steps_src": "iteration_tokens_count" if (dsteps and dsteps > 0) else "draft_fallback",
                "tok_per_step": round(gen / dsteps, 3) if (dsteps and dsteps > 0) else None,
                "draft": int(draft),
                "accepted": int(acc),
                "alpha": round(acc / draft, 4) if draft else None,
                "eng_cpu_pct": round(100 * (cpu_now - prev_cpu) / cpu_dt, 1),
                "other_cpu_pct": round(100 * (other_now - prev_other) / cpu_dt, 1),
                "gpu_apps": [{"pid": a["pid"], "name": a["name"][:24], "mem_mib": a["mem_mib"]}
                             for a in apps],
                "gpu_n_apps": len(apps),
                "gpu_foreign_mib": sum(a["mem_mib"] for a in apps if a["pid"] != pid),
                **gs,
                "engine_pid": pid,
            }
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            prev, prev_cpu, prev_t, prev_other = cur, cpu_now, now, other_now
            if it is not None:
                prev_iter = it
            print(f"{row['iso']} run={row['running']} ctx={row['ctx_tokens']:>7} "
                  f"tps={row['tps']:>6} ms/step={row['ms_per_step']:>6} α={row['alpha']} "
                  f"engcpu={row['eng_cpu_pct']}% othercpu={row['other_cpu_pct']}% "
                  f"gpu={row['gpu_util']}%/{row['gpu_power_w']}W foreign={row['gpu_foreign_mib']}MiB",
                  flush=True)


if __name__ == "__main__":
    main()
