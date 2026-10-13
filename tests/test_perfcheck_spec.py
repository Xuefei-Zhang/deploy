"""perfcheck.spec 纯单元测试 —— 不碰 GPU / 9070 / 15721.

运行： python3 -m pytest tests/test_perfcheck_spec.py -v
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts"))

from perfcheck import spec as SP  # noqa: E402


# ──────────────────── 概率模型：期望产出 token 数 ────────────────────

class TestExpectedTokens:
    def test_alpha_zero_gives_bonus_only(self):
        assert SP.expected_tokens_per_step(0.0, 4) == 1.0

    def test_alpha_one_gives_full_draft_plus_bonus(self):
        assert SP.expected_tokens_per_step(1.0, 4) == 5.0

    def test_n_zero_is_plain_decode(self):
        assert SP.expected_tokens_per_step(0.7, 0) == 1.0

    def test_n1_alpha_half(self):
        assert SP.expected_tokens_per_step(0.5, 1) == 1.5

    def test_monotonic_in_alpha(self):
        xs = [SP.expected_tokens_per_step(a / 10, 4) for a in range(11)]
        assert xs == sorted(xs)

    def test_matches_geometric_sum(self):
        # (1-a^N+1)/(1-a) 手算：a=0.5, N=4 → 1+0.5+0.25+0.125+0.0625
        assert SP.expected_tokens_per_step(0.5, 4) == pytest.approx(1.9375)


# ──────────────────── 净加速与盈亏平衡 ────────────────────

class TestSpeedup:
    def test_alpha_zero_is_pure_loss(self):
        # E=1（只有 bonus），成本 t0+n·δ → 白付草稿钱
        s = SP.spec_speedup(SP.StepCost(t0_ms=20, draft_ms=5, n=4, alpha=0.0))
        assert s < 1.0
        assert s == pytest.approx(20 / (20 + 4 * 5))

    def test_zero_draft_cost_and_full_accept(self):
        # δ=0、α=1、N=1 → 每步 2 token，成本 = t0 → 恰好 2×
        assert SP.spec_speedup(SP.StepCost(20, 0.0, 1, 1.0)) == pytest.approx(2.0)

    def test_breakeven_matches_reference(self):
        # 文档口径：t0=19.6ms、MTP δ=6ms、N=1 → α*≈0.31
        be = SP.breakeven_alpha(19.6, 6.0, 1)
        assert be == pytest.approx(0.31, abs=0.02)

    def test_breakeven_eagle_reference(self):
        # 文档口径：EAGLE N=4 δ=1.5ms → α*≈0.23
        be = SP.breakeven_alpha(19.6, 1.5, 4)
        assert be == pytest.approx(0.235, abs=0.02)

    def test_breakeven_unsolvable_when_draft_too_expensive(self):
        # δ=100ms：100% 验收也不赚 → 无解返回 None
        assert SP.breakeven_alpha(20, 100.0, 1) is None

    def test_speedup_at_breakeven_is_one(self):
        for t0, d, n in ((19.6, 6, 1), (19.6, 1.5, 4), (25, 3, 5)):
            be = SP.breakeven_alpha(t0, d, n)
            assert be is not None
            assert SP.spec_speedup(SP.StepCost(t0, d, n, be)) == pytest.approx(
                1.0, abs=0.01)


# ──────────────────── δ 成本模型 ────────────────────

class TestDraftStep:
    def test_bytes_over_bandwidth(self):
        # 0.44 GiB ÷ 1792 GB/s ≈ 0.25 ms；+2.5ms 开销
        d = SP.draft_step_ms(0.44, 1792.0, overhead_ms=2.5)
        assert d == pytest.approx(2.77, abs=0.05)

    def test_zero_weights_is_pure_overhead(self):
        assert SP.draft_step_ms(0.0, 1792.0, overhead_ms=1.5) == 1.5


# ──────────────────── 方法目录（下载事实） ────────────────────

class TestMethods:
    def test_catalog_shape(self):
        assert {m["name"] for m in SP.METHODS} >= {
            "mtp", "ngram_gpu", "suffix", "eagle3", "dflash", "draft_model"}

    def test_zero_download_methods(self):
        free = {m["name"] for m in SP.METHODS if not m["needs_download"]}
        assert free == {"mtp", "ngram_gpu", "suffix"}

    def test_download_methods(self):
        paid = {m["name"] for m in SP.METHODS if m["needs_download"]}
        assert paid == {"eagle3", "dflash", "draft_model"}

    def test_mtp_uses_target_weights(self):
        mtp = next(m for m in SP.METHODS if m["name"] == "mtp")
        assert "mtp.safetensors" in mtp["weights_source"]

    def test_table_rows_have_verdict_fields(self):
        rows = SP.method_table(19.6, 1792.0, alpha_measured=0.3,
                               mtp_head_gib=0.44)
        assert len(rows) == len(SP.METHODS)
        for r in rows:
            assert "breakeven_alpha" in r and "net_at_measured_alpha_pct" in r
            assert "net_at_alpha1_pct" in r

    def test_table_alpha_none_omits_measured_net(self):
        rows = SP.method_table(19.6, 1792.0, alpha_measured=None,
                               mtp_head_gib=0.44)
        assert all(r["net_at_measured_alpha_pct"] is None for r in rows)


# ──────────────────── MTP 专项诊断 ────────────────────

class TestMtpDiagnosis:
    def test_structure_and_bands(self):
        d = SP.mtp_diagnosis(19.6, 0.44, 1792.0)
        lo, hi = d["draft_ms_bytes_anchor"]
        assert lo < d["mtp_head_read_ms"] + 4 and hi > d["mtp_head_read_ms"]
        be_lo, be_hi = d["breakeven_alpha_band"]
        assert 0 < be_lo <= be_hi < 0.5        # δ/t0，N=1
        assert d["measured_alpha"] is None
        assert d["verdict"] is None
        assert d["why_invisible"]

    def test_gain_band_widens_with_alpha(self):
        d = SP.mtp_diagnosis(19.6, 0.44, 1792.0)
        n = d["net_pct_at_alpha"]
        assert n["0.2"]["bytes_lo"] < n["0.5"]["bytes_lo"] < n["1.0"]["bytes_lo"]
        # fraction 锚（δ≈0.3·t0）在 α=0.3 时接近 0 → "没变化"自洽
        assert abs(n["0.3"]["fraction"]) < 5

    def test_measured_alpha_verdict(self):
        d = SP.mtp_diagnosis(19.6, 0.44, 1792.0, alpha_measured=0.9)
        assert d["verdict"] == "NET-GAIN"
        d2 = SP.mtp_diagnosis(19.6, 0.44, 1792.0, alpha_measured=0.05)
        assert d2["verdict"] == "NET-LOSS"

    def test_net_speedup_table_verdicts(self):
        t = SP.net_speedup_table(19.6, 6.0, 1)
        assert t["breakeven_alpha"] == pytest.approx(0.31, abs=0.02)
        by_alpha = {r["alpha"]: r["verdict"] for r in t["rows"]}
        assert by_alpha[0.2] == "LOSS"
        assert by_alpha[1.0] == "GAIN"
