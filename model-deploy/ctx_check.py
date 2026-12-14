#!/usr/bin/env python3
"""上下文窗口漂移检查（**只读**，不改任何配置）。

事实源（唯一）：引擎实际服务的 `max_model_len` —— 从 `GET /v1/models` 读。
策略（可算）：每个 agent 声明的窗口必须满足

    window + output_reserve <= server_ctx

越线 = 请求硬 400（会话直接断），不是"变慢"。所以两个方向的严重性不对称：

    agent 报大  → 危险（400，必须拦）
    agent 报小  → 浪费（提前 compact，只提示）

用法:
    python3 ctx_check.py            # 人读表格
    python3 ctx_check.py --json     # 机器读（CI / 告警）
    python3 ctx_check.py --server http://127.0.0.1:9070

退出码:
    0 = 无危险漂移
    1 = 存在 OVER（越线）或 THIN（余量 <5%）
    2 = 拿不到服务端事实（引擎没起）——此时不下结论，也不假装通过

为什么 agent 不能"自己发现"：Anthropic Messages / OpenAI Chat Completions 都没有
"返回上下文窗口"的字段。`/v1/models` 里的 `max_model_len` 是引擎私有扩展，
四家客户端都不读。所以窗口只能由我们派生并写进各自配置，本脚本负责事后核对。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_OUTPUT = 32768          # 未声明 max_tokens 时的保守预留
THIN_RATIO = 0.95               # window+output 超过服务端的这个比例 ⇒ 余量过薄
UNDER_RATIO = 0.5               # 窗口不到可用预算的一半 ⇒ 浪费
# 交互式会话的窗口上限（策略值，不是服务端能力）。
# 依据：decode 每步 = 22.3 ms + 24.4 ns×L，把窗口顶到 1M 换来的是延迟不是能力
# （docs/coder390-1m-acceptance-2026-10-20.md §5.3）。ctx_sync 用它算 target。
INTERACTIVE_CAP = 262_144
# Claude Code 不认识自定义模型名时会"假设"一个窗口并强制 auto-compact 在其中。
# 这个值不在任何配置里、也不由我们控制，只能按观察记录（2026-10，Claude Code 2.1.303）。
# 覆盖它的唯一办法：settings.json 的 env.CLAUDE_CODE_MAX_CONTEXT_TOKENS。
ASSUMED_UNKNOWN_MODEL_WINDOW = 200_000

PROXY_HINTS = ("15721", "5577")     # 走中间层的端口（15721 LiteLLM / 5577 ccxray）


# ─────────────────────────── 数据结构 ───────────────────────────

@dataclass
class Reading:
    """一个 agent 配置里读到的窗口声明。"""
    agent: str
    label: str
    path: Path
    window: int | None = None
    output: int = DEFAULT_OUTPUT
    model: str | None = None
    base_url: str | None = None
    implicit: bool = False          # 值不是我们写的（如 Claude Code 的假设）
    missing: bool = False           # 文件不存在 / 没有这条链路
    note: str = ""

    def model_mismatch(self, served: str | None) -> bool:
        """配置里的模型名与服务端不符 ⇒ 这条窗口可能描述的是别的模型。"""
        if not served or not self.model:
            return False
        a, b = self.model.lower(), served.lower()
        return a != b and a not in b and b not in a


@dataclass
class Verdict:
    reading: Reading
    status: str                     # OK | THIN | OVER | UNDER | UNKNOWN | MISSING
    detail: str = ""
    extras: list[str] = field(default_factory=list)


# ─────────────────────────── 各 agent 的读取器 ───────────────────────────
# 每个函数只做一件事：把某份配置里的"这条本地链路"读出来。
# 只读已知键，不猜、不写。

def _is_local(url: str | None) -> bool:
    if not url:
        return False
    return ("127.0.0.1" in url) or ("localhost" in url)


def read_opencode(home: Path, served: str | None) -> Reading:
    p = home / ".config/opencode/opencode.json"
    r = Reading("opencode", "OpenCode", p)
    if not p.exists():
        r.missing = True
        return r
    d = json.loads(p.read_text())
    prov = (d.get("provider") or {}).get("local") or {}
    models = prov.get("models") or {}
    r.base_url = (prov.get("options") or {}).get("baseURL")
    if not models:
        r.missing = True
        return r
    key = served if served in models else next(iter(models))
    entry = models[key] or {}
    lim = entry.get("limit") or {}
    r.model = key
    r.window = lim.get("context")
    r.output = lim.get("output") or DEFAULT_OUTPUT
    return r


def _toml(p: Path):
    import tomllib
    with open(p, "rb") as f:
        return tomllib.load(f)


def read_grok(home: Path, served: str | None) -> Reading:
    p = home / ".grok/config.toml"
    r = Reading("grok", "Grok CLI", p)
    if not p.exists():
        r.missing = True
        return r
    d = _toml(p)
    for name, tbl in (d.get("model") or {}).items():
        if not isinstance(tbl, dict):
            continue
        if _is_local(tbl.get("base_url")):
            r.base_url = tbl.get("base_url")
            r.model = tbl.get("model") or name
            r.window = tbl.get("context_window")
            r.output = tbl.get("max_completion_tokens") or DEFAULT_OUTPUT
            return r
    r.missing = True
    return r


def read_jcode(home: Path, served: str | None) -> Reading:
    p = home / ".jcode/config.toml"
    r = Reading("jcode", "jcode", p, output=8192)
    if not p.exists():
        r.missing = True
        return r
    d = _toml(p)
    for name, tbl in (d.get("providers") or {}).items():
        if not isinstance(tbl, dict) or not _is_local(tbl.get("base_url")):
            continue
        r.base_url = tbl.get("base_url")
        entries = tbl.get("models") or []
        pick = next((m for m in entries if m.get("id") == served), None) or \
               (entries[0] if entries else {})
        r.model = pick.get("id")
        r.window = pick.get("context_window")
        r.output = pick.get("max_completion_tokens") or tbl.get("max_completion_tokens") or 8192
        return r
    r.missing = True
    return r


def read_openclaw(home: Path, served: str | None) -> Reading:
    p = home / ".openclaw/openclaw.json"
    r = Reading("openclaw", "OpenClaw", p)
    if not p.exists():
        r.missing = True
        return r
    d = json.loads(p.read_text())
    for _name, prov in ((d.get("models") or {}).get("providers") or {}).items():
        if not _is_local(prov.get("baseUrl")):
            continue
        r.base_url = prov.get("baseUrl")
        entries = prov.get("models") or []
        pick = next((m for m in entries if m.get("id") == served), None) or \
               (entries[0] if entries else {})
        r.model = pick.get("id")
        r.window = pick.get("contextWindow")
        r.output = pick.get("maxTokens") or DEFAULT_OUTPUT
        return r
    r.missing = True
    return r


def read_codex(home: Path, served: str | None) -> Reading:
    p = home / ".codex/config.toml"
    r = Reading("codex", "Codex CLI", p)
    if not p.exists():
        r.missing = True
        return r
    d = _toml(p)
    prov_name = d.get("model_provider")
    prov = (d.get("model_providers") or {}).get(prov_name) or {}
    if not _is_local(prov.get("base_url")):
        r.missing = True
        return r
    r.base_url = prov.get("base_url")
    r.model = d.get("model")
    r.window = d.get("model_context_window")
    r.output = d.get("model_max_output_tokens") or DEFAULT_OUTPUT
    return r


def read_claude_code(home: Path, served: str | None) -> Reading:
    p = home / ".claude/settings.json"
    r = Reading("claude-code", "Claude Code", p)
    if not p.exists():
        r.missing = True
        return r
    d = json.loads(p.read_text())
    env = d.get("env") or {}
    r.base_url = env.get("ANTHROPIC_BASE_URL")
    r.model = d.get("model")
    explicit = env.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS")
    if explicit:
        r.window = int(explicit)
    else:
        # 不在配置里：Claude Code 对不认识的模型名自带假设，并强制 auto-compact。
        r.window = ASSUMED_UNKNOWN_MODEL_WINDOW
        r.implicit = True
        r.note = "隐式：Claude Code 对未知模型的假设值（非本仓库配置）"
    r.output = int(env.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS") or DEFAULT_OUTPUT)
    return r


READERS = [read_opencode, read_grok, read_jcode, read_openclaw, read_codex, read_claude_code]


# ─────────────────────────── 事实源 ───────────────────────────

def fetch_server(server: str, timeout: float = 4.0) -> tuple[int | None, str | None, str]:
    """返回 (max_model_len, served_model_name, error)。"""
    url = server.rstrip("/") + "/v1/models"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        return None, None, f"{type(exc).__name__}: {exc}"
    entries = data.get("data") or []
    if not entries:
        return None, None, "/v1/models 返回空列表"
    # 多条目时优先取带 max_model_len 的那条
    entries = sorted(entries, key=lambda e: e.get("max_model_len") is None)
    e = entries[0]
    if e.get("owned_by") == "basalt":
        return e.get("context_length"), e.get("id"), ""
    return e.get("max_model_len"), e.get("id"), ""


# ─────────────────────────── 判定 ───────────────────────────

def _usable(ctx: int, output: int, cap: int = INTERACTIVE_CAP) -> int:
    """交互式会话真正可用的预算：服务端能力与策略上限取小。

    cap 默认是全局策略值；profile 想放宽/收紧时由 YAML 的 agent_ctx_cap 给
    （见 ctx_profiles.py —— 事实源只有一份）。
    """
    return max(1, min(ctx - output, cap))


def verdicts(readings: list[Reading], ctx: int | None, served: str | None,
             cap: int = INTERACTIVE_CAP) -> list[Verdict]:
    out: list[Verdict] = []
    for r in readings:
        v = Verdict(r, "UNKNOWN")
        if r.missing:
            v.status = "MISSING"
            v.detail = "没有这条本地链路（或文件不存在）"
            out.append(v)
            continue
        if r.window is None:
            v.detail = "配置里没有窗口键"
            out.append(v)
            continue

        # 旁注（不影响判定）
        if r.model_mismatch(served):
            v.extras.append(f"模型名 {r.model} ≠ 服务端 {served}")
        if r.base_url and _is_local(r.base_url) and not any(h in r.base_url for h in PROXY_HINTS):
            v.extras.append("直连引擎，绕过中间层")
        if r.implicit:
            v.extras.append(r.note)

        if ctx is None:
            v.status = "UNKNOWN"
            v.detail = "服务端事实未知，无法核对"
            out.append(v)
            continue

        need = r.window + r.output
        if need > ctx:
            v.status = "OVER"
            v.detail = f"超 {need - ctx:,} token（服务端 {ctx:,}）"
        elif need > ctx * THIN_RATIO:
            v.status = "THIN"
            v.detail = f"余量仅 {ctx - need:,} token（<{(1 - THIN_RATIO) * 100:.0f}%）"
        elif r.window < UNDER_RATIO * _usable(ctx, r.output, cap):
            v.status = "UNDER"
            v.detail = (f"只用了 {r.window / _usable(ctx, r.output, cap) * 100:.0f}% 的可用预算"
                        f"（<50% 视为浪费，非危险）")
        else:
            v.status = "OK"
            v.detail = f"余量 {ctx - need:,} token"
        out.append(v)
    return out


ICON = {"OK": "✓", "THIN": "!", "OVER": "✗", "UNDER": "·", "UNKNOWN": "?", "MISSING": "-"}


def render(vs: list[Verdict], ctx: int | None, served: str | None, server: str,
           source: str | None = None) -> str:
    lines = []
    src = f"{ctx:,}" if ctx is not None else "未知（引擎未响应）"
    lines.append(f"== 上下文窗口核对 ==")
    origin = source or f"{server}/v1/models"
    lines.append(f"  事实源: {origin} → max_model_len = {src}"
                 + (f"  (served: {served})" if served else ""))
    lines.append("")
    lines.append(f"  {'':2}{'agent':12}{'窗口':>10}{'+输出':>9}{'合计':>11}  {'状态':8}说明")
    for v in vs:
        r = v.reading
        if v.status == "MISSING":
            lines.append(f"  {'-':2}{r.agent:12}{'—':>10}{'—':>9}{'—':>11}  {'MISSING':8}—")
            continue
        w = ("~" + format(r.window, ",")) if (r.window is not None and r.implicit) \
            else (format(r.window, ",") if r.window is not None else "—")
        need = f"{r.window + r.output:,}" if r.window is not None else "—"
        lines.append(f"  {ICON.get(v.status, '?'):2}{r.agent:12}{w:>10}{r.output:>9,}{need:>11}  "
                     f"{v.status:8}{v.detail}")
        for e in v.extras:
            lines.append(f"  {'':2}{'':12}{'':>10}{'':>9}{'':>11}  {'':8}↳ {e}")
    bad = [v for v in vs if v.status in ("OVER", "THIN")]
    lines.append("")
    if ctx is None:
        lines.append("  结论: 拿不到服务端事实（引擎没起？）→ 不下结论（exit 2）")
    elif bad:
        lines.append(f"  结论: {len(bad)} 条需要修 —— "
                     + ", ".join(f"{v.reading.agent}={v.status}" for v in bad))
    else:
        lines.append("  结论: 无越线、无薄余量 ✓")
    return "\n".join(lines)


# ─────────────────────────── 入口 ───────────────────────────

def check(home: Path | None = None, server: str = "http://127.0.0.1:9070",
          server_ctx: int | None = None, served: str | None = None,
          readers=None, cap: int = INTERACTIVE_CAP
          ) -> tuple[list[Verdict], int | None, str | None, str]:
    home = home or Path(os.path.expanduser("~"))
    if server_ctx is None:
        server_ctx, served_auto, err = fetch_server(server)
        served = served or served_auto
    else:
        err = ""
    readings = [(fn(home, served)) for fn in (readers or READERS)]
    return verdicts(readings, server_ctx, served, cap=cap), server_ctx, served, err


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="上下文窗口漂移检查（只读）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--server", default=os.environ.get("CTX_SERVER", "http://127.0.0.1:9070"))
    ap.add_argument("--server-ctx", type=int, default=None,
                    help="跳过探测，直接用这个服务端窗口做比较（离线核对用）")
    ap.add_argument("--from-profile", default=None, metavar="ID",
                    help="按 profile YAML 声明的窗口核对（引擎没起也能用）")
    ap.add_argument("--cap", type=int, default=None,
                    help="覆盖 agent 侧策略上限（默认取 profile 的 agent_ctx_cap）")
    ap.add_argument("--home", default=None, help="覆盖 $HOME（测试用）")
    args = ap.parse_args(argv)

    ctx, cap, drift = args.server_ctx, args.cap, ""
    live_served = None
    source = None
    if ctx is None and (args.from_profile or args.cap is not None):
        import ctx_profiles as cp
        try:
            ctx, live_served, cap, _src, drift = cp.resolve(
                profile_id=args.from_profile, server=args.server,
                cap_override=args.cap)
        except KeyError as exc:
            print(f"ERROR: {exc.args[0]}", file=sys.stderr)
            return 2
        if ctx is None:
            print(f"ERROR: {drift}", file=sys.stderr)
            return 2
        source = _src

    vs, ctx, served, err = check(
        home=Path(args.home) if args.home else None,
        server=args.server,
        server_ctx=ctx,
        served=live_served,
        cap=cap if cap is not None else INTERACTIVE_CAP,
    )
    if drift:
        print(f"  ! {drift}")

    if args.json:
        print(json.dumps({
            "server": args.server,
            "server_ctx": ctx,
            "served_model": served,
            "probe_error": err or None,
            "agents": [{
                "agent": v.reading.agent,
                "path": str(v.reading.path),
                "window": v.reading.window,
                "output_reserve": v.reading.output,
                "total": (v.reading.window + v.reading.output) if v.reading.window else None,
                "status": v.status,
                "detail": v.detail,
                "notes": v.extras,
                "implicit": v.reading.implicit,
            } for v in vs],
        }, ensure_ascii=False, indent=1))
    else:
        print(render(vs, ctx, served, args.server, source))
        if err:
            print(f"  (探测失败: {err})")

    if ctx is None:
        return 2
    return 1 if any(v.status in ("OVER", "THIN") for v in vs) else 0


if __name__ == "__main__":
    sys.exit(main())
