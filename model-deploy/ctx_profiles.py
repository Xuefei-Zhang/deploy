#!/usr/bin/env python3
"""profile → agent 窗口：把 `model-deploy/models/*.yaml` 当成唯一事实源来读。

为什么需要这一层：`ctx_check` / `ctx_sync` 的默认事实源是**活着的引擎**
（`GET /v1/models`）。但用户真正关心的问题是"我切到哪条链路时，agent 会被改成
什么"——这个答案必须在**启动之前**就存在，所以它只能写在 profile YAML 里。

这里读两样东西，性质不同，别混：

    server_ctx     引擎的实际窗口（能力）。各引擎键名不同，见 SERVER_CTX。
    agent_ctx_cap  agent 侧的窗口上限（策略）。可省略，省略即 INTERACTIVE_CAP。

分开的理由：改"能力"要重新部署模型；改"策略"只影响 agent 的配置文件。
放在同一个 YAML 里，是为了"一处声明、两处执行"，而不是让两边各记一份。
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import ctx_check as cc

DEFAULT_MODELS_DIR = Path(__file__).resolve().parent / "models"

# 引擎 → (YAML 段名, 键名)。这四个引擎把窗口藏在不同地方，没有统一名字。
SERVER_CTX = {
    "vllm": ("vllm", "max_model_len"),
    "sglang": ("sglang", "context_length"),
    "llama-server": ("llama_server", "ctx_size"),
    "freetoken": ("freetoken", "max_seq_len_override"),
    "basalt": ("basalt", "max-context"),
}


@dataclass
class Profile:
    id: str
    path: Path
    engine: str
    port: int = 9070
    server_ctx: int | None = None
    agent_cap: int = cc.INTERACTIVE_CAP
    cap_source: str = "default"        # "yaml" | "default"
    served: str | None = None
    pgrep: str | None = None

    @property
    def server_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _load_yaml(path: Path) -> dict:
    import yaml
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _server_ctx(doc: dict, engine: str) -> int | None:
    where = SERVER_CTX.get(engine)
    if not where:
        return None
    section, key = where
    value = (doc.get(section) or {}).get(key)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def parse_profile(path: Path) -> Profile:
    doc = _load_yaml(path)
    engine = (doc.get("engine") or {}).get("type") or "?"
    cap = doc.get("agent_ctx_cap")
    return Profile(
        id=doc.get("id") or path.stem,
        path=path,
        engine=engine,
        port=int((doc.get("network") or {}).get("port", 9070)),
        server_ctx=_server_ctx(doc, engine),
        agent_cap=int(cap) if cap is not None else cc.INTERACTIVE_CAP,
        cap_source="yaml" if cap is not None else "default",
        served=(doc.get("model") or {}).get("served_name"),
        pgrep=(doc.get("model") or {}).get("pgrep_pattern"),
    )


def load_profiles(models_dir: Path | None = None) -> dict[str, Profile]:
    d = Path(models_dir) if models_dir else DEFAULT_MODELS_DIR
    out: dict[str, Profile] = {}
    for path in sorted(d.glob("*.yaml")):
        p = parse_profile(path)
        out[p.id] = p
    return out


def get_profile(profile_id: str, models_dir: Path | None = None) -> Profile:
    profiles = load_profiles(models_dir)
    if profile_id not in profiles:
        known = ", ".join(sorted(profiles))
        raise KeyError(f"未知 profile '{profile_id}'（可选: {known}）")
    return profiles[profile_id]


# ─────────────────────── 谁在跑（拿它的策略上限）───────────────────────

def _pgrep(pattern: str) -> bool:
    """`pgrep -f` 与 deploy CLI 用的是同一套语义（ERE，匹配整条 cmdline）。"""
    try:
        r = subprocess.run(["pgrep", "-f", pattern],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and bool(r.stdout.strip())


def detect_running(profiles: dict[str, Profile], runner=_pgrep) -> tuple[Profile | None, str]:
    """返回 (正在跑的 profile, 说明)。多条命中 ⇒ 不猜。"""
    hits = [p for p in profiles.values() if p.pgrep and runner(p.pgrep)]
    if len(hits) == 1:
        return hits[0], ""
    if not hits:
        return None, "没有 profile 在跑（按默认端口/默认策略处理）"
    return None, "多条 profile 同时命中 pgrep，无法判定（" + \
                 ", ".join(p.id for p in hits) + "）"


# ─────────────────── 决议：窗口从哪来（三个调用方共用）───────────────────

def resolve(profile_id: str | None = None, auto: bool = False,
            models_dir: Path | None = None,
            server: str = "http://127.0.0.1:9070",
            cap_override: int | None = None,
            fetch=None, runner=_pgrep
            ) -> tuple[int | None, str | None, int, str, str]:
    """返回 (server_ctx, served, cap, 来源说明, 提示)。

    取实测（`GET /v1/models`）的前提是**这条链路此刻真的在跑**：

        --auto                 在跑的那条（pgrep 判定）
        --from-profile <id>    只有 <id> 自己在跑才取实测；否则纯读 YAML

    这条规则是为了"预览别的链路"：现在跑着 A、想算 B，如果也让 B 的实测去
    override，拿到的其实是 A 的窗口 —— 那正是最危险的那种错（看起来有数）。
    """
    if fetch is None:
        fetch = cc.fetch_server
    profiles = load_profiles(models_dir)
    note, prof, probe = "", None, False

    if profile_id:
        if profile_id not in profiles:
            raise KeyError(f"未知 profile '{profile_id}'"
                           f"（可选: {', '.join(sorted(profiles))}）")
        prof = profiles[profile_id]
        running, _ = detect_running(profiles, runner)
        probe = running is not None and running.id == prof.id
        if not probe:
            note = f"{prof.id} 当前没在跑 → 按 YAML 声明算"
    elif auto:
        prof, note = detect_running(profiles, runner)
        probe = True

    url = prof.server_url if prof else server
    live = live_served = None
    if probe:
        live, live_served, _err = fetch(url)

    cap = cap_override if cap_override is not None else (
        prof.agent_cap if prof else cc.INTERACTIVE_CAP)

    if live is not None:
        if prof and prof.server_ctx and prof.server_ctx != live:
            note = (f"DRIFT: {prof.id} 的 YAML 声明 {prof.server_ctx:,}，"
                    f"引擎实际服务 {live:,}（以实际为准）")
        return live, live_served, cap, f"实测 {url}", note

    if prof and prof.server_ctx:
        return prof.server_ctx, prof.served, cap, f"{prof.id} 的 YAML", note

    missing = "读不到服务端事实（引擎没起、且没有 YAML 声明）"
    return None, None, cap, "", missing + (f"；{note}" if note else "")
