"""perfcheck.records — 运行记录与不可变基线（ADR-0004）.

治的病：2026-10-13 的 `ab-baseline.json` 里没有 cmdline、没有 yaml 指纹、
没有引擎 PID、没有 vllm 版本 —— 于是"他改好了，70 tok/s"这句话无法被
证伪。**基线必须有身份。**

规则：
  1. 每次测量 = 一条 run record，append 到 `reports/bench/runs.jsonl`
  2. 每条 record 自带 env_fingerprint（环境）与 config_fingerprint（引擎参数）
  3. 基线 = `reports/bench/baselines/<name>.json`，**写入后不可变**；
     已存在则拒绝覆盖（除非 force=True），且记录是谁在什么时候写的
  4. 与基线比较时先比指纹：不一致 → STALE-BASELINE，**不是 NEUTRAL**

记录目录进 git（全是数字，体积小）；这是"能被审计"的前提。
"""

from __future__ import annotations

import hashlib
import json
import os
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BENCH_DIR = os.path.join(ROOT, "reports", "bench")
RUNS_JSONL = os.path.join(BENCH_DIR, "runs.jsonl")
BASELINES_DIR = os.path.join(BENCH_DIR, "baselines")

# 判据：±5% 是历史遗留的断言值；真实噪声地板由 `suite --noise` 实测后写进基线。
DEFAULT_NEUTRAL_BAND = 5.0


def new_run_id(tier: str = "quick", now: float | None = None) -> str:
    return f"{tier}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now or time.time()))}"


def ensure_dirs() -> None:
    os.makedirs(BASELINES_DIR, exist_ok=True)


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def write_run(rec: dict, bench_dir: str | None = None) -> str:
    """追加一条 run record（jsonl 追加 + 单文件快照），返回单文件路径。

    jsonl 是**只追加**的审计流，永不重写；单文件便于人肉查看与 git diff。
    """
    d = bench_dir or BENCH_DIR
    os.makedirs(os.path.join(d, "baselines"), exist_ok=True)
    os.makedirs(os.path.join(d, "runs"), exist_ok=True)
    rec = dict(rec)
    rec.setdefault("run_id", new_run_id(rec.get("tier", "quick")))
    rec.setdefault("recorded_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
    rec["record_sha256"] = hashlib.sha256(_canon(
        {k: v for k, v in rec.items() if k != "record_sha256"}).encode()).hexdigest()[:16]
    path = os.path.join(d, "runs", f"{rec['run_id']}.json")
    if os.path.exists(path):                       # 同秒重跑：加后缀，不覆盖
        rec["run_id"] += "-b"
        path = os.path.join(d, "runs", f"{rec['run_id']}.json")
    with open(path, "w") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    with open(os.path.join(d, "runs.jsonl"), "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return path


def load_runs(bench_dir: str | None = None, limit: int | None = None) -> list[dict]:
    p = os.path.join(bench_dir or BENCH_DIR, "runs.jsonl")
    if not os.path.exists(p):
        return []
    out = []
    with open(p) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out[-limit:] if limit else out


def save_baseline(name: str, rec: dict, force: bool = False,
                  bench_dir: str | None = None) -> tuple[bool, str]:
    """把一条 record 提升为基线。已存在则拒绝（不可变），返回 (是否写入, 路径/原因)。

    REFUSED 的记录**一律拒绝**，连 force 也不行：它里面没有任何速度数字，
    提升它等于制造一条无身份的基线 —— 之后每次 comparisonable 都是拿"没有数据"
    比"没有数据"，而 compare() 的历史行为会把它报成 NEUTRAL（即 exit 0）。
    路径很短：脏环境期跑一次 `deploy test quick --promote v0`。
    """
    if rec.get("record_verdict") == "REFUSED":
        return False, ("基线必须带数字：该记录是 REFUSED（环境不达标，未产出任何速度数字）；"
                       "在干净环境里重跑后再提升")
    d = os.path.join(bench_dir or BENCH_DIR, "baselines")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{name}.json")
    if os.path.exists(path) and not force:
        return False, (f"baseline '{name}' 已存在且不可变（{path}）；"
                       f"改名或显式 --force")
    base = dict(rec)
    base["baseline_name"] = name
    base["promoted_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    with open(path, "w") as f:
        json.dump(base, f, ensure_ascii=False, indent=1)
    return True, path


def list_baselines(bench_dir: str | None = None) -> list[str]:
    """列出已有基线名。

    **必须走同一个 BENCH_DIR**：2026-10-13 夜里的真实 bug —— CLI 的 --promote
    写在 `reports/bench/baselines/`，而 --list 去 `reports/perfcheck/bench/`
    找，于是刚提升完的基线在列表里"不存在"。路径只能有一处定义。
    """
    d = os.path.join(bench_dir or BENCH_DIR, "baselines")
    if not os.path.isdir(d):
        return []
    return sorted(f[:-5] for f in os.listdir(d) if f.endswith(".json"))


def load_baseline(name: str, bench_dir: str | None = None) -> dict | None:
    path = os.path.join(bench_dir or BENCH_DIR, "baselines", f"{name}.json")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


# ───────────────────────── 对比与裁决 ─────────────────────────

def identity_mismatches(base: dict, run: dict) -> list[str]:
    """基线 vs 本次运行的身份差异。非空 = 基线失效（STALE-BASELINE）。"""
    bad = []
    be, re_ = base.get("engine") or {}, run.get("engine") or {}
    if be.get("checkpoint") != re_.get("checkpoint"):
        bad.append(f"checkpoint 不同：基线 {be.get('checkpoint')} ≠ 本次 {re_.get('checkpoint')}")
    if be.get("config_fingerprint") != re_.get("config_fingerprint"):
        bad.append(f"配置指纹不同：{be.get('config_fingerprint')} ≠ {re_.get('config_fingerprint')}"
                   f"（引擎参数已变，基线不可比）")
    return bad


def _cell_index(run: dict) -> dict:
    return {c["cell"]: c for c in run.get("cells") or [] if c.get("verdict") == "OK"}


def compare(run: dict, base: dict, metric: str = "per_req_tok_s",
            neutral_band: float = DEFAULT_NEUTRAL_BAND) -> dict:
    """逐格对比并裁决。

    判据顺序（重要）：
      1. 身份不一致      → STALE-BASELINE（整条记录作废，逐格不再比较）
      2. 任一侧无该格数据 → NO-DATA
      3. |Δ%| ≤ neutral  → NEUTRAL
      4. 否则 GAIN / REGRESSION
    """
    bad = identity_mismatches(base, run)
    if bad:
        return {"verdict": "STALE-BASELINE", "reasons": bad, "cells": {},
                "run_verdict": run.get("record_verdict")}
    bi, ri = _cell_index(base), _cell_index(run)
    cells = {}
    for name in sorted(set(bi) | set(ri)):
        b, r = bi.get(name), ri.get(name)
        if not b or not r or b.get(metric) in (None, 0) or r.get(metric) is None:
            cells[name] = {"verdict": "NO-DATA", "metric": metric}
            continue
        delta = (r[metric] - b[metric]) / b[metric] * 100
        cells[name] = {
            "metric": metric,
            "baseline": round(b[metric], 2), "current": round(r[metric], 2),
            "delta_pct": round(delta, 1),
            "verdict": ("GAIN" if delta > neutral_band else
                        "REGRESSION" if delta < -neutral_band else "NEUTRAL"),
        }
    verdicts = [c["verdict"] for c in cells.values()]
    reasons: list[str] = []
    if run.get("record_verdict") == "REFUSED":
        # 不能只报一个干巴巴的 NO-DATA：得说清是"环境脏导致本次根本没出数"。
        reasons.append("本次运行是 REFUSED（环境不达标），没有可比较的速度数字")
    if not cells:
        # 两侧**一个可比格子都没有**。这里必须是 NO-DATA 而不是 NEUTRAL：
        # 调用方（cmd_compare）把 NEUTRAL 当"有依据的通过"并 exit 0，于是
        # "完全没有数据"会被静默当成"通过"——正是这条命令注释里禁止的事。
        # 走得到的路径：两侧都是 REFUSED（如提升记录来自脏环境）。
        reasons.append("两侧都没有出过数的 per cell，无可比对象；"
                       "这不是「未变」，是「没有证据」")
    overall = ("NO-DATA" if not cells else
               "REGRESSION" if "REGRESSION" in verdicts else
               "GAIN" if "GAIN" in verdicts else
               "NO-DATA" if all(v == "NO-DATA" for v in verdicts) else
               "NEUTRAL")
    return {"verdict": overall, "reasons": reasons, "metric": metric,
            "neutral_band_pct": neutral_band, "cells": cells,
            "run_verdict": run.get("record_verdict")}


def noise_floor(values: list[float]) -> dict:
    """自噪声地板：同一配置重复测量得到的自身波动。

    ADR-0003 的前置条件 —— 小于噪声地板的差异不许叫优化。
    用 (max-min)/median 的百分比表达，比标准差更抗「状态双峰」这种畸形分布。
    """
    xs = [v for v in values if v is not None]
    if len(xs) < 2:
        return {"n": len(xs), "usable": False,
                "reason": "需要 ≥2 次重复测量才能估噪声地板"}
    xs_sorted = sorted(xs)
    med = xs_sorted[len(xs_sorted) // 2]
    if not med:
        return {"n": len(xs), "usable": False, "reason": "中位数为 0"}
    spread = (xs_sorted[-1] - xs_sorted[0]) / med * 100
    return {"n": len(xs), "usable": True, "median": round(med, 2),
            "min": round(xs_sorted[0], 2), "max": round(xs_sorted[-1], 2),
            "spread_pct": round(spread, 1)}


def gate_verdict(run: dict, base: dict | None = None,
                 floors: dict | None = None) -> dict:
    """双门裁决（ADR-0003）：噪声门回答"变了吗"，绝对门回答"够不够"。

    floors: {"per_req_tok_s": 100.0, ...} —— 用户需求线，与基线无关。
    """
    out: dict = {"record_verdict": run.get("record_verdict", "UNKNOWN"),
                 "noise_gate": None, "absolute_gate": None,
                 "reasons": [], "notes": []}
    if base is None:
        # 无基线是「信息」不是「阻断」：新配置的第一轮本来就没有基线，
        # 若把它当阻断，就永远无法产生第一个 PASS。
        out["notes"].append("无基线：只能判绝对门，不能判趋势")
    else:
        cmp_ = compare(run, base)
        out["noise_gate"] = cmp_
        if cmp_["verdict"] == "STALE-BASELINE":
            out["reasons"].extend(cmp_["reasons"])
        elif cmp_["verdict"] == "REGRESSION":
            worst = {k: v for k, v in (cmp_.get("cells") or {}).items()
                     if v.get("verdict") == "REGRESSION"}
            out["reasons"].append(
                "噪声门判定退化：" + ", ".join(
                    f"{k} {v.get('delta_pct')}%" for k, v in worst.items()))
    if floors:
        cells = _cell_index(run)
        rows = {}
        for name, floor in floors.items():
            v = (cells.get(name) or {}).get("per_req_tok_s")
            rows[name] = {"floor": floor, "measured": v,
                          "verdict": ("NO-DATA" if v is None else
                                      "PASS" if v >= floor else "BELOW-FLOOR")}
        out["absolute_gate"] = rows
        out["reasons"].extend(f"{k}: {v['measured']} < {v['floor']}"
                              for k, v in rows.items() if v["verdict"] == "BELOW-FLOOR")
    out["pass"] = out["record_verdict"] == "PASS" and not out["reasons"]
    return out
