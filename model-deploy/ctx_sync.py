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
    # Claude Code 的窗口不在用户配置里，而在它自己的"未知模型假设"里；
    # 唯一的覆盖开关是 settings.json 的 env（2.1.303 二进制确认存在）。
    "claude-code": "env.CLAUDE_CODE_MAX_CONTEXT_TOKENS",
}


def target_window(server_ctx: int, output_reserve: int,
                  cap: int = cc.INTERACTIVE_CAP) -> int | None:
    avail = server_ctx - output_reserve - SAFETY
    if avail <= 0:
        return None
    return (min(cap, avail) // FLOOR) * FLOOR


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

def _scan_object(text: str, start: int):
    """从 start 扫到所在对象的结束 '}'，收集本对象里所有 `"key": <整数>` 叶子。

    返回 [(key, depth, value_start, value_end)]，depth 相对"当前对象"（0 = 本层）。
    为什么要手写扫描：JSON 里对象可以嵌套（openclaw 的 model 自带 `cost: {...}`），
    用 `[^{}]*?` 之类正则会静默匹配失败——2026-10-21 就是这么翻车的。
    """
    i, depth, leaves = start, 0, []
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == '"':
                    break
                j += 1
            m = re.match(r'"([^"\\]*)"\s*:\s*(\d+)', text[i:i + 300])
            if m:
                leaves.append((m.group(1), depth, i + m.start(2), i + m.end(2)))
                i += m.end(2)
                continue
            i = j + 1
            continue
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            if depth == 0:
                return leaves
            depth -= 1
        i += 1
    return leaves


def _set_in_object(text: str, anchor: str, key: str, value: int,
                   depth: int | None = 0) -> str:
    m = re.search(anchor, text)
    if not m:
        raise ValueError(f"找不到写入锚点: {anchor[:60]}")
    leaves = [l for l in _scan_object(text, m.end()) if l[0] == key]
    if depth is not None:
        leaves = [l for l in leaves if l[1] == depth]
    if not leaves:
        raise ValueError(f"锚点对象里没有 {key}（depth={depth}）")
    _, _, vs, ve = leaves[0]
    return text[:vs] + str(value) + text[ve:]


def write_opencode(text: str, model: str, target: int, path=None) -> str:
    # 锚到目标模型的键，再改它 limit.context（同一份文件里可能还有别的模型）
    anchor = r'"' + re.escape(model) + r'"\s*:\s*\{'
    return _set_in_object(text, anchor, "context", target, depth=None)


def write_openclaw(text: str, model: str, target: int, path=None) -> str:
    # id 与 contextWindow 在同一层；中间可能夹着嵌套的 cost/input 对象
    anchor = r'"id"\s*:\s*"' + re.escape(model) + r'"'
    return _set_in_object(text, anchor, "contextWindow", target, depth=0)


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


def write_claude_code(text: str, model: str, target: int, path=None) -> str:
    """Claude Code 的 settings.json 是纯 JSON，没有注释要保。

    这里用结构化改写而不是正则插字符串：`env` 可能是 `{}` 也可能是 6 个键，
    手写插入很容易留下尾逗号（JSON 直接坏掉）。
    """
    data = json.loads(text)
    env = data.setdefault("env", {})
    env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(target)
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


WRITERS = {
    "opencode": (write_opencode, cc.read_opencode),
    "grok": (write_grok, cc.read_grok),
    "jcode": (write_jcode, cc.read_jcode),
    "openclaw": (write_openclaw, cc.read_openclaw),
    "codex": (write_codex, cc.read_codex),
    "claude-code": (write_claude_code, cc.read_claude_code),
}


# ─────────────────────────── 计划 ───────────────────────────

def make_plan(readings, ctx, served, apply_under=False, exact=False,
              cap: int = cc.INTERACTIVE_CAP):
    """exact=True ⇒ 把每条窗口**设成** target（切换链路时的语义）。

    保守模式（默认）只修越界的；exact 模式两个方向都对齐 —— 因为"切到哪条链路，
    agent 就用这条链路的窗口"是个状态同步问题，不是单向告警。
    """
    vs = cc.verdicts(readings, ctx, served, cap=cap)
    rows = []
    for v in vs:
        r = v.reading
        tgt = target_window(ctx, r.output, cap) if ctx else None
        if r.missing or r.window is None or tgt is None or r.agent not in WRITERS:
            act = "SKIP"
        elif exact:
            act = ("CLAMP" if r.window > tgt
                   else "RAISE" if r.window < tgt else "KEEP")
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


def render_plan(rows, ctx, cap=None, source="") -> str:
    cap = cc.INTERACTIVE_CAP if cap is None else cap
    lines = ["== ctx sync 计划 ==",
             f"  策略: target = min({cap:,}, ctx − 输出 − {SAFETY:,})"
             f"，向下对齐 {FLOOR // 1024}K",
             f"  服务端: {ctx:,}" + (f"   （来源: {source}）" if source else "")
             if ctx else "  服务端: 未知",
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


def _resolve_ctx(args):
    """把「服务端窗口 / 策略上限 / 来源」定下来。

    规则住在 ctx_profiles.resolve（ctx check / ctx sync / ctx plan 共用一份），
    这里只负责把 CLI 参数递进去。
    """
    import ctx_profiles as cp
    try:
        return cp.resolve(
            profile_id=args.from_profile, auto=args.auto,
            models_dir=Path(args.models_dir) if args.models_dir else None,
            server=args.server, cap_override=args.cap)
    except KeyError as exc:
        return None, None, None, "", str(exc.args[0])


# ─────────────────────────── 入口 ───────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="把 agent 窗口对齐到服务端事实")
    ap.add_argument("--yes", action="store_true", help="真的写（默认只出计划）")
    ap.add_argument("--apply-under", action="store_true",
                    help="把用得偏少的也抬到策略值")
    ap.add_argument("--exact", action="store_true",
                    help="两个方向都对齐到 target（切换链路时的语义）")
    ap.add_argument("--auto", action="store_true",
                    help="按当前在跑的 profile 自动对齐（隐含 --exact）")
    ap.add_argument("--from-profile", default=None, metavar="ID",
                    help="按指定 profile 的声明对齐（引擎没起也能算）")
    ap.add_argument("--cap", type=int, default=None,
                    help="覆盖 agent 侧策略上限（默认取 profile 的 agent_ctx_cap）")
    ap.add_argument("--models-dir", default=None, help="覆盖 models/ 目录（测试用）")
    ap.add_argument("--server", default=os.environ.get("CTX_SERVER", "http://127.0.0.1:9070"))
    ap.add_argument("--server-ctx", type=int, default=None)
    ap.add_argument("--home", default=None)
    args = ap.parse_args(argv)

    home = Path(args.home) if args.home else Path(os.path.expanduser("~"))

    if args.server_ctx is not None:
        ctx, served, cap = args.server_ctx, None, (
            args.cap if args.cap is not None else cc.INTERACTIVE_CAP)
        source, note = "命令行 --server-ctx", ""
    else:
        ctx, served, cap, source, note = _resolve_ctx(args)
    if ctx is None:
        print(f"{note} → 不同步（不知道目标值就别猜）", file=sys.stderr)
        return 2
    if note:
        print(f"  ! {note}", file=sys.stderr)

    # 按某条链路对齐（--auto / --from-profile）本身就是"把窗口设成它的值"，
    # 两个方向都要走；手工 --exact 也允许。
    exact = args.exact or args.auto or bool(args.from_profile)
    readings = [fn(home, served) for fn in cc.READERS]
    rows = make_plan(readings, ctx, served, apply_under=args.apply_under,
                     exact=exact, cap=cap)
    print(render_plan(rows, ctx, cap, source))
    if exact:
        print("  （--exact：合规但偏小的窗口也会被抬到策略值）")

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
                                   server=args.server, cap=cap)
    print(cc.render(vs, ctx, served, args.server, source))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
