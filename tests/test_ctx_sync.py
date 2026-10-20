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

    def test_claude_code_is_never_synced(self, tmp_path):
        all_agents(tmp_path, window=3_000_000)
        assert plan(tmp_path)["claude-code"]["action"] == "SKIP"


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
