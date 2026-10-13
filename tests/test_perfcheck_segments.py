"""perfcheck.segments 纯单元测试 —— 不碰 GPU / 9070 / 15721.

运行： python3 -m pytest tests/test_perfcheck_segments.py -v
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts"))

from perfcheck import segments as SG  # noqa: E402


# ──────────────────── metrics 解析（两个已修复的坑） ────────────────────

class TestParseMetrics:
    TEXT = (
        "# HELP vllm:request_success_total Total requests.\n"
        "# TYPE vllm:request_success_total counter\n"
        'vllm:request_success_total{finished_reason="stop"} 6.0\n'
        'vllm:request_success_total{finished_reason="length"} 8.0\n'
        "vllm:prefix_cache_queries_total 2.177269e+06\n"
        "vllm:generation_tokens_total 24946.0\n"
        'vllm:num_requests_running 2.0\n'
        "vllm:kv_cache_usage_perc 0.0867\n"
        "vllm:some_other_metric 42.0\n"
    )

    def test_scientific_notation_with_plus_sign(self):
        # 2.177269e+06 —— 旧正则字符类漏 '+' 会整行丢
        m = SG._parse_metrics_text(self.TEXT)
        assert m["vllm:prefix_cache_queries_total"] == 2177269.0

    def test_multi_label_counters_are_summed(self):
        # request_success_total 有 stop/length 两个系列 → 必须求和 = 14
        m = SG._parse_metrics_text(self.TEXT)
        assert m["vllm:request_success_total"] == 14.0

    def test_non_allowlisted_keys_ignored(self):
        m = SG._parse_metrics_text(self.TEXT)
        assert "vllm:some_other_metric" not in m

    def test_empty_and_comment_only(self):
        assert SG._parse_metrics_text("") == {}
        assert SG._parse_metrics_text("# just a comment\n") == {}


# ──────────────────── 分位数 ────────────────────

class TestPercentiles:
    def test_empty(self):
        assert SG.percentiles([]) == {}

    def test_single(self):
        assert SG.percentiles([0.02])["p50"] == 20.0     # 秒 → ms

    def test_percentile_positions(self):
        xs = [0.01, 0.02, 0.03, 0.04, 0.05]
        p = SG.percentiles(xs)
        assert p["p50"] == 30.0            # 中位
        assert p["p99"] == 50.0


# ──────────────────── _get_path ────────────────────

class TestGetPath:
    def test_nested_dict_and_list(self):
        d = {"client": {"e2e_s": 2.0}, "segments": [{"seconds": 1.0},
                                                    {"seconds": 2.0}]}
        assert SG._get_path(d, "client.e2e_s") == 2.0
        assert SG._get_path(d, "segments.1.seconds") == 2.0


# ──────────────────── prompt 构造 ────────────────────

class TestPrompts:
    def test_unique_text_seed_stable(self):
        a = SG.unique_text_prompt(50, 7)
        b = SG.unique_text_prompt(50, 7)
        assert a == b

    def test_unique_text_seed_differs(self):
        assert SG.unique_text_prompt(50, 7) != SG.unique_text_prompt(50, 8)

    def test_unique_text_word_count(self):
        # 50 个随机词 + 指令句 8 词
        words = SG.unique_text_prompt(50, 7).split()
        assert len(words) == 58
        assert words[:50] != words[50:]

    def test_random_ids_range_and_length(self):
        ids = SG.random_prompt_ids(100, 3)
        assert len(ids) == 100 and all(1000 <= i < 150000 for i in ids)
        assert ids == SG.random_prompt_ids(100, 3)      # 可复现
        assert ids != SG.random_prompt_ids(100, 4)      # 不同 seed 不同


# ──────────────────── warm tok/s ────────────────────

class TestWarmTps:
    def test_discards_first_delta(self):
        # 首 delta 0.5s 是离群值；warm 应忽略它 → 1/0.02 = 50 tok/s
        assert SG._warm_tps([0.5, 0.02, 0.02, 0.02]) == 50.0

    def test_single_delta(self):
        assert SG._warm_tps([0.02]) == 50.0

    def test_empty(self):
        assert SG._warm_tps([]) is None


# ──────────────────── CSV 历史分段 ────────────────────

class TestCsvHistory:
    HDR = ("ts,local_time,kv_cache_pct,req_running,req_waiting,prompt_tokens,"
           "gen_tokens,prefill_tokens,ttft_sum,ttft_cnt,itl_sum,itl_cnt,"
           "e2e_sum,e2e_cnt,queue_sum,queue_cnt,prefill_t_sum,prefill_t_cnt,"
           "decode_t_sum,decode_t_cnt,prefix_hits,prefix_queries,gpu_mem_mb,"
           "gpu_util_pct,cost_estimate\n")

    def _write(self, tmp_path, first, last):
        p = tmp_path / "metrics-2026-10-13.log"
        p.write_text(self.HDR + first + "\n" + last + "\n")
        return p

    def test_segment_shares(self, tmp_path):
        # 首行全 0；末行：10 请求 e2e 100s、queue 10s、prefill 30s、decode 60s
        zeros = ",".join(["0"] * 25)
        last = ("1,09:00,0,0,0,80000,10000,80000,400,10,25,100,"
                "1000,10,100,10,300,10,600,10,70000,80000,80000,50,1")
        p = self._write(tmp_path, "0,08:00," + zeros, last)
        out = SG.csv_history("2026-10-13", str(tmp_path))
        assert out["requests"] == 10
        assert out["segments_avg_s"]["queue"] == 10.0
        assert out["segments_avg_s"]["prefill"] == 30.0
        assert out["segments_avg_s"]["decode"] == 60.0
        assert out["segments_share_pct"]["decode"] == 60.0
        assert out["avg_tpot_ms"] == 250.0            # itl 25s / 100
        assert out["avg_prefill_tok_s"] == 2667.0     # 80000/30
        assert out["prefix_hit_rate"] == 0.875

    def test_missing_file(self, tmp_path):
        assert SG.csv_history("1999-01-01", str(tmp_path)) == {
            "date": "1999-01-01", "n_samples": 0}

    def test_two_rows_but_no_requests(self, tmp_path):
        zeros = ",".join(["0"] * 25)
        p = self._write(tmp_path, "0,08:00," + zeros, "1,09:00," + zeros)
        assert SG.csv_history("2026-10-13", str(tmp_path))["requests"] == 0
