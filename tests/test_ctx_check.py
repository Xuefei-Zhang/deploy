#!/usr/bin/env python3
"""`ctx_check.py` 的回归网。

被测的核心不是"能不能读文件"，而是三条判定线：
    OVER  = window + output > 服务端 ctx      → 硬 400，必须拦
    THIN  = 余量 < 5%                          → 薄，要提示
    UNDER = 窗口 < 可用预算的一半              → 浪费（1M 上线了 agent 还留在 200K）

以及一个产品性要求：**拿不到服务端事实时不许假装通过**（exit 2）。
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SPEC = Path(__file__).resolve().parents[1] / "model-deploy" / "ctx_check.py"
spec = importlib.util.spec_from_file_location("ctx_check", SPEC)
cc = importlib.util.module_from_spec(spec)
sys.modules["ctx_check"] = cc          # dataclass 需要 cls.__module__ 可查
spec.loader.exec_module(cc)

SERVED = "Qwen3.6-27B-FP8"


# ─────────────────────────── 构造假 HOME ───────────────────────────

def write(home: Path, rel: str, content: str):
    p = home / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)


def all_agents(home: Path, *, window=200_000, output=32_768, model=SERVED,
               proxy="http://127.0.0.1:15721/v1"):
    """六份配置全写一遍，默认彼此一致（200K + 32K）。"""
    write(home, ".config/opencode/opencode.json", json.dumps({
        "provider": {"local": {
            "options": {"baseURL": proxy},
            "models": {model: {"limit": {"context": window, "output": output}}},
        }}}))
    write(home, ".grok/config.toml", f'''
[model.qwen-local]
model = "{model}"
base_url = "{proxy}"
context_window = {window}
max_completion_tokens = {output}
''')
    write(home, ".jcode/config.toml", f'''
[providers.openai-compatible]
base_url = "{proxy}"

[[providers.openai-compatible.models]]
id = "{model}"
context_window = {window}
''')
    write(home, ".openclaw/openclaw.json", json.dumps({
        "models": {"providers": {"vllm": {
            "baseUrl": proxy,
            "api": "openai-completions",
            "models": [{"id": model, "contextWindow": window, "maxTokens": output}],
        }}}}))
    write(home, ".codex/config.toml", f'''
model_provider = "local-vllm"
model = "{model}"
model_context_window = {window}

[model_providers.local-vllm]
base_url = "{proxy}"
''')
    write(home, ".claude/settings.json", json.dumps({
        "model": model,
        "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:5577",
                "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(window)},
    }))


def run(home: Path, ctx=262_144, served=SERVED):
    vs, sctx, sv, _err = cc.check(home=home, server_ctx=ctx, served=served,
                                  server="http://127.0.0.1:9070")
    return {v.reading.agent: v for v in vs}


# ─────────────────────────── 判定线 ───────────────────────────

class TestVerdictLines:

    def test_baseline_all_ok(self, tmp_path):
        all_agents(tmp_path)
        vs = run(tmp_path)
        assert {k: v.status for k, v in vs.items()} == {k: "OK" for k in vs}
        assert all("余量" in v.detail for v in vs.values())

    def test_over_claim_is_flagged(self, tmp_path):
        """1M 残留 ×262K 服务端 —— 2026-10-20 codex 的真实状态。"""
        all_agents(tmp_path, window=1_048_576)
        vs = run(tmp_path)
        assert vs["codex"].status == "OVER"
        assert "超 819,200" in vs["codex"].detail

    def test_thin_margin_is_flagged_not_ok(self, tmp_path):
        # 262144 的 95% = 249,036；220,000+32,768=252,768 落在 (95%, 100%]
        all_agents(tmp_path, window=220_000)
        vs = run(tmp_path)
        assert vs["grok"].status == "THIN"

    def test_exactly_at_ceiling_is_thin_not_over(self, tmp_path):
        # window+output == ctx 恰好装得下，但余量为 0 ⇒ THIN
        all_agents(tmp_path, window=262_144 - 32_768)
        vs = run(tmp_path)
        assert vs["codex"].status == "THIN"

    def test_200k_on_1m_server_is_ok_not_under(self, tmp_path):
        """1M 服务端 + 200K agent 不再判浪费：可用预算被 INTERACTIVE_CAP 截到 256K。

        这是策略决定（decode 延迟随上下文线性上涨），不是漏配 —— 判 UNDER 会
        制造假警报，把人推回去把窗口顶到 1M。
        """
        all_agents(tmp_path, window=200_000)
        vs = run(tmp_path, ctx=1_048_576)
        assert vs["grok"].status == "OK"

    def test_under_use_on_big_server(self, tmp_path):
        """真的用得太少才判 UNDER：可用预算 256K 的一半 = 128K。"""
        all_agents(tmp_path, window=100_000)
        vs = run(tmp_path, ctx=1_048_576)
        assert vs["grok"].status == "UNDER"
        assert "38%" in vs["grok"].detail


# ─────────────────────────── 各读取器 ───────────────────────────

class TestReaders:

    def test_jcode_output_defaults_to_8192(self, tmp_path):
        all_agents(tmp_path)
        vs = run(tmp_path)
        assert vs["jcode"].reading.output == 8192

    def test_jcode_direct_endpoint_noted(self, tmp_path):
        all_agents(tmp_path, proxy="http://localhost:9070/v1")
        vs = run(tmp_path)
        assert any("绕过中间层" in e for e in vs["jcode"].extras)

    def test_claude_code_implicit_window(self, tmp_path):
        """没设 CLAUDE_CODE_MAX_CONTEXT_TOKENS ⇒ 用它的假设值，并标 implicit。"""
        all_agents(tmp_path)
        write(tmp_path, ".claude/settings.json", json.dumps({
            "model": SERVED, "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:5577"},
        }))
        vs = run(tmp_path)
        r = vs["claude-code"].reading
        assert r.implicit is True
        assert r.window == cc.ASSUMED_UNKNOWN_MODEL_WINDOW

    def test_claude_code_explicit_overrides(self, tmp_path):
        all_agents(tmp_path)
        write(tmp_path, ".claude/settings.json", json.dumps({
            "model": SERVED, "env": {"CLAUDE_CODE_MAX_CONTEXT_TOKENS": "1000000"},
        }))
        vs = run(tmp_path)
        assert vs["claude-code"].reading.window == 1_000_000
        assert vs["claude-code"].reading.implicit is False

    def test_missing_file_is_missing_not_crash(self, tmp_path):
        write(tmp_path, ".grok/config.toml", '''
[model.qwen-local]
model = "Qwen3.6-27B-FP8"
base_url = "http://127.0.0.1:15721/v1"
context_window = 200000
''')
        vs = run(tmp_path)
        assert vs["grok"].status == "OK"
        assert vs["opencode"].status == "MISSING"
        assert vs["codex"].status == "MISSING"

    def test_model_name_mismatch_noted(self, tmp_path):
        all_agents(tmp_path, model="some-other-model")
        vs = run(tmp_path)
        assert any("≠ 服务端" in e for e in vs["grok"].extras)


# ─────────────────────────── 入口 / 退出码 ───────────────────────────

class TestMain:

    def test_json_shape(self, tmp_path, capsys):
        all_agents(tmp_path)
        rc = cc.main(["--json", "--home", str(tmp_path), "--server-ctx", "262144"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["server_ctx"] == 262144
        assert {a["agent"] for a in out["agents"]} >= {"opencode", "grok", "codex"}
        assert all("status" in a and "window" in a for a in out["agents"])

    def test_exit_1_on_over(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        assert cc.main(["--home", str(tmp_path), "--server-ctx", "262144"]) == 1

    def test_exit_0_when_clean(self, tmp_path):
        all_agents(tmp_path)
        assert cc.main(["--home", str(tmp_path), "--server-ctx", "262144"]) == 0

    def test_exit_2_when_server_unknown(self, tmp_path):
        """引擎没起 ⇒ 不下结论，也不许假装通过。"""
        all_agents(tmp_path)
        rc = cc.main(["--home", str(tmp_path), "--server", "http://127.0.0.1:1"])
        assert rc == 2

    def test_server_unknown_marks_unknown_not_ok(self, tmp_path):
        all_agents(tmp_path)
        vs, ctx, _sv, err = cc.check(home=tmp_path, server="http://127.0.0.1:1")
        assert ctx is None and err
        assert all(v.status == "UNKNOWN" for v in vs)

    def test_render_marks_implicit_with_tilde(self, tmp_path):
        all_agents(tmp_path)
        write(tmp_path, ".claude/settings.json", json.dumps({"model": SERVED, "env": {}}))
        vs, ctx, sv, _ = cc.check(home=tmp_path, server_ctx=262144, served=SERVED)
        text = cc.render(vs, ctx, sv, "http://127.0.0.1:9070")
        assert "~200,000" in text
