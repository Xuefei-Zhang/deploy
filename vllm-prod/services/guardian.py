#!/usr/bin/env python3
"""sysguard - GPU/VLLM/System health daemon with crash capture."""
import asyncio
import json
import os
import re
import shutil
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from collections import deque

H = Path.home()
DATA = H / "guardian" / "data"
PID = H / "guardian" / "guardian.pid"
CFG = H / "guardian" / "config.json"

G = {"temp_warn": 85, "temp_crit": 95, "pcie_g_min": 4, "pcie_w_min": 8, "smi_tmo": 5}
S = {"mem_warn": 90, "swap_warn": 80, "disk_warn": 90}
V = {"url": "http://localhost:9070/metrics", "tmo": 5, "miss_crit": 5}
W = {"retain_w": 8}

_shutdown = asyncio.Event()
_dmesg = deque(maxlen=500)
_miss = 0
_cooldown = {}
_COOLDOWN_S = 300
_CRASH_LOCK = asyncio.Lock()

def ts():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def tdir():
    d = DATA / datetime.now().strftime("%Y-W%V")
    d.mkdir(parents=True, exist_ok=True)
    return d

def tlog():
    p = tdir() / f"guardian-{datetime.now().strftime('%Y-%m-%d')}.log"
    return p

def log(lv, msg, **kw):
    try:
        with open(tlog(), "a") as f:
            f.write(json.dumps({"ts": ts(), "level": lv, "msg": msg, **kw}) + "\n")
    except Exception:
        pass

async def run(cmd, tmo=10):
    try:
        p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        o, e = await asyncio.wait_for(p.communicate(), timeout=tmo)
        return p.returncode, o.decode(errors="replace"), e.decode(errors="replace")
    except asyncio.TimeoutError:
        await p.communicate()
        return -1, "", f"TIMEOUT {tmo}s"
    except Exception as e:
        return -2, "", str(e)

async def run_s(cmd, tmo=10):
    try:
        p = await asyncio.create_subprocess_shell(cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        o, e = await asyncio.wait_for(p.communicate(), timeout=tmo)
        return p.returncode, o.decode(errors="replace"), e.decode(errors="replace")
    except asyncio.TimeoutError:
        await p.communicate()
        return -1, "", f"TIMEOUT {tmo}s"
    except Exception as e:
        return -2, "", str(e)

CAPTURES = [
    ("dmesg", ["dmesg", "-T"]),
    ("nv-smi", ["nvidia-smi"], 8),
    ("nv-q", ["nvidia-smi", "-q"], 8),
    ("nv-ver", "cat /proc/driver/nvidia/version 2>/dev/null"),
    ("nv-gpu", "cat /proc/driver/nvidia/gpus/*/information 2>/dev/null"),
    ("ps", ["ps", "auxf"]),
    ("vm", ["vmstat"]),
    ("free", ["free", "-h"]),
    ("df", ["df", "-h"]),
    ("pci", ["lspci", "-vnn", "-d", "10de:"]),
    ("log", "tail -500 /var/log/syslog 2>/dev/null || true"),
    ("kern", "tail -500 /var/log/kern.log 2>/dev/null || true"),
    ("jctl", "journalctl --no-pager -n 500 -k"),
    ("kdump", "systemctl status kdump-tools"),
    ("kdump_cfg", "kdump-config show 2>/dev/null || true"),
    ("crash", "ls -la /var/crash/ 2>/dev/null"),
    ("crash_new", "ls -lt /var/crash/ 2>/dev/null | head -20"),
]

async def _cap(d, t):
    n, c = t[0], t[1]
    tmo = t[2] if len(t) > 2 else 10
    rc, o, e = await run_s(c, tmo) if isinstance(c, str) else await run(c, tmo)
    (d / f"{n}.txt").write_text(f"rc={rc}\n{o}\n---STDERR---\n{e}")

async def crash(tp, det):
    async with _CRASH_LOCK:
        now = time.monotonic()
        if tp in _cooldown and now - _cooldown[tp] < _COOLDOWN_S:
            return
        _cooldown[tp] = now
        st = ts().replace(" ", "_").replace(":", "-")
        d = tdir() / f"crash-{st}"
        d.mkdir(parents=True, exist_ok=True)
        log("CRASH", f"{tp}: {det}", dir=str(d))
        print(f"\n!!! CRASH {tp} !!!", file=sys.stderr)
        (d / "manifest.json").write_text(json.dumps({"time": ts(), "type": tp, "detail": det[:1000], "host": os.uname().nodename, "kernel": os.uname().release}, indent=2))
        await asyncio.gather(*[_cap(d, t) for t in CAPTURES])
        log("CRASH", f"saved: {d}")

async def gpu(cfg):
    f = "index,name,temperature.gpu,power.draw,power.limit,pcie.link.gen.current,pcie.link.width.current,memory.used,memory.total,utilization.gpu,utilization.memory"
    rc, o, e = await run(["nvidia-smi", f"--query-gpu={f}", "--format=csv,noheader,nounits"], cfg["smi_tmo"])
    if rc != 0:
        log("CRITICAL", f"nvidia-smi FAILED: {e.strip()[:200]}")
        await crash("nvidia_smi_failed", e.strip()[:500])
        return
    p = [x.strip() for x in o.strip().split(",")]
    if len(p) < 11:
        return
    g = {"temp": int(p[2]) or 0, "power": p[3], "limit": p[4], "g": p[5], "w": p[6], "mem": p[7], "tot": p[8], "gpu": p[9], "mem_%": p[10]}
    if g["temp"] >= cfg["temp_crit"]:
        log("CRITICAL", f"GPU temp {g['temp']}C >= critical")
        await crash("gpu_temp_critical", f"temp={g['temp']}C")
    elif g["temp"] >= cfg["temp_warn"]:
        log("WARN", f"GPU temp {g['temp']}C >= warn")
    try:
        if int(g["g"]) < cfg["pcie_g_min"]:
            log("WARN", f"PCIe gen throttled: {g['g']}")
    except ValueError:
        pass
    try:
        if int(g["w"]) < cfg["pcie_w_min"]:
            log("WARN", f"PCIe width degraded: {g['w']}")
    except ValueError:
        pass
    log("INFO", "gpu_ok", gpu=g)

async def kern():
    rc, o, _ = await run(["dmesg", "-T"], 5)
    if rc != 0:
        return
    new = [l for l in o.strip().split("\n") if l not in _dmesg]
    _dmesg.extend(new)
    xid = re.compile(r"Xid\s*\(\s*PCI:\s*(\S+)\s*\):\s*(\d+)")
    for line in new:
        m = xid.search(line)
        if m:
            log("CRITICAL", f"XID {m.group(2)} on {m.group(1)}: {line.strip()[:300]}")
            await crash(f"xid_{m.group(2)}", line.strip()[:1000])
            continue
        if "NVRM" in line and any(k in line for k in ["failed", "error", "fatal", "fault", "Xid", "timeout", "reset", "fallen"]):
            log("CRITICAL", f"NVRM: {line.strip()[:300]}")
            await crash("nvrm_error", line.strip()[:1000])
            continue
        if "Out of memory" in line or "Kill process" in line:
            log("CRITICAL", f"OOM: {line.strip()[:300]}")
            await crash("oom_kill", line.strip()[:1000])
            continue
        if "Kernel panic" in line:
            log("CRITICAL", f"PANIC: {line.strip()[:300]}")
            await crash("kernel_panic", line.strip()[:1000])
            continue
        if any(k in line for k in ["PCIe Bus Error", "AER", "non-fatal", "malfunct"]):
            log("WARN", f"PCIe: {line.strip()[:300]}")
        if any(k in line for k in ["fbcon: Deferring", "i915drmfb"]):
            log("INFO", f"drm: {line.strip()[:200]}")

async def vllm(cfg):
    global _miss
    r1, _, _ = await run(["pgrep", "-f", "vllm serve"], 3)
    r2, _, _ = await run(["pgrep", "-f", "VLLM::EngineCore"], 3)
    if r1 != 0 or r2 != 0:
        log("CRITICAL", "VLLM dead", serve=r1, engine=r2)
        await crash("vllm_dead", "serve/engine missing")
        _miss = 0
        return
    tmo = cfg["tmo"]
    rc, o, _ = await run(["curl", "-sf", "--max-time", str(tmo), cfg["url"]], tmo + 2)
    if rc == 0:
        if _miss > 0:
            log("INFO", f"VLLM metrics recovered after {_miss} misses")
        _miss = 0
        kv = re.search(r"vllm:kv_cache_usage_perc\{.*?\}\s+(\S+)", o)
        rq = re.search(r"vllm:num_requests_running\s+(\S+)", o)
        log("INFO", "vllm_ok", kv=kv.group(1) if kv else "?", req=rq.group(1) if rq else "?")
    else:
        _miss += 1
        if _miss >= cfg["miss_crit"]:
            log("WARN", f"VLLM metrics dead x{_miss}")
            await crash("vllm_metrics_dead", f"metrics unreachable x{_miss}")
            _miss = cfg["miss_crit"]

def parse_size(s):
    s = s.strip().upper()
    mul = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    for suffix in mul:
        if s.endswith(suffix):
            try:
                return int(s[:-1]) * mul[suffix]
            except ValueError:
                pass
    try:
        return int(s)
    except ValueError:
        return 0

async def _ram_mitigate(pct):
    if pct >= 95:
        log("CRITICAL", f"RAM {pct:.1f}% >= 95%: stopping VLLM gracefully")
        await run_s("pgrep -f 'vllm serve' | head -1 | xargs -r kill -SIGTERM || true", 10)
        log("CRITICAL", "VLLM SIGTERM sent, waiting 30s then SIGKILL")
        await asyncio.sleep(30)
        await run_s("pgrep -f 'vllm serve' | head -1 | xargs -r kill -SIGKILL || true", 10)
    elif pct >= 90:
        log("WARN", f"RAM {pct:.1f}% >= 90%: dropping page cache + process cleanup")
        await run_s("sudo sync && sudo sysctl -w vm.drop_caches=3 2>/dev/null || true", 5)
        await run_s("systemctl --user show-environment | grep -q VLLM && sudo systemctl stop vllm 2>/dev/null || true", 5)
    elif pct >= 80:
        log("WARN", f"RAM {pct:.1f}% >= 80%: dropping page cache (read-only)")
        await run_s("sudo sync && sudo sysctl -w vm.drop_caches=1 2>/dev/null || true", 5)
    elif pct >= 70:
        log("INFO", f"RAM {pct:.1f}% >= 70%: approaching danger zone")

async def main():
    gc = {"temp_warn": G["temp_warn"], "temp_crit": G["temp_crit"], "pcie_g_min": G["pcie_g_min"], "pcie_w_min": G["pcie_w_min"], "smi_tmo": G["smi_tmo"]}
    sc = {"mem_warn": S["mem_warn"], "swap_warn": S["swap_warn"], "disk_warn": S["disk_warn"]}
    vc = {"url": V["url"], "tmo": V["tmo"], "miss_crit": V["miss_crit"]}

    if CFG.exists():
        with open(CFG) as f:
            u = json.load(f)
        for k, v in u.items():
            if isinstance(v, dict):
                gc.update(v)

    weeks = W["retain_w"]
    now = datetime.now()
    for wd in DATA.iterdir():
        if wd.is_dir() and wd.name.startswith("20"):
            try:
                if (now - datetime.strptime(wd.name[:10], "%Y-%m-%d")).days > weeks * 7:
                    shutil.rmtree(wd)
            except (ValueError, OSError):
                pass

    PID.write_text(str(os.getpid()))
    DATA.mkdir(parents=True, exist_ok=True)
    log("INFO", "started", pid=os.getpid())
    print(f"sysguard PID={os.getpid()} data={DATA}")

    def _sig(s, f):
        log("INFO", f"signal {s}, stopping")
        _shutdown.set()
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    tg = tk = tv = tr = td = tkd = 0
    try:
        while not _shutdown.is_set():
            n = time.monotonic()
            if n - tg >= 10:
                await gpu(gc)
                tg = n
            if n - tk >= 5:
                await kern()
                tk = n
            if n - tv >= 10:
                await vllm(vc)
                tv = n
            if n - tr >= 10:
                rco, ro, _ = await run(["free", "-b"])
                if rco == 0:
                    p = [x.strip() for x in ro.strip().split("\n") if x.startswith("Mem:") or x.startswith("Swap:")]
                    for line in p:
                        pp = line.split()
                        section = pp[0].rstrip(":")
                        tot = int(pp[1]) or 1
                        used = int(pp[2])
                        free = int(pp[3]) if len(pp) > 3 else 0
                        buff_cache = int(pp[5]) if len(pp) > 5 else 0
                        avail = int(pp[6]) if len(pp) > 6 else 0
                        pct_u = used / tot * 100
                        log("INFO", f"sys_{section.lower()}",
                            tot_mb=tot/1024**2, used_mb=used/1024**2,
                            free_mb=free/1024**2, avail_mb=avail/1024**2,
                            buff_cache_mb=buff_cache/1024**2, pct_u=pct_u)
                        if section == "Mem" and pct_u >= 70:
                            await _ram_mitigate(pct_u)
                        elif section == "Swap":
                            if pct_u >= sc["swap_warn"]:
                                log("WARN", f"Swap {pct_u:.1f}%")
                    tr = n
            if n - td >= 30:
                rc, o, _ = await run(["df", "--output=pcent,target"])
                if rc == 0:
                    for l in o.split("\n"):
                        for p in re.findall(r"(\d+)%", l):
                            if int(p) >= sc["disk_warn"]:
                                log("WARN", f"Disk {p}%: {l.strip()}")
                td = n
            if n - tkd >= 60:
                rc, o, _ = await run(["kdump-config", "show"])
                if rc == 0:
                    st = [l for l in o.split("\n") if "current state:" in l]
                    if st and "ready" in st[0]:
                        log("INFO", "kdump_ok", state=st[0].strip())
                    else:
                        log("WARN", "kdump_not_ready", state=st[0].strip() if st else "unknown")
                else:
                    log("WARN", "kdump_missing")
                tkd = n
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        pass
    finally:
        log("INFO", "stopped")
        PID.unlink(missing_ok=True)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
