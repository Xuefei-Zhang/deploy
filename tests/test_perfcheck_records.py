"""perfcheck.records 纯单元测试 —— 只写 tmp_path，不碰 reports/ 与 9070.

运行： python3 -m pytest tests/test_perfcheck_records.py -v
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts"))

from perfcheck import records as R  # noqa: E402


ENGINE = {"pid": 1, "checkpoint": "/m/Qwen3.8-27B-FP8",
          "config_fingerprint": "cfg-aaa", "uptime_s": 999.0}


def rec(cells=None, engine=None, tier="quick") -> dict:
    return {"tier": tier, "engine": engine or dict(ENGINE),
            "env_fingerprint": "env-1",
            "record_verdict": "PASS",
            "cells": cells if cells is not None else [
                {"cell": "q_2k_c1", "kind": "perf", "verdict": "OK",
                 "per_req_tok_s": 100.0, "repeats": 1}]}


class TestWriteRun:
    def test_appends_only(self, tmp_path):
        R.write_run(rec(), bench_dir=str(tmp_path))
        R.write_run(rec(), bench_dir=str(tmp_path))
        lines = (tmp_path / "runs.jsonl").read_text().strip().splitlines()
        assert len(lines) == 2
        assert len(list((tmp_path / "runs").glob("*.json"))) == 2

    def test_record_has_sha_and_id(self, tmp_path):
        p = R.write_run(rec(), bench_dir=str(tmp_path))
        d = json.load(open(p))
        assert d["run_id"].startswith("quick-")
        assert len(d["record_sha256"]) == 16
        assert d["recorded_at"]

    def test_load_runs_roundtrips(self, tmp_path):
        R.write_run(rec(), bench_dir=str(tmp_path))
        runs = R.load_runs(bench_dir=str(tmp_path))
        assert len(runs) == 1 and runs[0]["tier"] == "quick"

    def test_same_second_does_not_overwrite(self, tmp_path):
        p1 = R.write_run(dict(rec()), bench_dir=str(tmp_path))
        p2 = R.write_run(dict(rec()), bench_dir=str(tmp_path))
        assert p1 != p2
        assert os.path.exists(p1) and os.path.exists(p2)


class TestImmutableBaseline:
    def test_promote_then_refuse(self, tmp_path):
        ok, path = R.save_baseline("v0", rec(), bench_dir=str(tmp_path))
        assert ok and os.path.exists(path)
        ok2, info = R.save_baseline("v0", rec(), bench_dir=str(tmp_path))
        assert not ok2 and "不可变" in info

    def test_force_overwrite(self, tmp_path):
        R.save_baseline("v0", rec(), bench_dir=str(tmp_path))
        ok, _ = R.save_baseline("v0", rec(cells=[{"cell": "x", "verdict": "OK",
                                                  "per_req_tok_s": 1.0}]),
                                force=True, bench_dir=str(tmp_path))
        assert ok

    def test_load_missing_returns_none(self, tmp_path):
        assert R.load_baseline("nope", bench_dir=str(tmp_path)) is None

    def test_list_sees_what_promote_wrote(self, tmp_path):
        """实测 bug：CLI 的 --promote 写到 reports/bench/，而 --list 去
        reports/perfcheck/bench/ 找，提升完的基线在列表里"不存在"。
        路径只能有一处定义，这个测试就是防止它再次分叉。"""
        assert R.list_baselines(bench_dir=str(tmp_path)) == []
        R.save_baseline("v0", rec(), bench_dir=str(tmp_path))
        R.save_baseline("v1", rec(), bench_dir=str(tmp_path))
        assert R.list_baselines(bench_dir=str(tmp_path)) == ["v0", "v1"]

    def test_refuses_to_promote_a_refused_run(self, tmp_path):
        """REFUSED 的记录里一个速度数字都没有，把它提升为基线就是给**假通过**铺路：
        此后每次 compare 都是拿"没有数据"去比"没有数据"。

        实测路径（2026-10-14）：脏环境期跑 `deploy test quick --promote v0`。
        force=True 也不得绕过 —— 那不是"覆盖"，是制造一条无身份的基线。
        """
        refused = dict(rec(cells=[]), record_verdict="REFUSED", exit_code=3)
        ok, info = R.save_baseline("bad", refused, bench_dir=str(tmp_path))
        assert not ok and "REFUSED" in info
        ok2, _ = R.save_baseline("bad", refused, force=True, bench_dir=str(tmp_path))
        assert not ok2
        assert R.list_baselines(bench_dir=str(tmp_path)) == []

    def test_list_ignores_non_json(self, tmp_path):
        (tmp_path / "baselines").mkdir()
        (tmp_path / "baselines" / "notes.txt").write_text("x")
        R.save_baseline("v0", rec(), bench_dir=str(tmp_path))
        assert R.list_baselines(bench_dir=str(tmp_path)) == ["v0"]


class TestCompare:
    def test_identical_is_neutral(self):
        out = R.compare(rec(), rec())
        assert out["verdict"] == "NEUTRAL"
        assert out["cells"]["q_2k_c1"]["delta_pct"] == 0.0

    def test_gain_and_regression_thresholds(self):
        base = rec()
        assert R.compare(rec([{"cell": "q_2k_c1", "kind": "perf",
                               "verdict": "OK", "per_req_tok_s": 120.0}]),
                         base)["verdict"] == "GAIN"
        assert R.compare(rec([{"cell": "q_2k_c1", "kind": "perf",
                               "verdict": "OK", "per_req_tok_s": 104.0}]),
                         base)["verdict"] == "NEUTRAL"      # 5% 带内
        assert R.compare(rec([{"cell": "q_2k_c1", "kind": "perf",
                               "verdict": "OK", "per_req_tok_s": 70.0}]),
                         base)["verdict"] == "REGRESSION"

    def test_stale_baseline_when_config_changed(self):
        """配置变了就不是回归/增益，而是基线作废 —— 2026-10-13 的 17 次重启。"""
        base = rec()
        run = rec(engine={**ENGINE, "config_fingerprint": "cfg-bbb"})
        out = R.compare(run, base)
        assert out["verdict"] == "STALE-BASELINE"
        assert "配置指纹不同" in " ".join(out["reasons"])

    def test_stale_baseline_when_checkpoint_changed(self):
        run = rec(engine={**ENGINE, "checkpoint": "/m/Qwen3.6-27B-FP8"})
        assert R.compare(run, rec())["verdict"] == "STALE-BASELINE"

    def test_refused_cells_are_excluded(self):
        """REFUSED / HARD-FAIL 的格子不该混进对比，也不该被算成退化。"""
        base = rec()
        run = rec([{"cell": "q_2k_c1", "kind": "perf", "verdict": "OK",
                    "per_req_tok_s": 100.0},
                   {"cell": "q_170k_c1", "kind": "perf", "verdict": "REFUSED"}])
        out = R.compare(run, base)
        assert out["verdict"] == "NEUTRAL"

    def test_refused_run_explains_why_there_is_no_data(self):
        """环境脏导致本次压根没出数时，不能只报一个干巴巴的 NO-DATA。"""
        run = rec([{"cell": "q_2k_c1", "kind": "perf", "verdict": "REFUSED"}])
        run["record_verdict"] = "REFUSED"
        out = R.compare(run, rec())
        assert out["verdict"] == "NO-DATA"
        assert out["run_verdict"] == "REFUSED"
        assert any("REFUSED" in r and "环境" in r for r in out["reasons"])

    def test_no_comparable_cells_on_either_side_is_no_data(self):
        """两侧都没有可比格子时**不许判 NEUTRAL**。

        NEUTRAL 在 cmd_compare 里等于 exit 0，所以"完全无数据"会被当成"通过"——
        与那条命令自己的注释（"拿不到数据的门不许 exit 0"）直接矛盾。
        """
        empty = dict(rec(cells=[]), record_verdict="REFUSED", exit_code=3)
        out = R.compare(empty, empty)
        assert out["verdict"] == "NO-DATA"
        assert out["cells"] == {}
        assert out["reasons"]

    def test_missing_cell_is_no_data(self):
        out = R.compare(rec(), rec(cells=[{"cell": "other", "kind": "perf",
                                           "verdict": "OK", "per_req_tok_s": 9.0}]))
        assert out["cells"]["q_2k_c1"]["verdict"] == "NO-DATA"


class TestNoiseFloor:
    def test_spread_percent(self):
        nf = R.noise_floor([100.0, 110.0, 90.0])
        assert nf["usable"] and nf["n"] == 3
        assert nf["spread_pct"] == pytest.approx(20.0)

    def test_needs_two_samples(self):
        assert not R.noise_floor([100.0])["usable"]
        assert not R.noise_floor([])["usable"]


class TestGateVerdict:
    def test_floor_miss_is_reported(self):
        out = R.gate_verdict(rec(), floors={"q_2k_c1": 200.0})
        assert out["absolute_gate"]["q_2k_c1"]["verdict"] == "BELOW-FLOOR"
        assert not out["pass"]

    def test_floor_met_passes(self):
        out = R.gate_verdict(rec(), floors={"q_2k_c1": 90.0})
        assert out["absolute_gate"]["q_2k_c1"]["verdict"] == "PASS"
        assert out["pass"]

    def test_missing_baseline_is_a_note_not_a_blocker(self):
        """新配置的第一轮本来就没基线；若当阻断，就永远产生不了第一个 PASS。"""
        out = R.gate_verdict(rec(), base=None, floors={"q_2k_c1": 90.0})
        assert out["noise_gate"] is None
        assert out["reasons"] == []
        assert "无基线" in " ".join(out["notes"])
        assert out["pass"]

    def test_regression_blocks_pass(self):
        base = rec()
        run = rec([{"cell": "q_2k_c1", "kind": "perf", "verdict": "OK",
                    "per_req_tok_s": 60.0}])
        out = R.gate_verdict(run, base=base, floors={"q_2k_c1": 50.0})
        assert not out["pass"]
        assert any("退化" in r for r in out["reasons"])

    def test_stale_baseline_fails_overall(self):
        out = R.gate_verdict(rec(engine={**ENGINE, "config_fingerprint": "other"}),
                             base=rec(), floors={"q_2k_c1": 90.0})
        assert not out["pass"]
        assert out["noise_gate"]["verdict"] == "STALE-BASELINE"
