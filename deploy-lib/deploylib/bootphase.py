"""开机阶段可观测 —— `deploy status` 用的只读加载进度。

为什么需要这个文件
──────────────────
一次冷启动要 10–12 分钟，**其中最难受的不是等，是不知道在等什么**。
2026-12-13 那次开机：

    09:07:09  开机，39 个 unit 同时起来
    09:07:35  开始读权重
    ………… 6 分钟没有任何可观测输出 …………
    09:13:22  权重读完
    ………… 又 3 分钟 …………
    09:17:01  端口开了（但还不能用）
    ………… 又 2 分钟 …………
    09:19:08  真的能用了

这段 12 分钟里，`deploy status` 只会说「stopped」或「running」，
`journalctl` 里全是 SGLang 的原始日志。一个运维（哪怕是这台机器的主人）
想知道「还差多久」，只能自己翻 400 MB 的 serve.log 去猜。

本模块把 serve.log 尾部解析成一个「当前阶段 + 已耗时 + 预计剩余」，
供 `deploy status` 展示。**只读**：不碰模型、不碰端口、不写任何东西。

预计剩余时间的算法
------------------
用历史记录（reports/boot-load/load-profile.jsonl）里各阶段耗时段的
**中位数**做基准：

    ETA = Σ(后续每个阶段的历史中位耗时)

比"用总时长减已耗时"准，因为开机时间的方差主要来自两个阶段
（权重读 = 磁盘、KV 池分配 = 显存扫描），其余阶段相当稳定。
历史不足时退化成「按总时长比例估算」，再不够就只报阶段不报 ETA。

运行： python3 -c "import sys; sys.path.insert(0,'deploy-lib'); from deploylib import bootphase"
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Dict, List, Optional

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
HISTORY_FILE = os.path.join(REPO_ROOT, "reports", "boot-load", "load-profile.jsonl")
TS_FMT = "%Y-%m-%d %H:%M:%S"

# 阶段顺序 = 加载顺序。每项: (phase key, 人类可读标签)
PHASES = [
    ("start",        "引擎初始化"),
    ("main_weight",  "权重读取"),
    ("draft_weight", "草稿模型加载"),
    ("mem_pool",     "KV/Mamba 内存池分配"),
    ("target_graph", "CUDA graph (target verify)"),
    ("draft_graph",  "CUDA graph (draft verify)"),
    ("app_up",       "HTTP 服务起来(端口已开)"),
    ("ready",        "收尾预热(等待可用确认)"),
]

BASALT_PHASES = [
    ("start",        "引擎初始化"),
    ("app_up",       "HTTP 服务起来(端口已开)"),
    ("main_weight",  "权重读取"),
    ("mem_pool",     "KV/Mamba 内存池分配"),
    ("ready",        "收尾预热(等待可用确认)"),
]

# 阶段在日志里的标记。顺序即优先级；一行只归一个阶段。
MARKERS = [
    ("ready",        re.compile(r"The server is fired up and ready to roll")),
    ("ready",        re.compile(r"\[server\]\s+weights\s+loaded,\s+ctx=")),
    ("app_up",       re.compile(r"Application startup complete")),
    ("app_up",       re.compile(r"\[server\]\s+ready\s+https?://")),
    ("target_graph", re.compile(r"Capture target verify CUDA graph end\.")),
    ("draft_graph",  re.compile(r"Capture draft verify CUDA graph end\.")),
    ("mem_pool",     re.compile(r"Memory pool end\.")),
    ("draft_weight", re.compile(r"Load weight end\..*type=DFlash")),
    ("main_weight",  re.compile(r"Load weight end\..*type=Qwen")),
    ("main_weight",  re.compile(r"\[server\]\s+loaded\s+[0-9]+(?:\.[0-9]+)?GiB\s+[0-9]+(?:\.[0-9]+)?s")),
    ("start",        re.compile(r"server_args=\{'model_path'")),
    ("start",        re.compile(r"Starting Qwen4-35B-A3B-NVFP4")),
    ("mem_pool",     re.compile(r"\[server\]\s+kv\s+")),
]

TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?: PID\d+)?\] (.*)$")

TAIL_BYTES = 8 * 1024 * 1024


def _phase_index_in(phase: str, phase_defs) -> int:
    for i, (k, _label) in enumerate(phase_defs):
        if k == phase:
            return i
    return -1


def _phase_index(phase: str) -> int:
    return _phase_index_in(phase, PHASES)


def _label_in(phase: str, phase_defs) -> str:
    for k, lab in phase_defs:
        if k == phase:
            return lab
    return phase


def _label(phase: str) -> str:
    return _label_in(phase, PHASES)


def _tail(path: str) -> bytes:
    try:
        size = os.path.getsize(path)
    except OSError:
        return b""
    try:
        with open(path, "rb") as fh:
            if size > TAIL_BYTES:
                fh.seek(size - TAIL_BYTES)
            return fh.read()
    except OSError:
        return b""


def read_boot_phase(log_path: str, now: Optional[datetime] = None) -> Optional[dict]:
    """当前加载到了哪一段。

    返回 None 表示「没有正在进行的加载窗口」——要么还没启动过，
    要么已经 ready（此时调用方应该显示 running 而不是 loading）。
    """
    if not log_path or not os.path.exists(log_path):
        return None
    data = _tail(log_path)
    if not data:
        return None

    now = now or datetime.now()

    # 找出最后一个加载窗口：最后一次 server_args= 之后的所有标记
    marks = []          # (phase, ts_str)
    window_start = None
    basalt_mode = False
    for raw in data.split(b"\n"):
        m = TS_RE.match(raw.decode("utf-8", "replace"))
        if not m:
            continue
        ts, text = m.group(1), m.group(2)
        if ts > now.strftime(TS_FMT):
            continue        # 未来的标记（回放 / 时钟漂移）不算
        for phase, rx in MARKERS:
            if rx.search(text):
                if "[server]" in text or text.startswith("Starting Qwen4-35B-A3B-NVFP4"):
                    basalt_mode = True
                if phase == "start":
                    window_start = ts
                    marks = []
                else:
                    marks.append((phase, ts))
                break
    if window_start is None:
        return None

    last_phase, last_ts = marks[-1] if marks else ("start", window_start)
    if last_phase == "ready":
        return None       # 已经完成，不是「正在加载」

    # 「当前阶段」= 最后一个标记之后该做的那一段。
    # 这样 elapsed 才是「这一段已经卡了多久」—— 正是运维想知道的那个数。
    phase_defs = BASALT_PHASES if basalt_mode else PHASES
    idx = _phase_index_in(last_phase, phase_defs)
    next_phase = phase_defs[idx + 1][0] if 0 <= idx < len(phase_defs) - 1 else last_phase
    next_label = _label_in(next_phase, phase_defs)

    try:
        last_dt = datetime.strptime(last_ts, TS_FMT)
    except ValueError:
        return None
    elapsed = max(0.0, (now - last_dt).total_seconds())

    return {
        "phase": next_phase,
        "phase_label": next_label,
        "phase_index": idx + 1,
        "engine": "basalt" if basalt_mode else "sglang",
        "last_marker": last_phase,
        "last_marker_ts": last_ts,
        "elapsed_s": round(elapsed, 1),
        "window_start": window_start,
        "total_elapsed_s": round(
            max(0.0, (now - datetime.strptime(window_start, TS_FMT)).total_seconds()), 1),
    }


def _median(vals: List[float]) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def history_segment_medians(history_file: str = HISTORY_FILE,
                            engine: Optional[str] = None) -> Dict[str, float]:
    """各阶段耗时段的历史中位数（秒）。"""
    seg: Dict[str, List[float]] = {}
    if not os.path.exists(history_file):
        return {}
    try:
        with open(history_file, encoding="utf-8") as fh:
            records = [json.loads(l) for l in fh if l.strip()]
    except (OSError, ValueError):
        return {}
    for rec in records:
        if rec.get("aborted") or not rec.get("end_to_end_s"):
            continue
        record_engine = rec.get("engine", "sglang")
        if engine and record_engine != engine:
            continue
        gaps = rec.get("gaps") or {}
        phase_defs = BASALT_PHASES if record_engine == "basalt" else PHASES
        names = [k for k, _ in phase_defs]
        for a, b in zip(names[:-1], names[1:]):
            g = gaps.get(f"{a}_to_{b}")
            if g is None:
                continue
            # 段时长 = 上一标记 → 本标记 的整段（含本阶段自己的活儿）。
            # ETA 要的是整段，不能减掉 elapsed —— 那是「这段一共多久」，
            # 不是「这段里有多少是等待」。
            seg.setdefault(b, []).append(float(g))
    return {k: _median(v) for k, v in seg.items()}


def estimate_eta(phase: str, history_file: str = HISTORY_FILE,
                 engine: str = "sglang") -> Optional[float]:
    """从当前阶段起，预计还要多久（秒）。历史不足时返回 None。"""
    meds = history_segment_medians(history_file, engine)
    phase_defs = BASALT_PHASES if engine == "basalt" else PHASES
    idx = _phase_index_in(phase, phase_defs)
    if idx < 0 or not meds:
        return None
    # phase = 正在执行的那一段，所以它自己这一段也要算进剩余时间里
    # （段 b 的时长 = 上一标记 → b 标记）。
    remaining = 0.0
    seen = False
    for k, _lab in phase_defs[idx:]:
        if k in meds:
            remaining += meds[k]
            seen = True
    if not seen:
        return None
    return round(remaining, 1)


def format_phase_line(info: dict, history_file: str = HISTORY_FILE) -> str:
    """一行人类可读的加载进度。"""
    eta = estimate_eta(info["phase"], history_file, info.get("engine", "sglang"))
    parts = [f"⏳ {info['phase_label']}",
             f"已 {fmt_dur(info['elapsed_s'])}"]
    if eta is not None:
        parts.append(f"预计剩余 {fmt_dur(eta)}")
    else:
        parts.append("预计剩余 —")
    parts.append(f"（本轮已 {fmt_dur(info['total_elapsed_s'])}）")
    return "  ".join(parts)


def fmt_dur(sec: Optional[float]) -> str:
    if sec is None:
        return "—"
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"
