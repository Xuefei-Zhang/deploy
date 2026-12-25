#!/usr/bin/env python3
"""`ctx_sync.py` 的回归网。

同步的危险不在"算错目标值"，而在**写坏别人的配置文件**。所以这里的重点：

  1. 只修越界的，不擅自抬高已经合规的值
  2. 默认只出计划，不写
  3. 外科式编辑：注释/其他键原样保留，只有目标叶子变
  4. 验证失败必须回滚（且留下备份）
"""
import json
import sys
from pathlib import Path

import pytest

MODEL_DEPLOY = Path(__file__).resolve().parents[1] / "model-deploy"
if str(MODEL_DEPLOY) not in sys.path:
    sys.path.insert(0, str(MODEL_DEPLOY))

import ctx_check as cc          # noqa: E402
import ctx_sync as cs           # noqa: E402

SERVED = "Qwen3.6-27B-FP8"
CTX = 262_144


def write(home: Path, rel: str, content: str) -> Path:
    p = home / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return p


def all_agents(home: Path, *, window=200_000, output=32_768, model=SERVED,
               proxy="http://127.0.0.1:15721/v1"):
    write(home, ".config/opencode/opencode.json", json.dumps({
        "provider": {"local": {
            "options": {"baseURL": proxy},
            "models": {model: {"limit": {"context": window, "output": output}}},
        }}}, indent=2))
    write(home, ".grok/config.toml", f'''
# 窗口 = 200000 的理由（注释必须活下来）
[model.qwen-local]
model = "{model}"
base_url = "{proxy}"
context_window = {window}
max_completion_tokens = {output}

[model.remote]
model = "gpt-5"
base_url = "https://api.example.com/v1"
context_window = 400000
''')
    write(home, ".jcode/config.toml", f'''
[providers.openai-compatible]
base_url = "{proxy}"

[[providers.openai-compatible.models]]
id = "{model}"
context_window = {window}

[[providers.openai-compatible.models]]
id = "other-model"
context_window = 999999
''')
    write(home, ".openclaw/openclaw.json", json.dumps({
        "models": {"providers": {"vllm": {
            "baseUrl": proxy,
            "api": "openai-completions",
            "models": [
                {"id": model, "contextWindow": window, "maxTokens": output},
                {"id": "claude-opus-4-8", "contextWindow": 200000, "maxTokens": 8192},
            ],
        }}}}, indent=2))
    write(home, ".codex/config.toml", f'''
# 1M 那次实验的残留
model_provider = "local-vllm"
model = "{model}"
model_context_window = {window}

[model_providers.local-vllm]
base_url = "{proxy}"
''')
    write(home, ".claude/settings.json", json.dumps({
        "model": model,
        "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:5577"},
    }, indent=2))


def plan(home: Path, ctx=CTX, apply_under=False):
    readings = [fn(home, SERVED) for fn in cc.READERS]
    return {row["verdict"].reading.agent: row
            for row in cs.make_plan(readings, ctx, SERVED, apply_under)}


def codex_window(home: Path) -> int:
    return cc.read_codex(home, SERVED).window


# ─────────────────────────── 策略 ───────────────────────────

class TestTargetWindow:

    def test_matches_existing_choice_on_production(self):
        # 262144 − 32768(输出) − 32768(余量) = 196608
        assert cs.target_window(262_144, 32_768) == 196_608

    def test_capped_on_1m_server(self):
        assert cs.target_window(1_048_576, 32_768) == cc.INTERACTIVE_CAP

    def test_smaller_output_reserve_gives_bigger_window(self):
        assert cs.target_window(262_144, 8_192) == 221_184

    def test_impossible_budget_returns_none(self):
        assert cs.target_window(65_536, 32_768) is None


# ─────────────────────────── 计划 ───────────────────────────

class TestPlan:

    def test_only_over_is_clamped(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        rows = plan(tmp_path)
        assert rows["codex"]["action"] == "CLAMP"
        # 其余 5 条也越界了（1M > 262K），所以都是 CLAMP，不是 KEEP
        assert all(r["action"] == "CLAMP" for k, r in rows.items()
                   if k not in ("claude-code",))

    def test_ok_values_are_kept_not_raised(self, tmp_path):
        all_agents(tmp_path, window=200_000)
        rows = plan(tmp_path)
        assert rows["grok"]["action"] == "KEEP"
        assert rows["grok"]["target"] == 196_608      # 目标低于现值也不自动降

    def test_under_only_raised_with_flag(self, tmp_path):
        all_agents(tmp_path, window=100_000)
        assert plan(tmp_path, ctx=1_048_576)["grok"]["action"] == "KEEP"
        assert plan(tmp_path, ctx=1_048_576, apply_under=True)["grok"]["action"] == "RAISE"

    def test_claude_code_implicit_value_is_ok_on_262k(self, tmp_path):
        # 隐式假设 200K（不在任何配置里），262K 链路上 200K+32K = 232K < 262K ⇒ 合规，
        # 保守同步不该去动它（动了等于替用户改了 Claude Code 的 compact 点）
        all_agents(tmp_path, window=3_000_000)
        assert plan(tmp_path)["claude-code"]["action"] == "KEEP"


# ─────────────────────────── 写 ───────────────────────────

class TestApply:

    def test_dry_run_does_not_touch_files(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        before = (tmp_path / ".codex/config.toml").read_text()
        cs.main(["--home", str(tmp_path), "--server-ctx", str(CTX)])
        assert (tmp_path / ".codex/config.toml").read_text() == before

    def test_yes_writes_target_and_creates_backup(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        rc = cs.main(["--home", str(tmp_path), "--server-ctx", str(CTX), "--yes"])
        assert rc == 0
        assert codex_window(tmp_path) == 196_608
        backups = list((tmp_path / ".codex").glob("config.toml.bak-ctx-*"))
        assert len(backups) == 1
        assert "model_context_window = 1048576" in backups[0].read_text()

    def test_comment_survives(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        cs.main(["--home", str(tmp_path), "--server-ctx", str(CTX), "--yes"])
        text = (tmp_path / ".codex/config.toml").read_text()
        assert "# 1M 那次实验的残留" in text

    def test_only_target_leaf_changes(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        codex = tmp_path / ".codex/config.toml"
        before = codex.read_text().replace("1048576", "196608")
        cs.main(["--home", str(tmp_path), "--server-ctx", str(CTX), "--yes"])
        assert codex.read_text() == before       # 字节级：只换了那个数字

    def test_grok_only_local_table(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        cs.main(["--home", str(tmp_path), "--server-ctx", str(CTX), "--yes"])
        text = (tmp_path / ".grok/config.toml").read_text()
        assert "400000" in text                   # 远端那张表没被碰
        data = cc._toml(tmp_path / ".grok/config.toml")
        assert data["model"]["qwen-local"]["context_window"] == 196_608
        assert data["model"]["qwen-local"]["max_completion_tokens"] == 32_768

    def test_jcode_only_matching_block(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        cs.main(["--home", str(tmp_path), "--server-ctx", str(CTX), "--yes"])
        data = cc._toml(tmp_path / ".jcode/config.toml")
        models = data["providers"]["openai-compatible"]["models"]
        assert models[0]["context_window"] == 221_184      # 输出预留 8192
        assert models[1]["context_window"] == 999_999      # 别的模型不动

    def test_openclaw_only_qwen_entry(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        cs.main(["--home", str(tmp_path), "--server-ctx", str(CTX), "--yes"])
        d = json.loads((tmp_path / ".openclaw/openclaw.json").read_text())
        models = d["models"]["providers"]["vllm"]["models"]
        assert models[0]["contextWindow"] == 196_608   # maxTokens 32768
        assert models[1]["contextWindow"] == 200_000

    def test_idempotent(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        cs.main(["--home", str(tmp_path), "--server-ctx", str(CTX), "--yes"])
        rc = cs.main(["--home", str(tmp_path), "--server-ctx", str(CTX), "--yes"])
        assert rc == 0
        assert not [r for r in plan(tmp_path).values()
                    if r["action"] in ("CLAMP", "RAISE")]
        assert len(list((tmp_path / ".codex").glob("config.toml.bak-ctx-*"))) == 1

    def test_verification_failure_rolls_back(self, tmp_path, monkeypatch):
        """写入后读回的值不对 ⇒ 必须回滚成原文，而不是留在半改状态。"""
        all_agents(tmp_path, window=1_048_576)
        codex = tmp_path / ".codex/config.toml"
        before = codex.read_text()

        def lying_reader(home, served):
            r = cc.read_codex(home, served)
            r.window = 42                    # 假装写进去的是错值
            return r

        writer = cs.WRITERS["codex"][0]
        monkeypatch.setitem(cs.WRITERS, "codex", (writer, lying_reader))
        with pytest.raises(ValueError):
            cs.apply_one(plan(tmp_path)["codex"], tmp_path)
        assert codex.read_text() == before

    def test_unknown_server_refuses_to_sync(self, tmp_path):
        all_agents(tmp_path, window=1_048_576)
        rc = cs.main(["--home", str(tmp_path), "--server", "http://127.0.0.1:1",
                      "--yes"])
        assert rc == 2
        assert codex_window(tmp_path) == 1_048_576       # 没动


# ─────────────────────── 切换链路：两个方向都对齐 ───────────────────────

class TestExactMode:
    """`--exact` 的语义：窗口 = target，不论现在是偏大还是偏小。

    "切到哪条链路就用哪条链路的窗口"是状态同步，不是单向告警 —— 所以
    从 131K 链路切回 262K 链路时必须抬回来，否则会一直卡在小窗口上。
    """

    def test_under_is_raised(self, tmp_path):
        all_agents(tmp_path, window=100_000)
        rows = {k: v for k, v in
                ((r["verdict"].reading.agent, r)
                 for r in cs.make_plan([fn(tmp_path, SERVED) for fn in cc.READERS],
                                       CTX, SERVED, exact=True))}
        assert rows["grok"]["action"] == "RAISE"
        assert rows["grok"]["target"] == 196_608

    def test_already_equal_is_keep(self, tmp_path):
        # 输出预留不同 ⇒ 目标值不同：32768 的到 196608，jcode 8192 的到 221184
        all_agents(tmp_path, window=196_608)
        rows = {r["verdict"].reading.agent: r
                for r in cs.make_plan([fn(tmp_path, SERVED) for fn in cc.READERS],
                                      CTX, SERVED, exact=True)}
        assert rows["grok"]["action"] == "KEEP"
        assert rows["jcode"]["action"] == "RAISE"
        assert rows["jcode"]["target"] == 221_184

    def test_smaller_chain_lowers(self, tmp_path):
        # qwopus 那条链是 200K：200000−32768−32768 = 134144 → 131072
        all_agents(tmp_path, window=196_608)
        rows = {r["verdict"].reading.agent: r
                for r in cs.make_plan([fn(tmp_path, SERVED) for fn in cc.READERS],
                                      200_000, SERVED, exact=True)}
        assert rows["grok"]["action"] == "CLAMP"
        assert rows["grok"]["target"] == 131_072


class TestCap:
    """策略上限来自 profile YAML 的 agent_ctx_cap。"""

    def test_cap_lowers_target_on_1m_chain(self):
        assert cs.target_window(1_048_576, 32_768) == cc.INTERACTIVE_CAP
        assert cs.target_window(1_048_576, 32_768, cap=131_072) == 131_072

    def test_cap_can_raise_target(self):
        assert cs.target_window(262_144, 8_192, cap=10_000_000) == 221_184

    def test_cap_still_bounded_by_server(self, tmp_path):
        all_agents(tmp_path, window=196_608)
        rows = {r["verdict"].reading.agent: r
                for r in cs.make_plan([fn(tmp_path, SERVED) for fn in cc.READERS],
                                      262_144, SERVED, exact=True, cap=10_000_000)}
        assert rows["grok"]["target"] == 196_608      # 262144−32768−32768 才是硬顶


# ─────────────────────── 按 profile 对齐（离线）───────────────────────

def fake_models_dir(tmp_path: Path, ctx: int, cap: int | None = None) -> Path:
    d = tmp_path / "models"
    d.mkdir(parents=True, exist_ok=True)
    extra = f"agent_ctx_cap: {cap}\n" if cap else ""
    (d / "test-chain.yaml").write_text(
        "id: test-chain\nengine:\n  type: sglang\n"
        f"sglang:\n  context_length: {ctx}\n{extra}")
    return d


class TestFromProfile:

    def test_yaml_is_the_source_when_engine_is_down(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cc, "fetch_server", lambda *a, **k: (None, None, "down"))
        all_agents(tmp_path, window=196_608)
        rc = cs.main(["--home", str(tmp_path), "--yes",
                      "--from-profile", "test-chain",
                      "--models-dir", str(fake_models_dir(tmp_path, 200_000))])
        assert rc == 0
        assert codex_window(tmp_path) == 131_072

    def test_live_engine_is_ignored_for_a_profile_that_is_not_running(self, tmp_path, monkeypatch):
        """预览别的链路时绝不能拿"当前在跑的引擎"的窗口去算 —— 那是假数据。"""
        calls = []
        monkeypatch.setattr(cc, "fetch_server",
                            lambda *a, **k: calls.append(a) or (262_144, SERVED, ""))
        all_agents(tmp_path, window=196_608)
        cs.main(["--home", str(tmp_path), "--yes", "--from-profile", "test-chain",
                 "--models-dir", str(fake_models_dir(tmp_path, 1_048_576))])
        assert calls == []                       # 没探测，纯按 YAML
        assert codex_window(tmp_path) == 262_144  # 1M 链路 → 被 cap 截到 256K

    def test_live_engine_wins_when_that_profile_is_running(self, tmp_path, monkeypatch):
        """真的跑着的就是这条 profile 时，以实测为准（声明写错骗不过同步）。"""
        d = fake_models_dir(tmp_path, 1_048_576)
        import ctx_profiles as cp2
        monkeypatch.setattr(cp2, "detect_running",
                            lambda profiles, runner=None: (profiles["test-chain"], ""))
        monkeypatch.setattr(cc, "fetch_server", lambda *a, **k: (262_144, SERVED, ""))
        all_agents(tmp_path, window=1_048_576)
        cs.main(["--home", str(tmp_path), "--yes", "--from-profile", "test-chain",
                 "--models-dir", str(d)])
        assert codex_window(tmp_path) == 196_608

    def test_cap_from_profile_yaml_is_applied(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cc, "fetch_server", lambda *a, **k: (None, None, "down"))
        all_agents(tmp_path, window=196_608)
        cs.main(["--home", str(tmp_path), "--yes", "--from-profile", "test-chain",
                 "--models-dir", str(fake_models_dir(tmp_path, 1_048_576, cap=131_072))])
        assert codex_window(tmp_path) == 131_072

    def test_unknown_profile_exits_2(self, tmp_path):
        all_agents(tmp_path, window=196_608)
        rc = cs.main(["--home", str(tmp_path), "--yes", "--from-profile", "nope",
                      "--models-dir", str(fake_models_dir(tmp_path, 262_144))])
        assert rc == 2


# ─────────────────────── Claude Code 的窗口开关 ───────────────────────

class TestClaudeCode:
    """Claude Code 不读我们的配置，只认 settings.json 里的 env 覆盖。"""

    def test_writes_env_key_when_missing(self, tmp_path):
        all_agents(tmp_path, window=196_608)
        p = tmp_path / ".claude/settings.json"
        assert "CLAUDE_CODE_MAX_CONTEXT_TOKENS" not in p.read_text()
        cs.main(["--home", str(tmp_path), "--server-ctx", str(200_000), "--yes"])
        data = json.loads(p.read_text())
        assert data["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "131072"
        assert data["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:5577"

    def test_roundtrip_reader_sees_it(self, tmp_path):
        all_agents(tmp_path, window=196_608)
        cs.main(["--home", str(tmp_path), "--server-ctx", str(200_000), "--yes"])
        r = cc.read_claude_code(tmp_path, SERVED)
        assert r.window == 131_072 and not r.implicit

    def test_empty_env_object_is_valid_json(self, tmp_path):
        all_agents(tmp_path, window=196_608)
        p = tmp_path / ".claude/settings.json"
        p.write_text('{"model": "%s", "env": {}}\n' % SERVED)
        cs.main(["--home", str(tmp_path), "--server-ctx", str(200_000), "--yes"])
        data = json.loads(p.read_text())       # 尾逗号会让这里直接炸
        assert data["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "131072"

    def test_only_that_leaf_changes(self, tmp_path):
        all_agents(tmp_path, window=196_608)
        p = tmp_path / ".claude/settings.json"
        before = json.loads(p.read_text())
        cs.main(["--home", str(tmp_path), "--server-ctx", str(200_000), "--yes"])
        after = json.loads(p.read_text())
        assert cs.diff_paths(before, after) == ["env.CLAUDE_CODE_MAX_CONTEXT_TOKENS"]


class TestNestedJsonObjects:
    """openclaw 的真实结构：model 对象里嵌着 cost/input 子对象。

    2026-10-21 的翻车现场：写入器用 `[^{}]*?` 跨不过嵌套对象，静默失败。
    """

    OPENCLAW = '''{
  "models": {"providers": {"vllm": {
    "baseUrl": "http://127.0.0.1:15721/v1",
    "models": [
      {"id": "%s", "reasoning": true, "input": ["text"],
       "cost": {"input": 0, "output": 0}, "contextWindow": 200000, "maxTokens": 8192},
      {"id": "other", "cost": {"input": 0}, "contextWindow": 999999}
    ]
  }}}
}
'''

    def test_nested_object_is_written(self, tmp_path):
        write(tmp_path, ".openclaw/openclaw.json", self.OPENCLAW % SERVED)
        p = tmp_path / ".openclaw/openclaw.json"
        out = cs.write_openclaw(p.read_text(), SERVED, 221_184)
        d = json.loads(out)
        models = d["models"]["providers"]["vllm"]["models"]
        assert models[0]["contextWindow"] == 221_184
        assert models[1]["contextWindow"] == 999_999      # 别的模型不动
        assert models[0]["cost"] == {"input": 0, "output": 0}

    def test_opencode_anchor_ignores_other_models(self, tmp_path):
        text = json.dumps({"provider": {"local": {
            "options": {"baseURL": "http://127.0.0.1:15721/v1"},
            "models": {
                "other-model": {"limit": {"context": 111_111, "output": 8_192}},
                SERVED: {"limit": {"context": 200_000, "output": 32_768}},
            }}}}, indent=2)
        out = cs.write_opencode(text, SERVED, 196_608)
        d = json.loads(out)
        models = d["provider"]["local"]["models"]
        assert models[SERVED]["limit"]["context"] == 196_608
        assert models["other-model"]["limit"]["context"] == 111_111

    def test_braces_inside_strings_do_not_confuse_scanner(self):
        text = '{"models": [{"id": "m", "note": "a {weird} string", "contextWindow": 1}]}'
        out = cs.write_openclaw(text, "m", 2)
        assert json.loads(out)["models"][0]["contextWindow"] == 2
