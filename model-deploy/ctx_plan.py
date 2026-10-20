#!/usr/bin/env python3
"""`deploy ctx plan`：切到**任意**链路时，agent 侧的窗口会变成多少（离线，不用启模型）。

这是给"我要不要切过去"这个问题用的：`ctx check` 只看**当前**在跑的引擎，
而这里的每一行都是 profile YAML 声明的能力 + 策略上限，所以模型没起也能算。

    目标      = floor8K(min(agent_ctx_cap, server_ctx − 输出预留 − 32K))
    现在越界  = 保持当前配置直接切过去，会有几条请求撞 400（服务端硬顶）

越界非零不代表坏了 —— 切过去的那一刻 `set_desired_state running` 会触发一次
`ctx_sync --auto --yes`，把它改对。这个列存在的意义是让你知道"这次切换会动几条配置"。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import ctx_check as cc
import ctx_profiles as cp
import ctx_sync as cs


def build(profiles: dict[str, cp.Profile], readings, running: str | None = None):
    out = []
    for p in profiles.values():
        over = []
        targets = {}
        for r in readings:
            if r.missing or r.window is None:
                continue
            tgt = cs.target_window(p.server_ctx, r.output, p.agent_cap) \
                if p.server_ctx else None
            targets[r.agent] = tgt
            if p.server_ctx and r.window + r.output > p.server_ctx:
                over.append(r.agent)
        out.append({"profile": p, "targets": targets, "over": over,
                    "running": p.id == running})
    # 窗口大的排前面（1M 链路最需要注意），同窗口按 id
    out.sort(key=lambda x: (-(x["profile"].server_ctx or 0), x["profile"].id))
    return out


def render(rows, readings) -> str:
    n_agents = sum(1 for r in readings if not r.missing and r.window is not None)
    lines = ["== 切到任意链路时 agent 窗口会变成什么 ==",
             f"  策略: target = min(cap, ctx − 输出 − {cs.SAFETY:,})"
             f"，向下对齐 {cs.FLOOR // 1024}K；cap 默认 {cc.INTERACTIVE_CAP:,}",
             "",
             f"  {'':1}{'profile':30}{'引擎':13}{'服务端':>10}{'agent 目标':>12}"
             f"  {'现在越界':8}备注"]
    for row in rows:
        p = row["profile"]
        ctx = f"{p.server_ctx:,}" if p.server_ctx else "—"
        # 输出预留 32K 的那一档（codex/opencode）；没有就取最大目标
        std = row["targets"].get("codex") or max(
            [t for t in row["targets"].values() if t is not None], default=None)
        tgt = f"{std:,}" if std else "—"
        over = len(row["over"])
        note = []
        # cap 是"策略截断"，必须说清楚：引擎有能力 ≠ agent 会被允许用
        capped = (p.server_ctx and std and std >= p.agent_cap
                  and p.server_ctx > p.agent_cap)
        if capped:
            note.append(f"策略截断: 引擎 {p.server_ctx:,} → agent {p.agent_cap:,}"
                        f"（agent_ctx_cap={'YAML' if p.cap_source == 'yaml' else '默认'}）")
        elif p.cap_source == "yaml":
            note.append(f"cap={p.agent_cap:,}(YAML)")
        diffs = {a: t for a, t in row["targets"].items()
                 if t is not None and std is not None and t != std}
        if diffs:
            note.append("其他: " + ", ".join(f"{a} {t:,}" for a, t in sorted(diffs.items())))
        if row["running"]:
            note.append("← 正在跑")
        if p.server_ctx is None:
            note.append(f"读不到窗口键（{p.engine}）")
        lines.append(f"  {'*' if row['running'] else ' '}{p.id:30}{p.engine:13}"
                     f"{ctx:>10}{tgt:>12}  {f'{over}/{n_agents}':8}"
                     + ("  " + "; ".join(note) if note else "  —"))
    lines += ["", "  * = 当前在跑；越界 = 不做同步直接切过去会有几条撞 400",
              "  切过去的瞬间会自动跑 `deploy ctx sync --auto --yes`（见 common/desired-state.sh）"]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="各链路对应的 agent 窗口（离线矩阵）")
    ap.add_argument("--home", default=None, help="覆盖 $HOME（测试用）")
    ap.add_argument("--models-dir", default=None, help="覆盖 models/ 目录（测试用）")
    ap.add_argument("--probe", action="store_true",
                    help="顺便探测在跑的引擎并标记（默认纯离线）")
    args = ap.parse_args(argv)

    home = Path(args.home) if args.home else Path(os.path.expanduser("~"))
    profiles = cp.load_profiles(Path(args.models_dir) if args.models_dir else None)
    if not profiles:
        print("找不到任何 profile（models/*.yaml）", file=sys.stderr)
        return 2
    readings = [fn(home, None) for fn in cc.READERS]
    running = None
    if args.probe:
        prof, _note = cp.detect_running(profiles)
        running = prof.id if prof else None
    print(render(build(profiles, readings, running), readings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
