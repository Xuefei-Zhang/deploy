#!/usr/bin/env python3
"""把 agent 侧窗口对齐到服务端事实（**会写文件**，默认只出计划）。

策略（与 `ctx_check.py` 共用同一套判定线，避免"检查通过、同步又写坏"）：

    target = floor_8K( min(INTERACTIVE_CAP, server_ctx − output_reserve − SAFETY) )

    server_ctx 262144 → 196,608 (192 K)
    server_ctx 1M     → 983,040，被 INTERACTIVE_CAP 截到 262,144 (256 K)

为什么用减法而不是比例：余量要能吸收"一个工具结果突然 30–50 K"，那是绝对量，
不是百分比。为什么有 INTERACTIVE_CAP：decode 每步耗时是 22.3 ms + 24.4 ns×L，
把窗口顶到 1 M 换来的不是能力而是延迟（见 docs/coder390-1m-acceptance §5.3）。

**默认只修越界的**（OVER / THIN），不动已经合规的值 —— 自动抬高窗口是策略决定，
不该由一条同步命令替你做。要抬得显式给 `--apply-under`。

写文件的安全网（三道，缺一不可）：
  1. 先备份 `<file>.bak-ctx-<ts>`
  2. **外科式文本编辑**（正则只替换那一个数字），保留注释与格式
  3. 写后重新结构化解析，要求「唯一变化的叶子 == 目标键」且「值 == target」，
     否则回滚备份并报错

用法:
    deploy ctx sync              # 只出计划（默认）
    deploy ctx sync --yes        # 真的写
    deploy ctx sync --yes --apply-under   # 顺带把用得太少的抬到策略值
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

import ctx_check as cc

SAFETY = 32_768                 # 输出预留之外，再压一个固定余量
FLOOR = 8_192                   # target 向下对齐到 8 KiB，避免怪数字

# 每个 agent 的写入锚点：验证时要求「唯一变化的叶子路径以它结尾」
SUFFIX = {
    "opencode": "limit.context",
    "grok": "context_window",
    "jcode": "context_window",
    "openclaw": "contextWindow",
    "codex": "model_context_window",
}


def target_window(server_ctx: int, output_reserve: int) -> int | None:
    avail = server_ctx - output_reserve - SAFETY
    if avail <= 0:
        return None
    return (min(cc.INTERACTIVE_CAP, avail) // FLOOR) * FLOOR


# ─────────────────────── 结构化 diff（验证"只改了一个叶子"）───────────────────────

def diff_paths(a, b, prefix=""):
    """返回所有值不同的叶子路径；用来证明编辑没有副作用。"""
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            out += diff_paths(a.get(k), b.get(k), f"{prefix}.{k}" if prefix else str(k))
        return out
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return [prefix or "<root>"]
        for i, (x, y) in enumerate(zip(a, b)):
            out += diff_paths(x, y, f"{prefix}[{i}]")
        return out
    if a != b:
        out.append(prefix or "<root>")
    return out


def parse_text(text: str, suffix: str):
    if suffix == ".json":
        return json.loads(text)
    import tomllib
    return tomllib.loads(text)


# ─────────────────────────── 各文件的外科式写入 ───────────────────────────
# 每个 writer 只替换"那一个数字"，其余字节原样保留（注释、缩进、键顺序）。

def _sub_group(text: str, pattern: str, value: int, flags=0) -> str:
    m = re.search(pattern, text, flags)
    if not m:
        raise ValueError(f"找不到写入锚点: {pattern[:60]}")
    return text[:m.start(2)] + str(value) + text[m.end(2):]


def write_opencode(text: str, model: str, target: int, path=None) -> str:
    # opencode.json 里 limit.context 只出现在这条本地链路上
    return _sub_group(text, r'("context"\s*:\s*)(\d+)', target)


def write_openclaw(text: str, model: str, target: int, path=None) -> str:
    # 锚到目标模型的 id，再改它自己对象里的 contextWindow（文件里有 6 个同名键）
    pat = r'("id"\s*:\s*"' + re.escape(model) + r'"[^{}]*?"contextWindow"\s*:\s*)(\d+)'
    return _sub_group(text, pat, target, re.S)


def _sections(lines):
    """切出所有 TOML section：[(header, start, end)]，end 为下一个 section 的行号。"""
    idx = [i for i, ln in enumerate(lines) if re.match(r"\s*\[", ln)]
    return [(lines[i], i, (idx[n + 1] if n + 1 < len(idx) else len(lines)))
            for n, i in enumerate(idx)]


def write_grok(text: str, model: str, target: int, path=None) -> str:
    lines = text.splitlines(keepends=True)
    for header, s, e in _sections(lines):
        if not re.match(r"\s*\[model\.", header):
            continue
        body = "".join(lines[s:e])
        if not (("127.0.0.1" in body) or ("localhost" in body)):
            continue                                   # 只改指向本机的那张表
        m = re.search(r"^(\s*context_window\s*=\s*)(\d+)", body, re.M)
        if not m:
            raise ValueError(f"{header.strip()} 里没有 context_window")
        body2 = body[:m.start(2)] + str(target) + body[m.end(2):]
        return "".join(lines[:s]) + body2 + "".join(lines[e:])
    raise ValueError("找不到 base_url 指向本机的 [model.*] 表")


def write_jcode(text: str, model: str, target: int, path=None) -> str:
    lines = text.splitlines(keepends=True)
    for header, s, e in _sections(lines):
        if not re.match(r"\s*\[\[providers\.[^]]*\.models\]\]", header):
            continue
        body = "".join(lines[s:e])
        if f'id = "{model}"' not in body:
            continue                                   # 只改 id 匹配的那个 block
        m = re.search(r"^(\s*context_window\s*=\s*)(\d+)", body, re.M)
        if not m:
            raise ValueError(f"{model} 的 block 里没有 context_window")
        body2 = body[:m.start(2)] + str(target) + body[m.end(2):]
        return "".join(lines[:s]) + body2 + "".join(lines[e:])
    raise ValueError(f"找不到 id = {model} 的 [[...models]] block")


def write_codex(text: str, model: str, target: int, path=None) -> str:
    head = text.split("\n[", 1)[0]                     # 只看顶层（第一个 section 之前）
    m = re.search(r"^(\s*model_context_window\s*=\s*)(\d+)", head, re.M)
    if not m:
        raise ValueError("顶层没有 model_context_window")
    return text[:m.start(2)] + str(target) + text[m.end(2):]


WRITERS = {
    "opencode": (write_opencode, cc.read_opencode),
    "grok": (write_grok, cc.read_grok),
    "jcode": (write_jcode, cc.read_jcode),
    "openclaw": (write_openclaw, cc.read_openclaw),
    "codex": (write_codex, cc.read_codex),
}


# ─────────────────────────── 计划 ───────────────────────────

def make_plan(readings, ctx, served, apply_under=False):
    vs = cc.verdicts(readings, ctx, served)
    rows = []
    for v in vs:
        r = v.reading
        tgt = target_window(ctx, r.output) if ctx else None
        if r.missing or r.window is None or tgt is None or r.agent not in WRITERS:
            act = "SKIP"
        elif v.status in ("OVER", "THIN"):
            act = "CLAMP"
        elif v.status == "UNDER" and apply_under:
            act = "RAISE"
        else:
            act = "KEEP"
        rows.append({"verdict": v, "target": tgt, "action": act})
    return rows


def apply_one(row, home: Path):
    """写一个文件，三道安全网；失败则回滚并抛出。返回一行说明。"""
    r = row["verdict"].reading
    tgt = row["target"]
    writer, reader = WRITERS[r.agent]

    old_text = r.path.read_text()
    new_text = writer(old_text, r.model, tgt, r.path)
    if new_text == old_text:
        return f"  跳过: {r.agent:12} 文本未变（{r.window:,} 已是目标值）"

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = r.path.with_name(r.path.name + f".bak-ctx-{stamp}")
    shutil.copy2(r.path, backup)
    r.path.write_text(new_text)
    try:
        # 网 1：重新按结构化方式读，值必须真的变成 target
        after = reader(home, r.model)
        if after.window != tgt:
            raise ValueError(f"写入后读到 {after.window}，期望 {tgt}")
        # 网 2：整份配置里只有预期的那一个叶子变了
        changed = diff_paths(parse_text(old_text, r.path.suffix),
                             parse_text(new_text, r.path.suffix))
        if len(changed) != 1 or not changed[0].endswith(SUFFIX[r.agent]):
            raise ValueError(f"副作用超出预期: {changed}")
    except Exception:
        shutil.copy2(backup, r.path)                   # 回滚
        raise
    return (f"  已改: {r.agent:12} {r.window:,} → {tgt:,}   "
            f"({changed[0]})  备份 {backup.name}")


def render_plan(rows, ctx) -> str:
    lines = ["== ctx sync 计划 ==",
             f"  策略: target = min({cc.INTERACTIVE_CAP:,}, ctx − 输出 − {SAFETY:,})"
             f"，向下对齐 {FLOOR // 1024}K",
             f"  服务端: {ctx:,}" if ctx else "  服务端: 未知",
             ""]
    for row in rows:
        r = row["verdict"].reading
        cur = f"{r.window:,}" if r.window is not None else "—"
        tgt = f"{row['target']:,}" if row["target"] is not None else "—"
        mark = {"CLAMP": "→", "RAISE": "↑", "KEEP": " ", "SKIP": " "}[row["action"]]
        lines.append(f"  {mark} {r.agent:12} 现在 {cur:>10}  目标 {tgt:>10}  "
                     f"{row['verdict'].status:8} {row['action']}")
    n = sum(1 for r in rows if r["action"] in ("CLAMP", "RAISE"))
    lines += ["", f"  {n} 条待改。" + ("" if n else " 全部合规 ✓")]
    return "\n".join(lines)


# ─────────────────────────── 入口 ───────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="把 agent 窗口对齐到服务端事实")
    ap.add_argument("--yes", action="store_true", help="真的写（默认只出计划）")
    ap.add_argument("--apply-under", action="store_true",
                    help="把用得偏少的也抬到策略值")
    ap.add_argument("--server", default=os.environ.get("CTX_SERVER", "http://127.0.0.1:9070"))
    ap.add_argument("--server-ctx", type=int, default=None)
    ap.add_argument("--home", default=None)
    args = ap.parse_args(argv)

    home = Path(args.home) if args.home else Path(os.path.expanduser("~"))
    ctx, served = args.server_ctx, None
    if ctx is None:
        ctx, served, err = cc.fetch_server(args.server)
        if ctx is None:
            print(f"读不到服务端事实（{err}）→ 不同步"
                  f"（不知道目标值就别猜）", file=sys.stderr)
            return 2

    readings = [fn(home, served) for fn in cc.READERS]
    rows = make_plan(readings, ctx, served, apply_under=args.apply_under)
    print(render_plan(rows, ctx))

    todo = [r for r in rows if r["action"] in ("CLAMP", "RAISE")]
    if not todo:
        return 0
    if not args.yes:
        print("\n  这是计划。确认无误后加 --yes 执行。")
        return 0

    print()
    failed = 0
    for row in todo:
        try:
            print(apply_one(row, home))
        except Exception as exc:
            failed += 1
            print(f"  ✗ {row['verdict'].reading.agent}: {exc}")

    # 收尾：用 check 的判定线复核（同一套规则，避免自说自话）
    print()
    vs, _ctx, _sv, _err = cc.check(home=home, server_ctx=ctx, served=served,
                                   server=args.server)
    print(cc.render(vs, ctx, served, args.server))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
