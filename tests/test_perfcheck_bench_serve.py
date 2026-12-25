"""perfcheck.bench_serve 纯单元测试 —— 全程离线（mock 子进程，无 GPU/9070）。

运行： python3 -m pytest tests/test_perfcheck_bench_serve.py -v

覆盖（对应增补派工单 T1 验收）：
  * build_cmd 纯函数：--dataset-name 显式（vllm#24684）、tokenizer 是本地
    路径而不是 served alias（T0 OSError 教训）、口径 flag 齐全
  * parse_result：GLOSSARY §5.1 映射表逐字段断言（用 T0 真值回放）
  * run_cell：env_gate 前置（脏环境 REFUSED）、长上下文红线
    （vllm#39963）、成功/失败/JSON 缺失三条路径
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts"))

from perfcheck import bench_serve as B   # noqa: E402
from perfcheck import env_gate as EG     # noqa: E402


# ── T0 真值回放（/tmp/opencode/bench-smoke/t0_random_c1.json，2026-10-14）──
T0_C1_RAW = json.loads(
    '{"date": "20261014-085504", "endpoint_type": "openai-chat",'
    ' "backend": "openai-chat", "model_id": "Qwen3.6-27B-FP8",'
    ' "num_prompts": 8, "max_concurrency": 1, "duration": 21.59,'
    ' "completed": 8, "failed": 0, "total_input_tokens": 16803,'
    ' "total_output_tokens": 1024, "output_throughput": 47.42619083572168,'
    ' "spec_decode_acceptance_rate": 68.4297520661157,'
    ' "mean_ttft_ms": 720.45, "median_ttft_ms": 439.64, "p99_ttft_ms": 1910.43,'
    ' "mean_tpot_ms": 15.577, "median_tpot_ms": 15.35, "p99_tpot_ms": 17.55,'
    ' "mean_itl_ms": 25.86, "median_itl_ms": 26.24, "p99_itl_ms": 27.50,'
    ' "mean_e2el_ms": 2698.76, "median_e2el_ms": 2564.86, "p99_e2el_ms": 3810.19}'
)

FAKE_ENGINE = {"pid": 4242, "started_at": "2026-10-14T07:40:05",
               "uptime_s": 9999.0, "unit": "vllm-qwen38-fp8.service",
               "served_alias": "Qwen3.6-27B-FP8",
               "checkpoint": "/home/xuefeiz2/models/Qwen3.8-27B-FP8",
               "config_fingerprint": "e814454dbc4c64e8",
               "argv": ["/usr/bin/vllm", "serve", "/home/xuefeiz2/models/Qwen3.8-27B-FP8"]}


def clean_env_fp():
    # 真实不变量：监听 9070 的 pid 就是 VLLM::EngineCore 本人的 pid
    # （env_gate 按进程树把它认作"引擎自己"，不当外来者——见 env_gate.py
    #  process_tree_pids 的注释与 2026-10-14 SGLang 误判修复）。
    fp = {
        "ts": "2026-10-14T09:00:00",
        "engine": dict(FAKE_ENGINE),
        "gpu_apps": [{"pid": FAKE_ENGINE["pid"], "name": "VLLM::EngineCore",
                      "used_mib": 87098}],
        "host_mem": {"available_gib": 12.0},
        "swap_io": {"measured": True, "mib_per_s": 0.0},
        "restarts_today": 0,
        "cpu": {"measured": True, "foreign_cpu_pct": 5.0},
        "gauges": {"running": 0.0},
    }
    fp["env_fingerprint"] = EG.fingerprint(fp)
    return fp


def contaminated_env_fp():
    fp = clean_env_fp()
    fp["gpu_apps"] = fp["gpu_apps"] + [
        {"pid": 2129024, "name": "/home/x/.venv/bin/python", "used_mib": 3264}]
    fp["env_fingerprint"] = EG.fingerprint(fp)
    return fp


def no_model_env_fp():
    fp = clean_env_fp()
    fp["engine"] = None
    fp["env_fingerprint"] = EG.fingerprint(fp)
    return fp


# ───────────────────────── build_cmd ─────────────────────────

class TestBuildCmd:
    def spec(self, **kw):
        base = {"cell": "t_random_c1", "dataset_name": "random",
                "input_len": 2048, "output_len": 128, "num_prompts": 8}
        base.update(kw)
        return base

    def test_dataset_name_always_explicit(self):
        """"上游 vllm#24684：--dataset-path 不再隐含 sharegpt，永远显式给。"""
        cmd = B.build_cmd(self.spec(), model="Qwen3.6-27B-FP8",
                          tokenizer="/m/ckpt")
        assert "--dataset-name" in cmd
        assert cmd[cmd.index("--dataset-name") + 1] == "random"

    def test_dataset_name_required(self):
        with pytest.raises(ValueError, match="dataset_name"):
            B.build_cmd(self.spec(dataset_name=None), model="m", tokenizer="/t")

    def test_tokenizer_is_local_path_not_alias(self):
        """T0 教训：alias（Qwen3.6-27B-FP8）不能当 tokenizer 传给 transformers
        （零外网下 OSError）。永远用本地 checkpoint 路径。"""
        cmd = B.build_cmd(self.spec(), model="Qwen3.6-27B-FP8",
                          tokenizer="/home/xuefeiz2/models/Qwen3.8-27B-FP8")
        i = cmd.index("--tokenizer")
        assert cmd[i + 1] == "/home/xuefeiz2/models/Qwen3.8-27B-FP8"
        assert "Qwen3.6-27B-FP8" not in cmd[cmd.index("--tokenizer") + 1]
        # served alias 仍然只出现在 --model（API 请求用）
        assert cmd[cmd.index("--model") + 1] == "Qwen3.6-27B-FP8"

    def test_metric_and_save_flags(self):
        cmd = B.build_cmd(self.spec(), model="m", tokenizer="/t")
        assert cmd[cmd.index("--percentile-metrics") + 1] == B.PERCENTILE_METRICS
        assert "--ignore-eos" in cmd
        assert "--save-result" in cmd
        assert "--result-dir" in cmd and "--result-filename" in cmd
        assert cmd[cmd.index("--backend") + 1] == "openai-chat"
        assert cmd[cmd.index("--endpoint") + 1] == "/v1/chat/completions"
        assert cmd[cmd.index("--max-concurrency") + 1] == "1"


def test_basalt_config_resolves_checkpoint_and_alias(tmp_path):
    config = tmp_path / "basalt.json"
    config.write_text(json.dumps({"models": [{
        "model": "/models/Qwen4-35B-A3B-NVFP4.basalt",
        "alias": "Qwen3.6-27B-FP8",
    }]}))
    model, alias, path = EG._basalt_identity([
        "/opt/bin/basalt", "serve", "--config", str(config)])
    assert model == "/models/Qwen4-35B-A3B-NVFP4.basalt"
    assert alias == "Qwen3.6-27B-FP8"
    assert path == str(config)


def test_basalt_positional_model_does_not_become_config_flag(tmp_path):
    config = tmp_path / "basalt.json"
    config.write_text(json.dumps({"models": [{"model": "/models/q.basalt"}]}))
    assert EG._positional_model([
        "/opt/bin/basalt", "serve", "--config", str(config)]) is None

    def test_prefix_repetition_flags(self):
        cmd = B.build_cmd(self.spec(dataset_name="prefix_repetition"),
                          model="m", tokenizer="/t")
        assert "--prefix-repetition-prefix-len" in cmd
        assert "--prefix-repetition-num-prefixes" in cmd

    def test_custom_dataset_path_and_output_len(self):
        cmd = B.build_cmd(self.spec(dataset_name="custom",
                                    dataset_path="/tmp/x.jsonl",
                                    custom_output_len=128),
                          model="m", tokenizer="/t")
        assert cmd[cmd.index("--dataset-path") + 1] == "/tmp/x.jsonl"
        assert cmd[cmd.index("--custom-output-len") + 1] == "128"

    def test_request_rate_and_goodput(self):
        cmd = B.build_cmd(self.spec(request_rate="inf",
                                    goodput="ttft:500,request_latency:5000"),
                          model="m", tokenizer="/t")
        assert cmd[cmd.index("--request-rate") + 1] == "inf"
        i = cmd.index("--goodput")
        # 紧凑逗号形式必须拆成空格分隔的多个 argv 元素（parse_goodput 逐元素
        # split(":")，单元素 "ttft:500,request_latency:5000" 会 float() 失败）
        assert cmd[i + 1:i + 3] == ["ttft:500", "request_latency:5000"]

    def test_seed_passthrough(self):
        """prompt seed 轮换（§5.2）：防 prefix cache 冒充优化收益。"""
        cmd = B.build_cmd(self.spec(seed=7), model="m", tokenizer="/t")
        assert cmd[cmd.index("--seed") + 1] == "7"


# ───────────────────────── parse_result ─────────────────────────

class TestParseResult:
    def test_metric_mapping_matches_glossary(self):
        """GLOSSARY §5.1 映射表：output_throughput→aggregate；
        TPOT→per_req（体感）；median_itl→itl_p50；α←acceptance_rate。"""
        out = B.parse_result(T0_C1_RAW)
        assert out["aggregate_tok_s"] == 47.4          # 容量口径
        # per_req = 1000/mean_tpot = 64.2 tok/s（decode 体感，与内部 warm 同源）
        assert out["per_req_tok_s"] == 64.2
        assert out["itl_p50_ms"] == 26.24              # 跨配置唯一合法尺
        assert out["alpha"] == 0.684
        assert out["ttft_p50_ms"] == 439.64
        assert out["n_completed"] == 8
        assert out["n_failed"] == 0
        assert out["bench_raw"]["duration"] == 21.59   # 原文留档可重算

    def test_e2el_derived_tok_s(self):
        """文档口径：latency ÷ OSL 反推。1024/8=128 OSL；128*1000/2698.76≈47.4。"""
        out = B.parse_result(T0_C1_RAW)
        assert out["e2el_derived_tok_s"] == pytest.approx(47.4, abs=0.2)


# ───────────────────────── run_cell ─────────────────────────

class TestRunCell:
    spec = {"cell": "t_bench_c1", "dataset_name": "random",
            "input_len": 2048, "output_len": 128, "num_prompts": 8,
            "max_concurrency": 1}

    def _write_raw(self, tmp_path, raw):
        d = str(tmp_path / "results")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "t_bench_c1.json"), "w") as f:
            json.dump(raw, f)
        return d

    def test_contaminated_env_refused_without_numbers(self, monkeypatch, tmp_path):
        monkeypatch.setattr(B.EG, "collect", lambda: contaminated_env_fp())
        cell = B.run_cell(self.spec, result_dir=str(tmp_path))
        assert cell["verdict"] == "REFUSED"
        assert "aggregate_tok_s" not in cell and "per_req_tok_s" not in cell
        assert "2129024" in cell["reason"]

    def test_no_model_refused(self, monkeypatch, tmp_path):
        monkeypatch.setattr(B.EG, "collect", lambda: no_model_env_fp())
        cell = B.run_cell(self.spec, result_dir=str(tmp_path))
        assert cell["verdict"] == "REFUSED"
        assert "没有可测对象" in cell["reason"]

    def test_success_path(self, monkeypatch, tmp_path):
        monkeypatch.setattr(B.EG, "collect", lambda: clean_env_fp())
        monkeypatch.setattr(B, "engine_version", lambda port=9070: "0.21.0")
        monkeypatch.setattr(B, "driver_version", lambda: "580.65.06")
        d = self._write_raw(tmp_path, T0_C1_RAW)

        def fake_run(cmd, **kw):
            assert B.shim_dir() not in kw["env"].get("PYTHONPATH", "")  # 无 shim
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        monkeypatch.setattr(B.subprocess, "run", fake_run)
        cell = B.run_cell(self.spec, env_fp=clean_env_fp(),
                          result_dir=d)
        assert cell["verdict"] == "OK"
        assert cell["per_req_tok_s"] == 64.2
        assert cell["aggregate_tok_s"] == 47.4
        assert cell["result_path"].endswith("t_bench_c1.json")
        # §5.4 身份六字段必须自动补齐
        ident = cell["identity"]
        assert ident["checkpoint"] == "/home/xuefeiz2/models/Qwen3.8-27B-FP8"
        assert ident["config_fingerprint"] == "e814454dbc4c64e8"
        assert ident["engine_version"] == "0.21.0"
        assert ident["driver_version"] == "580.65.06"
        assert ident["warm"] is True
        assert ident["engine_pid"] == 4242
        assert ident["engine_started_at"] == "2026-10-14T07:40:05"

    def test_returncode_nonzero_is_hard_fail(self, monkeypatch, tmp_path):
        def fake_run(cmd, **kw):
            return type("R", (), {"returncode": 1, "stdout": "",
                                  "stderr": "Traceback ... OSError"})()
        monkeypatch.setattr(B.subprocess, "run", fake_run)
        cell = B.run_cell(self.spec, env_fp=clean_env_fp(),
                          result_dir=str(tmp_path))
        assert cell["verdict"] == "HARD-FAIL"
        assert cell["bench_returncode"] == 1
        assert "OSError" in cell["bench_stderr_tail"]

    def test_missing_result_json_is_hard_fail(self, monkeypatch, tmp_path):
        monkeypatch.setattr(B.subprocess, "run",
                            lambda cmd, **kw: type("R", (), {
                                "returncode": 0, "stdout": "", "stderr": ""})())
        cell = B.run_cell(self.spec, env_fp=clean_env_fp(),
                          result_dir=str(tmp_path))
        assert cell["verdict"] == "HARD-FAIL"
        assert "result JSON" in cell["reason"]

    def test_timeout_is_hard_fail(self, monkeypatch, tmp_path):
        def fake_run(cmd, **kw):
            raise B.subprocess.TimeoutExpired(cmd, 900)
        monkeypatch.setattr(B.subprocess, "run", fake_run)
        cell = B.run_cell(self.spec, env_fp=clean_env_fp(),
                          result_dir=str(tmp_path))
        assert cell["verdict"] == "HARD-FAIL"
        assert "超时" in cell["reason"]

    def test_failed_requests_are_hard_fail(self, monkeypatch, tmp_path):
        raw = dict(T0_C1_RAW)
        raw["failed"] = 2
        d = self._write_raw(tmp_path, raw)
        monkeypatch.setattr(B, "engine_version", lambda port=9070: "0.21.0")
        monkeypatch.setattr(B, "driver_version", lambda: "580.65.06")
        monkeypatch.setattr(B.subprocess, "run",
                            lambda cmd, **kw: type("R", (), {
                                "returncode": 0, "stdout": "", "stderr": ""})())
        cell = B.run_cell(self.spec, env_fp=clean_env_fp(), result_dir=d)
        assert cell["verdict"] == "HARD-FAIL"
        assert cell["n_failed"] == 2


# ─────────────────── 长上下文红线（vllm#39963） ───────────────────

class TestLongCtxGuard:
    def _raw(self):
        raw = dict(T0_C1_RAW)
        raw["median_ttft_ms"] = 80000.0   # 长 ctx 冷 prefill：不该判 SLOW-TTFT
        return raw

    def test_50k_plus_concurrency_refused(self, monkeypatch, tmp_path):
        """≥50K ctx + c>1 + 无 shim = 客户端伪影（上游 vllm#39963），拒跑。"""
        spec = {"cell": "t_170k_c4", "dataset_name": "custom",
                "input_len_est": 167694, "num_prompts": 4, "max_concurrency": 4}
        monkeypatch.setattr(B.EG, "collect", lambda: clean_env_fp())
        cell = B.run_cell(spec, env_fp=clean_env_fp(), result_dir=str(tmp_path))
        assert cell["verdict"] == "REFUSED"
        assert "39963" in cell["reason"]
        assert "aggregate_tok_s" not in cell

    def test_50k_plus_concurrency1_allowed(self, monkeypatch, tmp_path):
        spec = {"cell": "t_170k_c1", "dataset_name": "custom",
                "input_len_est": 167694, "num_prompts": 1, "max_concurrency": 1}
        d = str(tmp_path / "r")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "t_170k_c1.json"), "w") as f:
            json.dump(self._raw(), f)
        monkeypatch.setattr(B, "engine_version", lambda port=9070: "0.21.0")
        monkeypatch.setattr(B, "driver_version", lambda: "580.65.06")
        monkeypatch.setattr(B.subprocess, "run",
                            lambda cmd, **kw: type("R", (), {
                                "returncode": 0, "stdout": "", "stderr": ""})())
        cell = B.run_cell(spec, env_fp=clean_env_fp(), result_dir=d)
        assert cell["verdict"] == "OK"

    def test_50k_plus_concurrency_with_shim_allowed_and_injects_pythonpath(
            self, monkeypatch, tmp_path):
        """T4：long_ctx_shim=True 时并发合法，且 PYTHONPATH 必须插入垫片目录。"""
        spec = {"cell": "t_170k_c4_shim", "dataset_name": "custom",
                "input_len_est": 167694, "num_prompts": 4, "max_concurrency": 4,
                "long_ctx_shim": True}
        d = str(tmp_path / "r")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "t_170k_c4_shim.json"), "w") as f:
            json.dump(self._raw(), f)
        monkeypatch.setattr(B, "engine_version", lambda port=9070: "0.21.0")
        monkeypatch.setattr(B, "driver_version", lambda: "580.65.06")
        seen = {}

        def fake_run(cmd, **kw):
            seen["pp"] = kw["env"]["PYTHONPATH"]
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        monkeypatch.setattr(B.subprocess, "run", fake_run)
        cell = B.run_cell(spec, env_fp=clean_env_fp(), result_dir=d)
        assert cell["verdict"] == "OK"
        assert seen["pp"].split(os.pathsep)[0] == B.shim_dir()

    def test_below_50k_concurrency_not_blocked(self, monkeypatch, tmp_path):
        spec = {"cell": "t_32k_c4", "dataset_name": "random",
                "input_len": 32768, "output_len": 128,
                "num_prompts": 8, "max_concurrency": 4}
        d = str(tmp_path / "r")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "t_32k_c4.json"), "w") as f:
            json.dump(T0_C1_RAW, f)
        monkeypatch.setattr(B, "engine_version", lambda port=9070: "0.21.0")
        monkeypatch.setattr(B, "driver_version", lambda: "580.65.06")
        monkeypatch.setattr(B.subprocess, "run",
                            lambda cmd, **kw: type("R", (), {
                                "returncode": 0, "stdout": "", "stderr": ""})())
        cell = B.run_cell(spec, env_fp=clean_env_fp(), result_dir=d)
        assert cell["verdict"] == "OK"


class TestShimEnv:
    def test_bench_env_prepends_shim_dir(self):
        env = B.bench_env(long_ctx_shim=True)
        assert env["PYTHONPATH"].split(os.pathsep)[0] == B.shim_dir()

    def test_bench_env_without_shim_untouched(self):
        env = B.bench_env(long_ctx_shim=False)
        assert B.shim_dir() not in (env.get("PYTHONPATH") or "")


class TestIdentityFields:
    def test_six_fields_present(self, monkeypatch):
        monkeypatch.setattr(B, "engine_version", lambda port=9070: "0.21.0")
        monkeypatch.setattr(B, "driver_version", lambda: "580.65.06")
        ident = B.identity_fields(FAKE_ENGINE)
        for k in ("checkpoint", "engine_cmdline", "config_fingerprint",
                  "engine_version", "warm", "engine_pid", "engine_started_at"):
            assert k in ident
        assert ident["warm"] is True
        cold = dict(FAKE_ENGINE, uptime_s=10.0)
        assert B.identity_fields(cold)["warm"] is False

    def test_resolve_tokenizer_prefers_checkpoint(self):
        assert B.resolve_tokenizer(FAKE_ENGINE) == FAKE_ENGINE["checkpoint"]
        assert B.resolve_tokenizer(None, override="/x") == "/x"
        # 没有引擎身份时退回默认，绝不返回 alias
        assert "Qwen3.6-27B-FP8" not in B.resolve_tokenizer(None)
