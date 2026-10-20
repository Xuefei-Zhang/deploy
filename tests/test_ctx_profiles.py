#!/usr/bin/env python3
"""`ctx_profiles.py` 的回归网：profile YAML 就是 agent 窗口的事实源。

这里守的是"切链路"这条路径的可信度：
  · 四个引擎把窗口藏在四个不同的键里，漏一个就等于那条链路裸奔
  · agent 侧上限默认必须存在（没有 YAML 覆盖时取全局策略值）
  · 谁在跑要判得出来，判不出来时**不许猜**
"""
import sys
from pathlib import Path

import pytest

MODEL_DEPLOY = Path(__file__).resolve().parents[1] / "model-deploy"
if str(MODEL_DEPLOY) not in sys.path:
    sys.path.insert(0, str(MODEL_DEPLOY))

import ctx_check as cc          # noqa: E402
import ctx_profiles as cp       # noqa: E402


def write_profile(tmp_path: Path, name: str, body: str) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    p = tmp_path / f"{name}.yaml"
    p.write_text(body)
    return p


class TestRealProfiles:
    """真实的 models/*.yaml —— 这些断言会随仓库一起演进。"""

    def test_every_profile_parses(self):
        profiles = cp.load_profiles()
        assert len(profiles) >= 10
        for p in profiles.values():
            assert p.engine in cp.SERVER_CTX, f"{p.id}: 未知引擎 {p.engine}"

    @pytest.mark.parametrize("pid,ctx", [
        ("vllm-prod", 262_144),                     # vllm.max_model_len
        ("qwopus-prod", 200_000),
        ("sglang-coder390-mixed-prod", 262_144),    # sglang.context_length
        ("sglang-coder390-1m-prod", 1_048_576),
        ("qwen35b-prod", 1_048_576),                # llama_server.ctx_size
        ("freetoken-prod", 262_144),                # freetoken.max_seq_len_override
        ("qwen25-14b-1m-prod", 131_072),
    ])
    def test_server_ctx_per_engine(self, pid, ctx):
        assert cp.get_profile(pid).server_ctx == ctx

    def test_every_profile_has_server_ctx(self):
        missing = [p.id for p in cp.load_profiles().values() if p.server_ctx is None]
        assert missing == [], f"这些 profile 读不到窗口键: {missing}"

    def test_cap_from_yaml_on_1m_chains(self):
        # 2026-10-21：1M 链路上 agent 也放开到接近 1M（策略值 = 引擎值）
        for pid in ("sglang-coder390-1m-prod", "qwen38-fp8-prod", "qwen35b-prod"):
            p = cp.get_profile(pid)
            assert p.cap_source == "yaml", pid
            assert p.agent_cap == 1_048_576, pid

    def test_cap_defaults_when_absent(self):
        p = cp.get_profile("sglang-coder390-mixed-prod")
        assert p.cap_source == "default"
        assert p.agent_cap == cc.INTERACTIVE_CAP

    def test_unknown_profile_is_loud(self):
        with pytest.raises(KeyError) as exc:
            cp.get_profile("no-such-thing")
        assert "no-such-thing" in str(exc.value)

    def test_port_is_read(self):
        assert cp.get_profile("vllm-prod").port == 9070


class TestSynthetic:
    """合成 YAML：覆盖真实仓库里暂时不存在的形状。"""

    def test_missing_window_key_is_none_not_zero(self, tmp_path):
        write_profile(tmp_path, "bare", "id: bare\nengine:\n  type: sglang\n")
        p = cp.load_profiles(tmp_path)["bare"]
        assert p.server_ctx is None          # None ⇒ 上层拒绝算 target，而不是算成 8K

    def test_unknown_engine_tolerated(self, tmp_path):
        write_profile(tmp_path, "weird", "id: weird\nengine:\n  type: hf-tgi\n")
        assert cp.load_profiles(tmp_path)["weird"].server_ctx is None

    def test_cap_override(self, tmp_path):
        write_profile(tmp_path, "wide",
                      "id: wide\nengine:\n  type: sglang\n"
                      "sglang:\n  context_length: 1048576\nagent_ctx_cap: 1048576\n")
        p = cp.load_profiles(tmp_path)["wide"]
        assert (p.server_ctx, p.agent_cap, p.cap_source) == (1_048_576, 1_048_576, "yaml")

    def test_port_and_served(self, tmp_path):
        write_profile(tmp_path, "alt",
                      "id: alt\nengine:\n  type: vllm\nvllm:\n  max_model_len: 32768\n"
                      "network:\n  port: 9071\nmodel:\n  served_name: Aliased\n"
                      "  pgrep_pattern: 'vllm serve /x'\n")
        p = cp.load_profiles(tmp_path)["alt"]
        assert (p.port, p.served, p.pgrep) == (9071, "Aliased", "vllm serve /x")


class TestDetectRunning:

    def profiles(self):
        return {
            "a": cp.Profile("a", Path("a"), "sglang", pgrep="pat-a"),
            "b": cp.Profile("b", Path("b"), "vllm", pgrep="pat-b"),
            "c": cp.Profile("c", Path("c"), "vllm", pgrep=None),
        }

    def test_single_match(self):
        p, note = cp.detect_running(self.profiles(), runner=lambda x: x == "pat-b")
        assert p.id == "b" and note == ""

    def test_no_match(self):
        p, note = cp.detect_running(self.profiles(), runner=lambda x: False)
        assert p is None and "没有 profile 在跑" in note

    def test_ambiguous_does_not_guess(self):
        p, note = cp.detect_running(self.profiles(), runner=lambda x: True)
        assert p is None and "多条" in note

    def test_profile_without_pattern_is_skipped(self):
        p, _ = cp.detect_running({"c": cp.Profile("c", Path("c"), "vllm")},
                                 runner=lambda x: True)
        assert p is None


class TestResolve:
    """窗口来源的优先级：只有"这条链路真在跑"才允许实测 override YAML。"""

    def mods(self, tmp_path, ctx=200_000):
        d = tmp_path / "models"
        d.mkdir(parents=True, exist_ok=True)
        (d / "chain.yaml").write_text(
            f"id: chain\nengine:\n  type: sglang\nsglang:\n  context_length: {ctx}\n"
            "model:\n  pgrep_pattern: chain-pat\n")
        return d

    def test_from_profile_uses_yaml_without_probing(self, tmp_path):
        calls = []
        ctx, served, cap, src, _ = cp.resolve(
            profile_id="chain", models_dir=self.mods(tmp_path),
            fetch=lambda url: calls.append(url) or (262_144, "X", ""),
            runner=lambda pat: False)
        assert (ctx, served, cap) == (200_000, None, cc.INTERACTIVE_CAP)
        assert "YAML" in src and calls == []

    def test_running_profile_prefers_live(self, tmp_path):
        d = self.mods(tmp_path, 1_048_576)
        ctx, served, _cap, src, note = cp.resolve(
            profile_id="chain", models_dir=d,
            fetch=lambda url: (262_144, "Served", ""),
            runner=lambda pat: False)          # 不认为它在跑 → 不探测
        assert ctx == 1_048_576 and "YAML" in src

    def test_auto_prefers_live_and_reports_drift(self, tmp_path):
        d = self.mods(tmp_path, 1_048_576)
        ctx, served, _cap, src, note = cp.resolve(
            auto=True, models_dir=d,
            fetch=lambda url: (262_144, "Served", ""),
            runner=lambda pat: True)           # 假装这条在跑
        assert ctx == 262_144 and served == "Served" and "实测" in src
        assert "DRIFT" in note and "1,048,576" in note

    def test_auto_falls_back_to_url_when_nothing_runs(self, tmp_path):
        ctx, _s, _c, _src, _n = cp.resolve(
            auto=True, models_dir=self.mods(tmp_path),
            fetch=lambda url: (262_144, "S", ""), runner=lambda pat: False)
        assert ctx == 262_144

    def test_nothing_known_is_none(self, tmp_path):
        ctx, _s, _c, _src, note = cp.resolve(
            auto=True, models_dir=self.mods(tmp_path),
            fetch=lambda url: (None, None, "down"), runner=lambda pat: False)
        assert ctx is None and "读不到服务端事实" in note

    def test_unknown_profile_raises(self, tmp_path):
        with pytest.raises(KeyError):
            cp.resolve(profile_id="nope", models_dir=self.mods(tmp_path))
