#!/usr/bin/env python3
"""boot-load-profile.py — profile the most recent model-load of the default profile.

Read-only. Parses serve.log for the last completed load window. SGLang uses
`server_args= … fired up` markers while Basalt uses its native `Starting …`,
`loaded`, `kv`, and `weights loaded` markers. The parser extracts elapsed values
and timestamp gaps, computes end-to-end load time, and appends one record to
reports/boot-load/load-profile.jsonl so consecutive boots can be compared.

It never starts, stops, or touches the model. The only thing it can do wrong is
misread a log line.

Phases (SGLang reports each with an `elapsed=`):
  main_weight   Load weight end  type=Qwen4…            (big weights)
  draft_weight  Load weight end  type=DFlash2…          (draft model)
  mem_pool      Memory pool end                          (Mamba + KV)
  target_graph  Capture target verify CUDA graph end
  draft_graph   Capture draft verify CUDA graph end
  app_up        Application startup complete             (the PORT is open)
  ready         The server is fired up and ready to roll! (TRULY usable)

end_to_end = ready_ts − start_ts  (start_ts = the server_args= line)

`app_up` → `ready` is the window where the port answers but the engine still
cannot serve: warmup, `freeze_gc`, and host-memory thrash all land here.
2026-12-13: 127 s. The `gap_*` fields are the dead time *between* markers —
that is where boot slowness that SGLang does not attribute to itself hides
(cold imports, memory pressure, IO stalls). A large `gap` with a small
`elapsed` is the signature of contention (a training job fighting for
GPU/RAM/IO), not slow weights.

Which serve.log is read is derived from the profile registry (model-deploy/
models/*.yaml), defaulting to the boot-default profile — not hardcoded.

usage:
  boot-load-profile.py              record the latest boot, print table, diff vs previous
  boot-load-profile.py --all        table of every recorded boot (oldest → newest)
  boot-load-profile.py --no-save    parse + print but do not append to the history
  boot-load-profile.py --profile ID profile whose serve.log to read (default: boot default)
  boot-load-profile.py --log PATH   explicit serve.log to read
  boot-load-profile.py --quiet      no stdout; exit 0 quietly when nothing is new
"""

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
OUT_DIR = os.path.join(REPO_ROOT, "reports", "boot-load")
OUT_FILE = os.path.join(OUT_DIR, "load-profile.jsonl")

TS_FMT = "%Y-%m-%d %H:%M:%S"

# (phase, mode, regex). A "window" = one `start` line through the `ready`
# line that follows it. `start` uses match() not search(): the real start line
# has server_args={'model_path' right after the timestamp, whereas request
# logs embed 'server_args=' mid-payload inside text='...' and would false-hit.
MARKERS = [
    ("start",        "match",  re.compile(r"server_args=\{'model_path'")),
    ("main_weight",  "search", re.compile(r"Load weight end\. .*type=Qwen")),
    ("draft_weight", "search", re.compile(r"Load weight end\. .*type=DFlash")),
    ("mem_pool",     "search", re.compile(r"Memory pool end\.")),
    ("target_graph", "search", re.compile(r"Capture target verify CUDA graph end\.")),
    ("draft_graph",  "search", re.compile(r"Capture draft verify CUDA graph end\.")),
    # app_up = FastAPI says "Application startup complete" — the port is open,
    # but the engine has NOT finished warming up yet. The gap app_up → ready is
    # where freeze_gc / first-request stalls live (2026-12-13: 127 s).
    ("app_up",       "search", re.compile(r"Application startup complete")),
    # SGLang's own accounting — the most reliable single line about where the
    # boot time went (load_weight / kv_cache_allocation / scheduler_e2e).
    ("engine_timings","search", re.compile(r"Engine startup timings \(s\):")),
    ("ready",        "search", re.compile(r"The server is fired up and ready to roll")),
    # Basalt native server output.  Its stdout is timestamped by the generated
    # wrapper, then parsed through the same window machinery as SGLang.
    ("basalt_start",  "search", re.compile(r"Starting Qwen4-35B-A3B-NVFP4")),
    ("basalt_app_up", "search", re.compile(r"\[server\]\s+ready\s+https?://")),
    ("basalt_weight",  "search", re.compile(r"\[server\]\s+loaded\s+[0-9]+(?:\.[0-9]+)?GiB\s+[0-9]+(?:\.[0-9]+)?s")),
    ("basalt_kv",      "search", re.compile(r"\[server\]\s+kv\s+")),
    ("basalt_ready",   "search", re.compile(r"\[server\]\s+weights\s+loaded,\s+ctx=")),
]
# SGLang ≥ this version prefixes its own log lines with the worker PID:
#   [2026-12-13 09:13:22 PID14453] Load weight end. ...
# The old regex demanded "] " right after the timestamp, so every PID-tagged
# line was skipped and all phases came back empty (the window was still
# detected because `start`/`ready` come from uvicorn, which has no PID).
TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?: PID\d+)?\] (.*)$")
ELAPSED_RE = re.compile(r"elapsed=([0-9]+\.?[0-9]*)\s*s")
BASALT_LOADED_SECONDS_RE = re.compile(
    r"\[server\]\s+loaded\s+[0-9]+(?:\.[0-9]+)?GiB\s+([0-9]+(?:\.[0-9]+)?)s\b")
AVAIL_MEM_RE = re.compile(r"avail mem=([0-9]+\.?[0-9]*)\s*GB")
ENGINE_TIMINGS_RE = re.compile(
    r"load_weight=([0-9]+\.?[0-9]*), "
    r"kv_cache_allocation=([0-9]+\.?[0-9]*), "
    r"scheduler_e2e=([0-9]+\.?[0-9]*)")
CUDA_GRAPH_RE = re.compile(r"cuda_graph=\{(.*?)\}")


# ── Profile-aware log resolution ───────────────────────────────────────────
# The serve.log used to be hardcoded to the old coder390 profile, so after the
# boot default moved to sglang-qwen4-nvfp4 the profiler silently profiled a
# stale log — and (because of the PID bug above) an empty one. The log a
# profile writes to is declared in its YAML (engine.systemd_extra), so read it
# from there instead of guessing.

def _profile_log_path(profile: dict, profile_id: str):
    """Where does this profile's engine write serve.log? None if it has none.

    Thin wrapper over the registry's single source of truth
    (deploylib.models.serve_log_path) so both this script and
    deploylib/bootphase.py agree on the mapping.
    """
    try:
        sys.path.insert(0, os.path.join(REPO_ROOT, "deploy-lib"))
        from deploylib.models import serve_log_path
    except Exception:
        return None
    return serve_log_path(profile, profile_id)


def boot_default_profile(models):
    """The profile the boot starts → the model unit linked into default.target.

    Delegates to the registry (deploylib.models.boot_default_profile) so this
    script, deploylib/bootphase.py and scripts/post-start-link.sh all agree.
    """
    try:
        sys.path.insert(0, os.path.join(REPO_ROOT, "deploy-lib"))
        from deploylib.models import boot_default_profile as _impl
    except Exception:
        return None
    return _impl(models)


def resolve_serve_log(profile_id=None, log_path=None):
    """Return (serve_log_path, profile_id). Path may be None if undeterminable."""
    if log_path:
        return log_path, profile_id
    try:
        sys.path.insert(0, os.path.join(REPO_ROOT, "deploy-lib"))
        from deploylib.models import load_models
        models = load_models()
    except Exception as e:  # pragma: no cover - registry unreadable
        print(f"cannot read the model registry: {e}", file=sys.stderr)
        return None, profile_id
    pid = profile_id or boot_default_profile(models)
    if not pid:
        return None, None
    prof = models.get(pid)
    if not prof:
        return None, pid
    return _profile_log_path(prof, pid), pid


def last_ready_ts(path):
    """Cheap check: timestamp of the newest 'fired up' line, or None.

    Tails the log instead of scanning it, so the watchdog can call this every
    30 s without re-reading a ~400 MB file.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    tail = 32 * 1024 * 1024
    try:
        with open(path, "rb") as fh:
            if size > tail:
                fh.seek(size - tail)
            data = fh.read()
    except OSError:
        return None
    best = None
    for line in data.split(b"\n"):
        m = TS_RE.match(line.decode("utf-8", "replace"))
        if not m:
            continue
        if ("fired up and ready to roll" in m.group(2)
                or re.search(r"\[server\]\s+weights\s+loaded,\s+ctx=", m.group(2))):
            best = m.group(1)
    return best


def recorded_ready_timestamps():
    """The set of `ready` timestamps already on disk."""
    out = set()
    if not os.path.exists(OUT_FILE):
        return out
    with open(OUT_FILE) as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("ready"):
                out.add(rec["ready"])
    return out


def parse_window(path, all_windows=False):
    """Return (start_dt, {phase: {t, elapsed, raw}}) for the last load window.

    Single forward scan collecting every marker line, then walk start→ready
    windows. Normally only the last *closed* window is returned. With
    all_windows=True every window (including aborted ones that never reached
    `ready` — the signature of a watchdog kill) is returned. serve.log is
    ~1.1 GB but a plain forward read of the marker lines is a few seconds.
    """
    hits = []  # list of (phase, dt, text)
    with open(path, "r", errors="replace") as fh:
        for line in fh:
            m = TS_RE.match(line)
            if not m:
                continue
            dt, text = m.group(1), m.group(2)
            for phase, mode, rx in MARKERS:
                hit = rx.match(text) if mode == "match" else rx.search(text)
                if hit:
                    hits.append((phase, dt, text))
                    break  # one phase per line

    # walk start→ready windows, keep the last one that closes
    if not hits:
        return []
    windows = []
    cur = None
    for phase, dt, text in hits:
        is_basalt = phase.startswith("basalt_")
        normalized = {
            "basalt_start": "start",
            "basalt_app_up": "app_up",
            "basalt_weight": "main_weight",
            "basalt_kv": "mem_pool",
            "basalt_ready": "ready",
        }.get(phase, phase)
        if phase in ("start", "basalt_start"):
            if cur is not None:
                windows.append(cur)          # closed (ready) or aborted
            cur = {"start_dt": datetime.strptime(dt, TS_FMT), "phases": {},
                   "engine": "basalt" if is_basalt else "sglang"}
        elif cur is not None and normalized not in cur["phases"]:
            cur["phases"][normalized] = (dt, text)
        if cur is not None and normalized == "ready":
            cur["closed"] = True
            windows.append(cur)
            cur = None
    if cur is not None and all_windows:
        cur["closed"] = False               # aborted — never reached ready
        windows.append(cur)
    if not all_windows:
        windows = [w for w in windows if w.get("closed")]
    if not windows:
        return []

    out = []
    for w in windows:
        phases = {"start": {"t": w["start_dt"].strftime(TS_FMT)}}
        for p, (dt, _t) in w["phases"].items():
            phases[p] = {"t": dt}
            if p == "engine_timings":
                # keep the raw line — build_record parses SGLang's own numbers
                # out of it. No other phase needs the raw text.
                phases[p]["raw"] = _t
        for p, (_dt, text) in w["phases"].items():
            el = ELAPSED_RE.search(text)
            if not el and p == "main_weight":
                el = BASALT_LOADED_SECONDS_RE.search(text)
            avail = AVAIL_MEM_RE.search(text)
            if el:
                phases[p]["elapsed"] = float(el.group(1))
            if avail:
                phases[p]["avail_mem_gb"] = float(avail.group(1))
        phases["__engine"] = w.get("engine", "sglang")
        out.append((w["start_dt"], phases, w.get("closed", False)))
    return out


def gap(phases, a, b):
    """Seconds between marker a and marker b (None if either missing)."""
    if a not in phases or b not in phases:
        return None
    ta = datetime.strptime(phases[a]["t"], TS_FMT)
    tb = datetime.strptime(phases[b]["t"], TS_FMT)
    return round((tb - ta).total_seconds(), 1)


def build_record(start_dt, phases, aborted=False):
    rec = {
        "start": start_dt.strftime(TS_FMT),
        "aborted": aborted,
        "phases": {},
        "gaps": {},
        "engine": phases.get("__engine", "sglang"),
    }
    for name in ("main_weight", "draft_weight", "mem_pool", "target_graph",
                 "draft_graph", "app_up", "engine_timings"):
        if name in phases:
            rec["phases"][name] = {k: v for k, v in phases[name].items()
                                   if k not in ("t", "raw")}
            rec["phases"][name]["t"] = phases[name]["t"]
    # SGLang's own accounting — keep it verbatim, it is the ground truth for
    # "where did the boot time go" and costs nothing to carry along.
    et = phases.get("engine_timings", {}).get("raw", "")
    if et:
        m = ENGINE_TIMINGS_RE.search(et)
        if m:
            rec["engine_timings"] = {
                "load_weight": float(m.group(1)),
                "kv_cache_allocation": float(m.group(2)),
                "scheduler_e2e": float(m.group(3)),
            }
        g = CUDA_GRAPH_RE.search(et)
        if g:
            rec["engine_timings"]["cuda_graph"] = {
                k.strip(): float(v) for k, v in
                (part.split("=") for part in g.group(1).split(",") if "=" in part)
            }
    # end-to-end: start → ready
    if "ready" in phases:
        ready_t = datetime.strptime(phases["ready"]["t"], TS_FMT)
        rec["end_to_end_s"] = round((ready_t - start_dt).total_seconds(), 1)
        rec["ready"] = phases["ready"]["t"]
    else:
        rec["end_to_end_s"] = None
        rec["ready"] = None
    # port-open → really-usable. The port opens at "Application startup
    # complete"; the engine is only truly usable at "fired up". The distance
    # between them is the warmup/freeze_gc/thrash window (127 s on 2026-12-13).
    if "app_up" in phases:
        app_t = datetime.strptime(phases["app_up"]["t"], TS_FMT)
        rec["app_up"] = phases["app_up"]["t"]
        rec["app_up_to_ready_s"] = (
            round((datetime.strptime(rec["ready"], TS_FMT) - app_t).total_seconds(), 1)
            if rec.get("ready") else None
        )
    # inter-marker dead time
    if rec["engine"] == "basalt":
        chain = ["start", "app_up", "main_weight", "mem_pool", "ready"]
    else:
        chain = ["start", "main_weight", "draft_weight", "mem_pool",
                 "target_graph", "draft_graph", "app_up", "ready"]
    for i in range(len(chain) - 1):
        a, b = chain[i], chain[i + 1]
        g = gap(phases, a, b)
        if g is not None:
            rec["gaps"][f"{a}_to_{b}"] = g
    # GPU headroom at ready (last Memory pool end reports free GB)
    if "mem_pool" in phases and "avail_mem_gb" in phases["mem_pool"]:
        rec["gpu_free_at_ready_gb"] = phases["mem_pool"]["avail_mem_gb"]
    return rec


def annotate_contention(rec):
    """Did a training run overlap the load window?

    A run dir is named `YYYYMMDD-HHMMSS-fw_r9armS_...` (training *start*),
    and its mtime ≈ training *finish* (the last epoch wrote into it). The
    training interval [start, mtime] overlaps the boot window [start, ready]
    iff train_start < ready and mtime > boot_start. That catches both a
    training still running when the weights loaded and one that finished
    just after ready.
    """
    training = False
    if rec.get("start") and rec.get("ready"):
        runs_dir = os.path.abspath(os.path.join(
            REPO_ROOT, "..", "data", "sinsoft", "training", "runs"))
        if os.path.isdir(runs_dir):
            start_s = datetime.strptime(rec["start"], TS_FMT).timestamp()
            ready_s = datetime.strptime(rec["ready"], TS_FMT).timestamp()
            for d in os.listdir(runs_dir):
                m = re.match(r"(\d{8})-(\d{6})-", d)
                if not m:
                    continue
                full = os.path.join(runs_dir, d)
                if not os.path.isdir(full):
                    continue
                try:
                    train_start = datetime.strptime(
                        m.group(1) + m.group(2), "%Y%m%d%H%M%S").timestamp()
                except ValueError:
                    continue
                train_end = os.path.getmtime(full)
                if train_start < ready_s and train_end > start_s:
                    training = True
                    break
    rec["training_contended"] = training
    return rec


def fmt(v, unit=""):
    if v is None:
        return "—"
    return f"{v}{unit}"


def print_table(rec):
    if rec.get("aborted"):
        print(f"\nmodel-load profile  ·  {rec.get('start')}  [ABORTED — never reached ready]")
    else:
        print(f"\nmodel-load profile  ·  {rec.get('start')}")
    if rec.get("training_contended"):
        print("⚠  training job contended for GPU/RAM/IO during this window")
    print(f"\n  phase        elapsed   idle-before")
    if rec.get("engine") == "basalt":
        chain = [("app_up", "start_to_app_up"),
                 ("main_weight", "app_up_to_main_weight"),
                 ("mem_pool", "main_weight_to_mem_pool"),
                 ("ready", "mem_pool_to_ready")]
    else:
        chain = [("main_weight", "start_to_main_weight"),
                 ("draft_weight", "main_weight_to_draft_weight"),
                 ("mem_pool", "draft_weight_to_mem_pool"),
                 ("target_graph", "mem_pool_to_target_graph"),
                 ("draft_graph", "target_graph_to_draft_graph"),
                 ("app_up", "draft_graph_to_app_up"),
                 ("ready", "app_up_to_ready")]
    for name, gapkey in chain:
        p = rec["phases"].get(name, {})
        el = p.get("elapsed")
        g = rec["gaps"].get(gapkey)
        # idle-before = inter-marker gap minus this phase's own work
        idle = round(g - el, 1) if (g is not None and el is not None) else g
        print(f"  {name:<12} {fmt(el, ' s'):>9}   {fmt(idle, ' s'):>14}")
    print(f"\n  end-to-end (start → ready): {fmt(rec.get('end_to_end_s'), ' s')}")
    if rec.get("app_up"):
        print(f"  port open (app_up):         {rec['app_up']}")
        print(f"  …but really usable only at: {fmt(rec.get('ready'), '')}"
              f"   (+{fmt(rec.get('app_up_to_ready_s'), ' s')} of warmup/freeze_gc/thrash)")
    if rec.get("engine_timings"):
        et = rec["engine_timings"]
        print(f"\n  SGLang's own accounting:")
        print(f"    load_weight          {fmt(et.get('load_weight'), ' s')}")
        print(f"    kv_cache_allocation  {fmt(et.get('kv_cache_allocation'), ' s')}")
        print(f"    scheduler_e2e        {fmt(et.get('scheduler_e2e'), ' s')}")
        cg = et.get("cuda_graph") or {}
        if cg:
            hot = {k: v for k, v in cg.items() if v > 0}
            if hot:
                print(f"    cuda_graph           "
                      + ", ".join(f"{k}={v}s" for k, v in hot.items()))
    if rec.get("gpu_free_at_ready_gb") is not None:
        print(f"  GPU free at ready:          {fmt(rec['gpu_free_at_ready_gb'], ' GB')}")


def print_all(records):
    print(f"\nrecorded boots  ({len(records)})")
    closed = [r for r in records if r.get("end_to_end_s")]
    base = closed[0].get("end_to_end_s") if closed else None
    print(f"  {'start':<20} {'end_to_end':>10}  {'vs-first':>9}  {'train':>5}  gpu-free")
    for r in records:
        e = f"{r.get('end_to_end_s')} s" if r.get("end_to_end_s") else "(aborted)"
        d = ""
        if base and r.get("end_to_end_s"):
            d = f"{r['end_to_end_s'] - base:+} s"
        tr = "yes" if r.get("training_contended") else "no"
        gf = f"{r.get('gpu_free_at_ready_gb')} GB" if r.get("gpu_free_at_ready_gb") else "—"
        print(f"  {r.get('start','?'):<20} {e:>10}  {d:>9}  {tr:>5}  {gf}")
    if base:
        print(f"\n  baseline: first closed boot ({closed[0].get('start')}) = {base} s")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="list every recorded boot")
    ap.add_argument("--all-windows", action="store_true",
                    help="profile every load window in serve.log, including "
                         "aborted ones (watchdog kills); default: last boot only")
    ap.add_argument("--record-abort", action="store_true",
                    help="record only the still-loading (unclosed) window as an "
                         "abort — used by the watchdog when it kills a load mid-flight")
    ap.add_argument("--no-save", action="store_true", help="parse + print, don't append")
    ap.add_argument("--profile", default=None,
                    help="profile id whose serve.log to read "
                         "(default: the boot-default profile)")
    ap.add_argument("--log", default=None, help="explicit serve.log to read")
    ap.add_argument("--quiet", action="store_true",
                    help="no stdout; exit 0 quietly when there is nothing new "
                         "to record (for the watchdog)")
    args = ap.parse_args()

    if args.all:
        if not os.path.exists(OUT_FILE):
            print("no history yet — run once without --all to record.")
            return
        records = [json.loads(l) for l in open(OUT_FILE) if l.strip()]
        print_all(records)
        return

    serve_log, profile_id = resolve_serve_log(args.profile, args.log)
    if not serve_log:
        print(f"cannot determine which serve.log to read "
              f"(profile={profile_id or 'unknown'})", file=sys.stderr)
        return 2
    if not os.path.exists(serve_log):
        print(f"serve.log not found: {serve_log}", file=sys.stderr)
        return 2

    # Fast path for the watchdog: if the newest "fired up" is already in the
    # history, there is nothing new — don't re-parse a ~400 MB log.
    if args.quiet:
        newest_ready = last_ready_ts(serve_log)
        if newest_ready is None or newest_ready in recorded_ready_timestamps():
            return 0

    windows = parse_window(serve_log, all_windows=args.all_windows or args.record_abort)
    if not windows:
        if args.quiet:
            return 0
        print("no load window found in serve.log", file=sys.stderr)
        return 2

    if not args.all_windows and not args.record_abort:
        windows = windows[-1:]  # default: profile the most recent boot only

    records = []
    for start_dt, phases, closed in windows:
        rec = build_record(start_dt, phases, aborted=not closed)
        rec = annotate_contention(rec)
        if profile_id:
            rec["profile"] = profile_id
        records.append(rec)

    if not args.quiet:
        for rec in records:
            print_table(rec)

    if args.record_abort:
        # the still-loading (unclosed) window is the signature of a watchdog
        # kill mid-load. Closed ones stay in load-profile.jsonl.
        ab_file = os.path.join(OUT_DIR, "aborts.jsonl")
        unclosed = [r for r in records if r.get("aborted")]
        if not unclosed:
            print("\n  no unclosed window — nothing to record as an abort")
            return 0
        existing = []
        if os.path.exists(ab_file):
            for line in open(ab_file):
                if line.strip():
                    existing.append(json.loads(line))
        for rec in unclosed:
            key = rec.get("start")
            existing = [r for r in existing if r.get("start") != key]
            existing.append(rec)
        existing.sort(key=lambda r: r.get("start", ""))
        os.makedirs(OUT_DIR, exist_ok=True)
        with open(ab_file, "w") as fh:
            for r in existing:
                fh.write(json.dumps(r) + "\n")
        print(f"\n  {len(unclosed)} aborted load(s) recorded → {ab_file}")
        return 0

    if not args.no_save:
        # keep one record per (profile, start, aborted) so re-runs don't
        # double-write and two profiles sharing a start timestamp stay apart
        existing = []
        if os.path.exists(OUT_FILE):
            for line in open(OUT_FILE):
                if line.strip():
                    existing.append(json.loads(line))
        seen = {(r.get("profile"), r.get("start"), r.get("aborted", False))
                for r in existing}
        added = 0
        for rec in records:
            key = (rec.get("profile"), rec.get("start"), rec.get("aborted", False))
            if key not in seen:
                existing.append(rec)
                seen.add(key)
                added += 1
        existing.sort(key=lambda r: (r.get("start", ""), r.get("aborted", False)))
        os.makedirs(OUT_DIR, exist_ok=True)
        with open(OUT_FILE, "w") as fh:
            for r in existing:
                fh.write(json.dumps(r) + "\n")
        if not args.quiet:
            print(f"\n  saved → {OUT_FILE}  ({len(existing)} records on disk)")
        elif added:
            print(f"[boot-load] recorded boot {records[0].get('start')} "
                  f"({records[0].get('end_to_end_s')}s) → {OUT_FILE}",
                  file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
