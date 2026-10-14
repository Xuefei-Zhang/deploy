"""perfcheck.fixtures / perfcheck.suite 纯单元测试 —— 全程离线（无 GPU/9070/15721）。

运行： python3 -m pytest tests/test_perfcheck_suite.py -v
"""

import hashlib
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts"))

from perfcheck import env_gate as EG   # noqa: E402
from perfcheck import fixtures as FX   # noqa: E402
from perfcheck import records as R     # noqa: E402
from perfcheck import suite as SU      # noqa: E402


FIXTURE_TEXT = ("项目文档正文。" * 200) + "\n\n中间段落。\n\n" + ("更多正文。" * 200)

FAKE_MANIFEST = {"name": "fake", "token_count": 170_000,
                 "chars_per_token_actual": 4.0, "token_count_verified": True}


@pytest.fixture
def fake_fixture(monkeypatch):
    monkeypatch.setattr(SU.FX, "load", lambda *a, **kw: {
        "name": "fake", "text": FIXTURE_TEXT, "manifest": dict(FAKE_MANIFEST),
        "sha256": hashlib.sha256(FIXTURE_TEXT.encode()).hexdigest()})
    monkeypatch.setattr(SU.FX, "verify_tokens",
                        lambda text, model, port=9070: {
                            "verified": True, "token_count": max(1, len(text) // 4)})
    monkeypatch.setattr(SU.SG, "wait_idle", lambda timeout_s=60.0, poll_s=1.0: (True, 0.0))
    monkeypatch.setattr(SU.SG, "fetch_metrics", lambda: {
        "vllm:spec_decode_num_draft_tokens_total": 0.0,
        "vllm:spec_decode_num_accepted_tokens_total": 0.0,
        "vllm:request_decode_time_seconds_count": 0.0})
    # L2c bench cell 的替身：绝不许单测真去 spawn vllm bench serve 子进程。
    # 返回值必须是 records 兼容的 cell（kind="bench"，带两个口径数）。
    monkeypatch.setattr(SU.B, "run_cell", lambda spec, env_fp=None, log=print, **kw: {
        "cell": spec["cell"], "kind": "bench",
        "dataset_name": spec.get("dataset_name"),
        "client": "vllm-bench-serve",
        "per_req_tok_s": 64.2, "aggregate_tok_s": 139.5,
        "itl_p50_ms": 26.2, "alpha": 0.684, "ttft_p50_ms": 1214.9,
        "n_completed": spec.get("num_prompts", 8), "n_failed": 0,
        "verdict": "OK"})
    return FIXTURE_TEXT


def make_stream(needle_present=True, hard_fail=False, gen=128):
    """假的 P._chat_stream：返回固定 ITL 的流，可注入硬失败。"""
    def fake(model, prompt, max_tokens, extra=None, timeout=600.0):
        if hard_fail:
            raise TimeoutError("read timeout")
        usage = {"completion_tokens": gen}
        if "代号" in prompt:                      # 长上下文检索格
            usage["_text"] = f"本项目内部代号：{SU.NEEDLE}" if needle_present else "不知道"
        else:
            usage["_text"] = "PONG"
        deltas = [0.02] * (gen - 1)
        return 0.05, deltas, 0.05 + 0.02 * gen, gen, usage
    return fake


def clean_env() -> dict:
    fp = {
        "ts": "2026-10-13T23:00:00",
        "engine": {"pid": 1, "uptime_s": 9999.0, "config_fingerprint": "cfg-aaa",
                   "checkpoint": "/m/Qwen3.8-27B-FP8",
                   "unit": "vllm-qwen38-fp8.service",
                   "served_alias": "Qwen3.6-27B-FP8"},
        "gpu_apps": [{"pid": 1, "name": "VLLM::EngineCore", "used_mib": 87098}],
        "host_mem": {"available_gib": 12.0},
        "swap_io": {"measured": True, "mib_per_s": 0.0},
        "restarts_today": 0,
        "cpu": {"measured": True, "foreign_cpu_pct": 5.0},
        "gauges": {"running": 0.0},
    }
    fp["env_fingerprint"] = EG.fingerprint(fp)
    return fp


def contaminated_env() -> dict:
    """重现 2026-10-13 现场：训练进程占着 GPU + 隔壁吃 CPU。"""
    fp = clean_env()
    fp["gpu_apps"] = fp["gpu_apps"] + [
        {"pid": 2129024, "name": "/home/x/.venv/bin/python", "used_mib": 3264}]
    fp["cpu"] = {"measured": True, "foreign_cpu_pct": 236.6}
    fp["restarts_today"] = 17
    fp["env_fingerprint"] = EG.fingerprint(fp)
    return fp


class TestFixturesOffline:
    def test_build_text_is_deterministic(self):
        assert FX.build_text(500) == FX.build_text(500)

    def test_build_text_missing_fixture_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            FX.load("does-not-exist", out_dir=str(tmp_path))

    def test_load_detects_tampering(self, tmp_path):
        (tmp_path / "x.txt").write_text("hello", encoding="utf-8")
        (tmp_path / "x.manifest.json").write_text(json.dumps(
            {"text_sha256": "deadbeef"}), encoding="utf-8")
        with pytest.raises(RuntimeError):
            FX.load("x", out_dir=str(tmp_path))

    def test_frozen_fixture_matches_manifest(self):
        """已冻结的 ctx170k 必须与 manifest 自洽（防手改）。"""
        if not os.path.exists(os.path.join(FX.FIXTURE_DIR, "ctx170k.txt")):
            pytest.skip("frozen fixture 未生成")
        f = FX.load()
        assert f["manifest"]["token_count_verified"] is True
        assert f["manifest"]["text_sha256"] == f["sha256"]


class TestSuiteRefusesPerfOnBadEnv:
    def test_perf_refused_but_correctness_still_runs(self, fake_fixture, monkeypatch, tmp_path):
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream())
        rec = SU.run_suite(tier="quick", env=contaminated_env(),
                           bench_dir=str(tmp_path), log=lambda *a: None)
        assert rec["env_verdict"] == "CONTAMINATED"
        assert rec["perf_allowed"] is False
        assert rec["record_verdict"] == "REFUSED"
        assert rec["exit_code"] == 3
        # 每个 perf 格都明确拒绝，且附上环境原因
        assert len(rec["refusals"]) == 4   # 3 perf + 1 bench（L2c）
        assert all(r["env_reasons"] for r in rec["refusals"])
        # 正确性格照跑照记（挂起/答错本身是故障，与邻居无关）
        corr = [c for c in rec["cells"] if c["kind"] == "correctness"]
        assert len(corr) == 2
        assert all(c["verdict"] == "OK" for c in corr)
        # 一个速度数字都不许落盘
        assert all("per_req_tok_s" not in c for c in rec["cells"])
        # 环境原因必须进记录（这是事后归因的唯一依据）
        assert any("2129024" in r for r in rec["env_reasons"])

    def test_refused_record_is_still_written(self, fake_fixture, monkeypatch, tmp_path):
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream())
        SU.run_suite(tier="quick", env=contaminated_env(),
                     bench_dir=str(tmp_path), log=lambda *a: None)
        runs = R.load_runs(bench_dir=str(tmp_path))
        assert len(runs) == 1
        assert runs[0]["env_verdict"] == "CONTAMINATED"


class TestSuiteOnCleanEnv:
    def test_quick_passes_and_reports_both_numbers(self, fake_fixture, monkeypatch, tmp_path):
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream())
        rec = SU.run_suite(tier="quick", env=clean_env(),
                           bench_dir=str(tmp_path), log=lambda *a: None)
        assert rec["record_verdict"] == "PASS"
        assert rec["exit_code"] == 0
        perf = [c for c in rec["cells"] if c["kind"] == "perf"]
        assert len(perf) == 3
        for c in perf:
            assert c["verdict"] == "OK"
            assert c["per_req_tok_s"] is not None      # 单请求口径（体感）
            assert c["aggregate_tok_s"] is not None    # 聚合口径（容量）
            assert c["itl_p50_ms"] is not None
        agg = [c for c in perf if c["concurrency"] == 4][0]
        assert agg["aggregate_tok_s"] > agg["per_req_tok_s"]
        # L2c bench cell（T3）：社区 client 的口径也必须两个数都给（ADR-0003）
        bench = [c for c in rec["cells"] if c["kind"] == "bench"]
        assert len(bench) == 1 and bench[0]["cell"] == "q_bench_random_c4"
        assert bench[0]["verdict"] == "OK"
        assert bench[0]["per_req_tok_s"] is not None
        assert bench[0]["aggregate_tok_s"] is not None

    def test_noise_floor_recorded_for_repeated_cells(self, fake_fixture, monkeypatch, tmp_path):
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream())
        rec = SU.run_suite(tier="quick", env=clean_env(),
                           bench_dir=str(tmp_path), log=lambda *a: None)
        assert rec["noise_floor"]["usable"] is True
        assert rec["noise_floor"]["spread_pct"] == pytest.approx(0.0)

    def test_promote_creates_immutable_baseline(self, fake_fixture, monkeypatch, tmp_path):
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream())
        SU.run_suite(tier="quick", env=clean_env(), do_promote="v0",
                     bench_dir=str(tmp_path), log=lambda *a: None)
        assert R.load_baseline("v0", bench_dir=str(tmp_path)) is not None
        ok, _ = R.save_baseline("v0", {"tier": "quick"}, bench_dir=str(tmp_path))
        assert not ok

    def test_correctness_disables_thinking(self, fake_fixture, monkeypatch, tmp_path):
        """实测教训：开着 thinking 时 32 token 配额全被思考吃掉，一个字答案也不给
        （HANDOFF §9 的 verify_routing 假警报就是这个坑）。正确性格必须关 thinking。"""
        seen = []
        base = make_stream()

        def spy(model, prompt, max_tokens, extra=None, timeout=600.0):
            seen.append((max_tokens, extra))
            return base(model, prompt, max_tokens, extra=extra, timeout=timeout)

        monkeypatch.setattr(SU.P, "_chat_stream", spy)
        SU.run_suite(tier="quick", env=clean_env(),
                     bench_dir=str(tmp_path), log=lambda *a: None)
        correct = [s for s in seen if (s[1] or {}).get("chat_template_kwargs")]
        assert len(correct) == 2
        assert all(s[0] == SU.CORRECTNESS_MAX_TOKENS for s in correct)
        assert all(s[1]["chat_template_kwargs"]["enable_thinking"] is False
                   for s in correct)

    def test_cold_ttft_does_not_fail_the_cell(self, fake_fixture, monkeypatch, tmp_path):
        """冷 prefix 的 TTFT 由 ctx 主导（实测 170K 冷前缀 97.4s），拿它当失败
        就是天天误报。门只对热态生效。"""
        calls = {"n": 0}

        def staged(model, prompt, max_tokens, extra=None, timeout=600.0):
            calls["n"] += 1
            ttft = 97.4 if calls["n"] == 1 else 0.4
            return (ttft, [0.02] * (max_tokens - 1), ttft + 0.02 * max_tokens,
                    max_tokens, {"completion_tokens": max_tokens, "_text": "PONG"})

        monkeypatch.setattr(SU.P, "_chat_stream", staged)
        rec = SU.run_suite(tier="quick", env=clean_env(),
                           bench_dir=str(tmp_path), log=lambda *a: None)
        c = [x for x in rec["cells"] if x["cell"] == "q_2k_c1"][0]
        assert c["ttft_cold_s"] == 97.4
        assert c["ttft_warm_p50_s"] < 1.0
        assert c["verdict"] == "OK"

    def test_slow_warm_ttft_fails(self, fake_fixture, monkeypatch, tmp_path):
        def always_slow(model, prompt, max_tokens, extra=None, timeout=600.0):
            return (75.0, [0.02] * (max_tokens - 1), 75.0 + 0.02 * max_tokens,
                    max_tokens, {"completion_tokens": max_tokens, "_text": "PONG"})

        monkeypatch.setattr(SU.P, "_chat_stream", always_slow)
        rec = SU.run_suite(tier="quick", env=clean_env(),
                           bench_dir=str(tmp_path), log=lambda *a: None)
        slow = [c for c in rec["cells"] if c.get("verdict") == "SLOW-TTFT"]
        assert slow and all("热态" in c["reason"] for c in slow)

    def test_wrong_answer_fails(self, fake_fixture, monkeypatch, tmp_path):
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream(needle_present=False))
        rec = SU.run_suite(tier="quick", env=clean_env(),
                           bench_dir=str(tmp_path), log=lambda *a: None)
        assert rec["record_verdict"] == "FAIL"
        assert rec["exit_code"] == 1
        bad = [c for c in rec["cells"] if c["verdict"] == "WRONG-ANSWER"]
        assert len(bad) == 1 and bad[0]["cell"] == "x_needle_170k"


class TestHangDetection:
    def test_hard_failure_is_recorded_not_swallowed(self, fake_fixture, monkeypatch, tmp_path):
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream(hard_fail=True))
        rec = SU.run_suite(tier="quick", env=clean_env(),
                           bench_dir=str(tmp_path), log=lambda *a: None)
        assert rec["record_verdict"] == "FAIL"
        # 第一次硬失败发生在第一个 correctness 格（x_short_live）之前？
        # quick 的格序：3 个 perf 之后才是 correctness；perf 全挂即可触发中止
        assert any(c.get("verdict") == "HARD-FAIL" for c in rec["cells"])

    def test_two_hard_failures_abort_the_run(self, fake_fixture, monkeypatch, tmp_path):
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream(hard_fail=True))
        rec = SU.run_suite(tier="quick", env=clean_env(),
                           bench_dir=str(tmp_path), log=lambda *a: None)
        assert rec.get("aborted")
        assert len(rec["cells"]) == SU.HARD_FAIL_LIMIT

    def test_no_output_is_a_failure(self, fake_fixture, monkeypatch, tmp_path):
        def empty(model, prompt, max_tokens, extra=None, timeout=600.0):
            return 0.0, [], 0.1, 0, {"completion_tokens": 0, "_text": ""}
        monkeypatch.setattr(SU.P, "_chat_stream", empty)
        rec = SU.run_suite(tier="quick", env=clean_env(),
                           bench_dir=str(tmp_path), log=lambda *a: None)
        assert rec["record_verdict"] == "FAIL"
        assert any(c["verdict"] == "NO-OUTPUT" for c in rec["cells"])


class TestSweepIsPlanOnly:
    def test_default_is_plan_with_warning(self):
        plan = SU.sweep_plan([{"spec": "mtp_n3"}])
        assert plan["mode"] == "plan"
        assert "9070" in plan["warning"]

    def test_tier_matrix_sizes(self):
        assert len(SU.TIERS["quick"]["cells"]) == 6
        assert len(SU.TIERS["full"]["cells"]) > len(SU.TIERS["quick"]["cells"])
        kinds = [c["kind"] for c in SU.TIERS["quick"]["cells"]]
        assert kinds.count("bench") == 1
        assert [c["kind"] for c in SU.TIERS["full"]["cells"]].count("bench") == 2


class TestProfileInjection:
    """T3 治 G5：MODEL/PORT/unit 按 profile 注入，记录必须写实际在服务的。"""

    def test_default_profile_recorded(self, fake_fixture, monkeypatch, tmp_path):
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream())
        rec = SU.run_suite(tier="quick", env=clean_env(),
                           bench_dir=str(tmp_path), log=lambda *a: None)
        assert rec["profile"] == "qwen38-fp8-prod"
        assert rec["port"] == 9070
        assert rec["unit_expected"] == "vllm-qwen38-fp8.service"
        # 引擎身份与 profile 一致 → 无 mismatch 警告
        assert "profile_mismatch_warning" not in rec

    def test_profile_mismatch_warns(self, fake_fixture, monkeypatch, tmp_path):
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream())
        fp = contaminated_env()   # 引擎 unit = vllm-qwen38-fp8；指定 vllm-prod
        rec = SU.run_suite(tier="quick", profile="vllm-prod", env=fp,
                           bench_dir=str(tmp_path), log=lambda *a: None)
        assert rec["profile"] == "vllm-prod"
        assert "vllm-qwen38-fp8.service" in rec["profile_mismatch_warning"]

    def test_unknown_profile_rejected(self, fake_fixture):
        with pytest.raises(SystemExit):
            SU.run_suite(tier="quick", profile="nope")

    def test_engine_alias_wins_over_profile_default(self, fake_fixture,
                                                    monkeypatch, tmp_path):
        """记录必须写「实际在服务的」alias，不是 profile 里的默认值。"""
        monkeypatch.setattr(SU.P, "_chat_stream", make_stream())
        fp = clean_env()
        fp["engine"]["served_alias"] = "SomeOtherAlias"
        rec = SU.run_suite(tier="quick", env=fp,
                           bench_dir=str(tmp_path), log=lambda *a: None)
        assert rec["model"] == "SomeOtherAlias"
