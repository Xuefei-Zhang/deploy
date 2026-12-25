"""perfcheck.env_gate — 环境指纹与 REFUSE-TO-MEASURE 门.

结论先行：在这台机器上，速度数字的有效性首先取决于「谁同时在用这张卡」。
2026-10-13 的现场：同一个白天，同一个模型，量到 21.8 / 69.3 / 11.7 三个
互不可解释的数 —— 事后无法归因，因为没有一份记录写了当时 GPU/内存/进程状态。

本模块只做两件事：

  collect()   采集环境指纹（数据源可注入，便于离线单测）
  evaluate()  按策略判定 OK / CONTAMINATED / NO-MODEL

判据（全部来自可复核的系统事实，不依赖记忆）：

  | 判据 | 阈值 | 为什么 |
  |---|---|---|
  | 外来 GPU compute app | > 256 MiB | GPU 上没有"合法的邻居"；邻居会抢 SM/带宽 |
  | 活跃 swap I/O | 窗口内 pswpin+pswpout > 0 | 分页抖动直接注入每步耗时的抖动 |
  | 可用内存 | MemAvailable < 2 GiB | 引擎主线程一旦被换出，每步开销暴涨 |
  | 引擎未预热 | 引擎进程 uptime < 300 s | kernel autotune / CUDA graph 捕获期不可比 |
  | 模型未运行 | 9070 无监听 | 无对象可测 |
  | CPU 争用 | 只告警 | agent 客户端本身要吃 CPU，不能当阻断条件 |

阈值集中在 DEFAULT_POLICY，便于按证据调整（改阈值要一并改单测与 ADR）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import urllib.request

PORT = 9070
BASE = f"http://127.0.0.1:{PORT}"

# 硬阻断阈值（GiB / MiB / 秒 / 百分比）
DEFAULT_POLICY = {
    "max_foreign_gpu_mib": 256,     # GPU 上非 vLLM compute app 的容忍上限
    "min_available_gib": 2.0,       # MemAvailable 下限
    # 2026-10-14 修订: 0.0 → 0.05 MiB/s。原值"任何 swap I/O 即阻断"
    # 过于灵敏: 实测 0.008-0.01 MiB/s (8-10KB/s 页面回写) 就能触发,
    # 同一个窗口 bench c4 能过而 c1 被拒, 门禁变成噪声发生器
    # (AGENTS.md "狼来了" 坑)。0.05 MiB/s = 51KB/s, 仍远低于真在换页
    # 时的数十 MiB/s; 真活跃换页照样拦。
    "max_swap_io_mib_s": 0.05,
    "min_engine_uptime_s": 300.0,   # 引擎预热下限
    # 非引擎 CPU 占用线。**默认关闭（None）**，理由：这台机器上 agent 客户端
    # 合法地常驻吃 CPU（实测 foreign_cpu_pct 长期 1500–2400%），一条每次运行
    # 都响的告警就是噪声 —— AGENTS.md 已经记过“狼来了”这个坑（verify_routing）。
    # 该数字保留在记录里，价值是**事后解释力**而非事前拦截；要临时启用就传 policy。
    "cpu_warn_pct": None,
}

CLK_TCK = os.sysconf("SC_CLK_TCK")
PAGE_KIB = os.sysconf("SC_PAGE_SIZE") // 1024


# ────────────────────────────── 数据源 ──────────────────────────────

def process_tree_pids(root_pid: int) -> set[int]:
    """root_pid 的全部子孙 pid（含自身）。

    为什么需要它：vLLM 是单进程（nvidia-smi 里名字含 "vllm"），
    而 SGLang 是多进程架构——主进程名字是它的 venv python
    （/home/xuefeiz2/.venv/bin/python），真正占显存的
    `sglang::scheduler` 是子进程。只按名字白名单排除了 vLLM，
    就会把被测 SGLang 引擎自己判成"外来 compute app" →
    对任何 sglang profile 恒 CONTAMINATED（2026-10-14 实测踩到，
    见 docs/coder390-mixed-nvfp4-deployment-research-2026-10-14.md §8.3）。
    引擎无关的正确做法：engine_identity() 已给出监听 pid，
    把它的整棵进程树从"外来进程"里排除。
    拿不到 /proc 就返回空集合（宁滥勿缺：排不掉就保持告警）。
    """
    pids = {root_pid}
    try:
        frontier = [root_pid]
        while frontier:
            parent = frontier.pop()
            try:
                out = subprocess.run(
                    ["ps", "--ppid", str(parent), "-o", "pid", "--no-headers"],
                    capture_output=True, text=True, timeout=10).stdout
            except Exception:
                break
            for line in out.splitlines():
                line = line.strip()
                if line.isdigit():
                    child = int(line)
                    if child not in pids:
                        pids.add(child)
                        frontier.append(child)
    except Exception:
        pass
    return pids


def gpu_compute_apps() -> list[dict]:
    """GPU 上的 compute app（pid / 名称 / 显存 MiB）。拿不到就返回空表。"""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=15)
        out = []
        for line in r.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3 or not parts[0].isdigit():
                continue
            out.append({"pid": int(parts[0]), "name": parts[1],
                        "used_mib": int(float(parts[2])) if parts[2] else 0})
        return out
    except Exception:
        return []


def host_memory() -> dict:
    """宿主内存/swap（GiB）。读不到返回空 dict（视为未知，不据此阻断）。"""
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, v = line.partition(":")
                info[k.strip()] = float(v.strip().split()[0]) / 2**20  # kB → GiB
        return {
            "total_gib": round(info.get("MemTotal", 0.0), 2),
            "available_gib": round(info.get("MemAvailable", 0.0), 2),
            "swap_total_gib": round(info.get("SwapTotal", 0.0), 2),
            "swap_free_gib": round(info.get("SwapFree", 0.0), 2),
            "swap_used_gib": round(info.get("SwapTotal", 0.0) - info.get("SwapFree", 0.0), 2),
        }
    except Exception:
        return {}


def _vmstat_pages() -> tuple[float, float] | None:
    try:
        pin = pout = None
        with open("/proc/vmstat") as f:
            for line in f:
                if line.startswith("pswpin "):
                    pin = float(line.split()[1])
                elif line.startswith("pswpout "):
                    pout = float(line.split()[1])
        return (pin, pout) if pin is not None and pout is not None else None
    except Exception:
        return None


def swap_io_rate(sample_s: float = 2.0) -> dict:
    """采样窗口内的 swap I/O 速率（MiB/s）。活跃换页 = 硬阻断。"""
    a = _vmstat_pages()
    if a is None:
        return {"measured": False}
    t0 = time.time()
    time.sleep(max(0.0, sample_s))
    b = _vmstat_pages()
    dt = max(1e-6, time.time() - t0)
    if b is None:
        return {"measured": False}
    pages = max(0.0, (b[0] - a[0])) + max(0.0, (b[1] - a[1]))
    return {"measured": True, "window_s": round(dt, 2),
            "mib_per_s": round(pages * PAGE_KIB / 1024 / dt, 3)}


def listening_pid(port: int = PORT) -> int | None:
    """监听端口的进程 PID（不信任任何 PID 文件，直接问内核）。"""
    try:
        r = subprocess.run(["ss", "-tlnp", f"sport = :{port}"],
                           capture_output=True, text=True, timeout=10)
        m = re.search(r"pid=(\d+)", r.stdout)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def _proc_start_epoch(pid: int) -> float | None:
    """进程启动时刻（epoch 秒）。/proc/pid/stat 第 22 字段 = 自开机的 ticks。"""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            fields = f.read().rsplit(b")", 1)[1].split()
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
        return time.time() - (uptime - float(fields[19]) / CLK_TCK)
    except Exception:
        return None


def _unit_of(pid: int) -> str | None:
    """从 cgroup 反查 systemd 单元名（用于统计今天的重启动次数）。

    取**最内层**（最后一个）匹配，不是第一个 —— cgroup 链长这样：
      /user.slice/user-1000.slice/user@1000.service/app.slice/vllm-qwen38-fp8.service
    取第一个会得到 `user@1000.service`，于是重启动计数永远查到 0。
    这个 bug 会让“今天重启了 17 次”这个核心事实消失，务必保留测试。
    """
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            text = f.read()
        m = re.findall(r"/([\w.@-]+\.service)", text)
        return m[-1] if m else None
    except Exception:
        return None


def engine_identity(port: int = PORT) -> dict | None:
    """引擎身份：PID / 启动时刻 / uptime / 生效 cmdline / 配置指纹 / 单元名。

    这是 ADR-0002 的核心：没有身份的基线一律作废。cmdline 里已包含全部
    会影响速度的 flag（投机解码、max-model-len、attention backend、并发上限…），
    所以它的哈希就是配置指纹。
    """
    pid = listening_pid(port)
    if not pid:
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\x00") if a]
    except Exception:
        return None
    started = _proc_start_epoch(pid)
    basalt_model, basalt_alias, basalt_config = _basalt_identity(argv)
    fingerprint_input = {"argv": argv}
    if basalt_config:
        try:
            fingerprint_input["basalt_config"] = open(
                basalt_config, encoding="utf-8").read()
        except OSError:
            fingerprint_input["basalt_config"] = basalt_config
    canon = json.dumps(fingerprint_input, sort_keys=True, ensure_ascii=False)
    return {
        "pid": pid,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)) if started else None,
        "uptime_s": round(time.time() - started, 1) if started else None,
        "unit": _unit_of(pid),
        "argv": argv,
        "config_fingerprint": hashlib.sha256(canon.encode()).hexdigest()[:16],
        "engine_type": "basalt" if any("basalt" in a for a in argv) else "unknown",
        "served_alias": (_flag_value(argv, "--served-model-name") or basalt_alias),
        "checkpoint": basalt_model or _positional_model(argv),
        "config_path": basalt_config,
        "speculative": _flag_value(argv, "--speculative-config"),
        "max_model_len": _flag_value(argv, "--max-model-len"),
    }


def _flag_value(argv: list[str], flag: str) -> str | None:
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def _positional_model(argv: list[str]) -> str | None:
    """`vllm serve <path>` 的位置参数."""
    for i, a in enumerate(argv):
        if a == "serve" and i + 1 < len(argv):
            candidate = argv[i + 1]
            if not candidate.startswith("-"):
                return candidate
            break
    return None


def _basalt_identity(argv: list[str]) -> tuple[str | None, str | None, str | None]:
    """Resolve Basalt's packed checkpoint and alias from ``--config``.

    Basalt serves ``basalt serve --config <json>``.  Treating the token after
    ``serve`` as a model path (the vLLM rule) records ``--config`` as the
    checkpoint and makes every baseline incomparable.  The generated JSON is
    the authoritative source for the packed checkpoint and HTTP alias.
    """
    if not any("basalt" in a for a in argv):
        return None, None, None
    config = _flag_value(argv, "--config")
    if not config or not os.path.isfile(config):
        return None, None, config
    try:
        data = json.load(open(config, encoding="utf-8"))
        model = (data.get("models") or [{}])[0]
        return model.get("model"), model.get("alias"), config
    except (OSError, ValueError, TypeError):
        return None, None, config


def _count_restarts(journal_text: str, unit: str) -> int:
    """从 journal 文本里数 systemd 的 Started 行。

    必须匹配完整的 `Started <unit>`，不能只匹配 "Started " —— vLLM 自己也会
    日志 `INFO: Started server process [1234]`，宽松匹配会把 17 次真实重启
    数成 32 次（实测差异 15 条）。纯函数，便于单测。
    """
    needle = f"Started {unit}"
    return sum(1 for line in journal_text.splitlines() if needle in line)


def restarts_today(unit: str | None) -> int | None:
    """今天该单元被 systemd 启动的次数。缺失 systemd/journal 时返回 None（未知）。"""
    if not unit:
        return None
    try:
        r = subprocess.run(
            ["journalctl", "--user", "-u", unit, "--since", "today", "--no-pager"],
            capture_output=True, text=True, timeout=30)
        return _count_restarts(r.stdout, unit)
    except Exception:
        return None


def _cpu_ticks() -> float:
    """全系统累计 CPU ticks（user+nice+system+idle+...）。"""
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("cpu "):
                    return float(sum(int(x) for x in line.split()[1:]))
    except Exception:
        pass
    return 0.0


def _proc_cpu_ticks(pid: int) -> float:
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            fields = f.read().rsplit(b")", 1)[1].split()
        return float(int(fields[11]) + int(fields[12]))  # utime + stime
    except Exception:
        return 0.0


def foreign_cpu_pct(engine_pid: int | None, sample_s: float = 2.0) -> dict:
    """非引擎进程（含训练/dataloader/agent）占用的 CPU，单位 = 核×100%。

    这是告警项不是阻断项：agent 客户端本身合法地吃 CPU。它存在的意义是
    事后解释力 —— 2026-10-13 那批样本里它一直是 150–241%，而结论里没提。
    """
    if not engine_pid:
        return {"measured": False}
    try:
        c0, e0, t0 = _cpu_ticks(), _proc_cpu_ticks(engine_pid), time.time()
        time.sleep(max(0.0, sample_s))
        c1, e1, t1 = _cpu_ticks(), _proc_cpu_ticks(engine_pid), time.time()
    except Exception:
        return {"measured": False}
    dt = max(1e-6, t1 - t0)
    total = 100 * (c1 - c0) / CLK_TCK / dt
    engine = 100 * (e1 - e0) / CLK_TCK / dt
    return {"measured": True, "total_cpu_pct": round(total, 1),
            "engine_cpu_pct": round(engine, 1),
            "foreign_cpu_pct": round(max(0.0, total - engine), 1)}


def metrics_gauges(port: int = PORT) -> dict:
    """9070 上的实时负载闸门读数（running / waiting / kv）。"""
    try:
        text = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=10).read().decode()
    except Exception:
        return {}
    g = {}
    for line in text.splitlines():
        if line.startswith("vllm:num_requests_running{"):
            g["running"] = float(line.rsplit(" ", 1)[1])
        elif line.startswith("vllm:num_requests_waiting{"):
            g["waiting"] = float(line.rsplit(" ", 1)[1])
        elif line.startswith("vllm:kv_cache_usage_perc{"):
            g["kv_cache_usage_perc"] = round(float(line.rsplit(" ", 1)[1]), 4)
    return g


SOURCES = {
    "gpu_apps": gpu_compute_apps,
    "host_mem": host_memory,
    "swap_io": swap_io_rate,
    "engine": engine_identity,
    "restarts": None,          # 需要 engine.unit，collect() 里二次调用
    "cpu": None,               # 需要 engine.pid
    "gauges": metrics_gauges,
}


def collect(sources: dict | None = None, sample_s: float = 2.0) -> dict:
    """采集一份完整环境指纹。sources 可注入（离线单测用）。"""
    src = dict(SOURCES)
    if sources:
        src.update(sources)
    eng = src["engine"]()
    cpu = (src["cpu"] or foreign_cpu_pct)(eng["pid"] if eng else None, sample_s) \
        if (src["cpu"] or foreign_cpu_pct) is foreign_cpu_pct else src["cpu"]()
    fp = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "engine": eng,
        "gpu_apps": src["gpu_apps"](),
        "host_mem": src["host_mem"](),
        "swap_io": src["swap_io"](sample_s=sample_s),
        "restarts_today": (src["restarts"] or restarts_today)(eng["unit"] if eng else None),
        "cpu": cpu,
        "gauges": src["gauges"](),
    }
    fp["env_fingerprint"] = fingerprint(fp)
    return fp


def fingerprint(fp: dict) -> str:
    """环境指纹 = 稳定子集的哈希（排除 ts / gauges 这类每秒都在变的量）。"""
    stable = {
        "checkpoint": (fp.get("engine") or {}).get("checkpoint"),
        "config_fingerprint": (fp.get("engine") or {}).get("config_fingerprint"),
        "gpu_apps": sorted((a.get("name"), a.get("used_mib")) for a in fp.get("gpu_apps") or []),
    }
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()[:16]


# ────────────────────────────── 判定 ──────────────────────────────

def evaluate(fp: dict, policy: dict | None = None) -> dict:
    """环境可否出数。返回 {verdict, reasons[], warnings[], exit_code}。

    verdict:
      OK              —— 允许产出性能数字
      CONTAMINATED    —— 硬阻断，必须 REFUSE-TO-MEASURE
      NO-MODEL        —— 9070 没有引擎，无对象可测
    """
    pol = {**DEFAULT_POLICY, **(policy or {})}
    reasons: list[str] = []
    warnings: list[str] = []

    eng = fp.get("engine")
    if not eng:
        return {"verdict": "NO-MODEL", "reasons": [f":{PORT} 无监听进程，没有可测对象"],
                "warnings": [], "exit_code": 4}

    # 被测引擎自己的进程树（引擎无关：主 pid → 全部子孙）。
    # vLLM 单进程占显存；SGLang 主进程只占 ~700MiB、真正干活占 74GB 的
    # scheduler 是子进程。只用 "vllm" 名字过滤会把 SGLang 自己判成外来者。
    own_pids = process_tree_pids(eng["pid"]) if eng.get("pid") else set()
    foreign = [a for a in fp.get("gpu_apps") or []
               if a.get("pid") not in own_pids
               and (a.get("used_mib") or 0) > pol["max_foreign_gpu_mib"]]
    if foreign:
        own_note = f"（已排除引擎进程树 {len(own_pids)} 个 pid）" if own_pids else ""
        cnt = ", ".join(f"{a['name']}(pid {a['pid']}, {a['used_mib']} MiB)" for a in foreign)
        reasons.append(f"GPU 上有外来 compute app{own_note}：{cnt}")

    mem = fp.get("host_mem") or {}
    if mem and mem.get("available_gib") is not None \
            and mem["available_gib"] < pol["min_available_gib"]:
        reasons.append(f"宿主可用内存 {mem['available_gib']} GiB < "
                       f"{pol['min_available_gib']} GiB")

    sw = fp.get("swap_io") or {}
    if sw.get("measured") and sw.get("mib_per_s", 0.0) > pol["max_swap_io_mib_s"]:
        used = (fp.get("host_mem") or {}).get("swap_used_gib")
        reasons.append(f"采样窗口内有活跃 swap I/O {sw['mib_per_s']} MiB/s"
                       + (f"（swap 已占用 {used} GiB）" if used is not None else ""))

    up = eng.get("uptime_s")
    if up is not None and up < pol["min_engine_uptime_s"]:
        reasons.append(f"引擎未预热：uptime {up} s < {pol['min_engine_uptime_s']} s")

    cpu = fp.get("cpu") or {}
    if (pol.get("cpu_warn_pct") is not None and cpu.get("measured")
            and cpu.get("foreign_cpu_pct", 0.0) > pol["cpu_warn_pct"]):
        warnings.append(f"非引擎进程占用 {cpu['foreign_cpu_pct']}% CPU"
                        f"（> {pol['cpu_warn_pct']}%，仅告警）")

    rt = fp.get("restarts_today")
    if rt is not None and rt > 3:
        warnings.append(f"该单元今天已被重启 {rt} 次 —— 历史测量很可能来自不同进程")

    g = fp.get("gauges") or {}
    if g.get("running"):
        warnings.append(f"当前有 {g['running']} 个请求在跑（控制工况需要空窗）")

    if reasons:
        return {"verdict": "CONTAMINATED", "reasons": reasons,
                "warnings": warnings, "exit_code": 3}
    return {"verdict": "OK", "reasons": [], "warnings": warnings, "exit_code": 0}


if __name__ == "__main__":   # 可直接执行：CI 观测步骤与手工排障都不用拉起整个 perfcheck
    import json as _json
    import sys as _sys

    _fp = collect()
    _ev = evaluate(_fp)
    print(_json.dumps({"env": _fp, "gate": _ev}, ensure_ascii=False, indent=1))
    _sys.exit(_ev["exit_code"])
