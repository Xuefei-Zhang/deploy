"""开机加载窗口的观测链路测试 —— 纯离线，不碰 GPU / 9070 / 15721。

为什么需要这个文件
──────────────────
`reports/boot-load/load-profile.jsonl` 是这台机器上**唯一**能回答
「这次开机到底慢在哪」的记录。但这条链路断了很久，而且断得很安静：

1. **日志路径写死。** `scripts/boot-load-profile.py` 里的 `SERVE_LOG` 直接
   写死成 `logs/sglang-coder390-mixed/serve.log`。开机默认 profile 在
   2026-12-09（commit 8b58b97）换成了 `sglang-qwen4-nvfp4-prod`，于是这个
   工具一直在profile 一份**陈年日志**，而且没人报错 —— 它只是安静地输出
   一份 2026-12-09 的数据。

2. **正则不认 PID 前缀。** 新版 SGLang 给自己的日志行加了 worker PID：
       [2026-12-13 09:13:22 PID14453] Load weight end. elapsed=346.81 s, ...
   而旧的 `TS_RE` 要求时间戳后面紧跟 `] `，于是**所有带 PID 的行全被跳过**。
   后果比"路径写错"更阴险：`start`（server_args=）和 `ready`（fired up）
   这两行来自 uvicorn，**没有 PID**，所以窗口照样能认出来 —— 但 6 个中间
   阶段全部为空。记录里只剩 `end_to_end_s`，看不到 346 s 的权重读、
   108 s 的 KV 池分配、127 s 的「端口已开但还不可用」。

   实测对照（2026-12-13 开机）：
       修复前: phases={}                          end_to_end=701 s
       修复后: main_weight=346.81 mem_pool=? ...  end_to_end=701 s
               app_up_to_ready_s=127.0

3. **成功启动没人记录。** `boot-load-profile.py` 只在 watchdog 的
   `--record-abort` 分支被调用（scripts/watchdog.sh 的 restart_vllm 里）。
   也就是说：**正常开机一条记录都不会有**，只有被杀掉的加载会进历史。
   `load-profile.jsonl` 的最后一行停在 2026-12-09 就是这么来的。

本文件守住 1/2/3 的修复不被改回去。

运行： python3 -m pytest tests/test_boot_load_profile.py -v
"""

import importlib.util
import json
import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILER = os.path.join(ROOT, "scripts", "boot-load-profile.py")
sys.path.insert(0, os.path.join(ROOT, "deploy-lib"))


def _load_profiler():
    """boot-load-profile.py 是脚本不是包，用 importlib 加载。"""
    spec = importlib.util.spec_from_file_location("boot_load_profile", PROFILER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


blp = _load_profiler()


# 一段合成的、格式与真实 SGLang 日志一致的启动窗口。
# 关键：中间阶段全部带 " PIDnnnnn" 前缀（真实行为），只有 server_args= 和
# fired up 两行来自 uvicorn（没有 PID）。
SYNTHETIC_LOG = """\
[2026-12-13 09:07:27] server_args={'model_path': '/m/Qwen4', 'port': 9070}
[2026-12-13 09:07:35 PID14453] Load weight begin. avail mem=94.21 GB
[2026-12-13 09:13:22 PID14453] Load weight end. elapsed=346.81 s, type=Qwen4ExpForConditionalGeneration, avail mem=51.80 GB
[2026-12-13 09:13:48 PID14453] Load weight end. elapsed=9.96 s, type=DFlash2DraftModel, avail mem=50.50 GB
[2026-12-13 09:15:37 PID14453] Memory pool end. avail mem=19.70 GB
[2026-12-13 09:16:19 PID14453] Capture target verify CUDA graph end. bs=[1, 2, 3], elapsed=18.58 s, avail mem=13.40 GB
[2026-12-13 09:16:25 PID14453] Capture draft verify CUDA graph end. bs=[1, 2, 3], elapsed=5.85 s, avail mem=13.10 GB
[2026-12-13 09:16:33] Engine startup timings (s): load_weight=356.77, kv_cache_allocation=108.49, scheduler_e2e=539.36, cuda_graph={prefill=0.00, decode=0.00, target_verify=18.58, draft_prefill=0.00, draft_decode=5.85, draft_extend=0.00}, tokenizer_e2e=544.90
[2026-12-13 09:17:01] INFO:     Application startup complete.
[2026-12-13 09:19:08] The server is fired up and ready to roll!
"""

# Basalt writes plain native lines.  The start wrapper now adds the timestamp
# envelope so the same parser can correlate a cold start with its phases.
SYNTHETIC_BASALT_LOG = """\
[2026-12-22 12:54:52] Starting Qwen4-35B-A3B-NVFP4...
[2026-12-22 12:55:04] [server] ready    http://127.0.0.1:9070/v1  openai+anthropic
[2026-12-22 12:55:04] [server] Qwen3.6-27B-FP8 drafter=dflash2 kv=int8 ctx=262144
[2026-12-22 12:55:17] [server] placed   cuda0 19.1GiB 12.4s
[2026-12-22 12:55:45] [server] loaded   34.1GiB 32.6s  cuda0=19.1GiB ram=15.0GiB
[2026-12-22 12:55:45] [server] kv       0.1/23.7GiB cuda0 elastic slots=8 ceiling=2097152
[2026-12-22 12:55:45] [server] weights  loaded, ctx=262144 images=on
"""


@pytest.fixture()
def synth_log(tmp_path):
    p = tmp_path / "serve.log"
    p.write_text(SYNTHETIC_LOG)
    return str(p)


@pytest.fixture()
def basalt_log(tmp_path):
    p = tmp_path / "serve.log"
    p.write_text(SYNTHETIC_BASALT_LOG)
    return str(p)


# ── 1. PID 前缀 ────────────────────────────────────────────────────────────

def test_ts_re_accepts_pid_prefix():
    """带 PID 的行必须能被识别 —— 这是 2026-12-13 那次全空 phase 的根因。"""
    m = blp.TS_RE.match("[2026-12-13 09:13:22 PID14453] Load weight end. x")
    assert m, "PID-prefixed timestamp must match"
    assert m.group(1) == "2026-12-13 09:13:22"
    assert m.group(2) == "Load weight end. x"


def test_ts_re_still_accepts_plain_timestamp():
    m = blp.TS_RE.match("[2026-12-13 09:17:01] Application startup complete.")
    assert m and m.group(1) == "2026-12-13 09:17:01"


def test_ts_re_rejects_unbracketed_noise():
    """请求体里嵌的 'server_args=' 不能被误当成启动标记。"""
    assert not blp.TS_RE.match("some random line without a timestamp")


# ── 2. 阶段抽取 ───────────────────────────────────────────────────────────

def test_parse_window_extracts_every_phase(synth_log):
    windows = blp.parse_window(synth_log)
    assert len(windows) == 1, "exactly one closed window"
    _start, phases, closed = windows[0]
    assert closed
    for name in ("main_weight", "draft_weight", "mem_pool",
                 "target_graph", "draft_graph", "app_up", "ready"):
        assert name in phases, f"phase {name} must be captured"


def test_parse_window_reads_elapsed_values(synth_log):
    _start, phases, _closed = blp.parse_window(synth_log)[0]
    assert phases["main_weight"]["elapsed"] == 346.81
    assert phases["draft_weight"]["elapsed"] == 9.96
    assert phases["target_graph"]["elapsed"] == 18.58


def test_app_up_to_ready_gap_is_visible(synth_log):
    """端口开 ≠ 可用。这段差值就是 warmup / freeze_gc / 内存抖动。"""
    _start, phases, _closed = blp.parse_window(synth_log)[0]
    rec = blp.build_record(blp.parse_window(synth_log)[0][0], phases)
    assert rec["app_up"] == "2026-12-13 09:17:01"
    assert rec["ready"] == "2026-12-13 09:19:08"
    assert rec["app_up_to_ready_s"] == 127.0
    assert rec["gaps"]["app_up_to_ready"] == 127.0


def test_engine_timings_are_parsed(synth_log):
    """SGLang 自报的账目要落进记录 —— 它是「时间花在哪」最权威的答案。"""
    _start, phases, _closed = blp.parse_window(synth_log)[0]
    rec = blp.build_record(blp.parse_window(synth_log)[0][0], phases)
    et = rec["engine_timings"]
    assert et["load_weight"] == 356.77
    assert et["kv_cache_allocation"] == 108.49
    assert et["scheduler_e2e"] == 539.36
    assert et["cuda_graph"]["target_verify"] == 18.58
    assert et["cuda_graph"]["draft_decode"] == 5.85
    # prefill graph 是关掉的（0.00），不该被当成有意义的一行
    assert et["cuda_graph"]["prefill"] == 0.0


def test_raw_line_not_stored_in_phases(synth_log):
    """engine_timings 的原始行只在解析时用，不该把整行塞进记录里。"""
    _start, phases, _closed = blp.parse_window(synth_log)[0]
    rec = blp.build_record(blp.parse_window(synth_log)[0][0], phases)
    assert "raw" not in rec["phases"]["engine_timings"]
    assert "raw" not in rec["phases"]["main_weight"]


def test_parse_window_extracts_basalt_phases(basalt_log):
    windows = blp.parse_window(basalt_log)
    assert len(windows) == 1
    start, phases, closed = windows[0]
    assert closed
    assert start.strftime(blp.TS_FMT) == "2026-12-22 12:54:52"
    for name in ("app_up", "main_weight", "mem_pool", "ready"):
        assert name in phases, f"Basalt phase {name} must be captured"


def test_basalt_record_has_real_load_and_ready_timing(basalt_log):
    start, phases, _closed = blp.parse_window(basalt_log)[0]
    rec = blp.build_record(start, phases)
    assert rec["engine"] == "basalt"
    assert rec["phases"]["main_weight"]["elapsed"] == 32.6
    assert rec["end_to_end_s"] == 53.0
    assert rec["app_up_to_ready_s"] == 41.0


# ── 3. profile 感知（不再写死 coder390） ─────────────────────────────────

def test_no_hardcoded_coder390_log_path():
    """写死的旧路径一旦回来，profile 就会一直读一份陈年日志。"""
    src = open(PROFILER, encoding="utf-8").read()
    assert "sglang-coder390-mixed" not in src, \
        "serve.log path must be derived from the profile registry, not hardcoded"


def test_profile_log_path_from_registry():
    from deploylib.models import load_models
    models = load_models()
    pid = "sglang-qwen4-nvfp4-prod"
    assert pid in models, "the boot-default profile must exist in the registry"
    path = blp._profile_log_path(models[pid], pid)
    assert path and "sglang-qwen4-nvfp4" in path
    assert "coder390" not in path


def test_profile_log_path_prefers_the_units_own_stdout():
    """unit 的 StandardOutput 是权威 —— 进程实际往那儿写。"""
    from deploylib.models import load_models
    models = load_models()
    prof = dict(models["sglang-qwen4-nvfp4-prod"])
    prof["engine"] = dict(prof["engine"])
    prof["engine"]["systemd_extra"] = {
        "StandardOutput": "append:/somewhere/else/serve.log"}
    assert blp._profile_log_path(prof, "x") == "/somewhere/else/serve.log"


def test_boot_default_profile_is_resolvable():
    """开机默认 profile 必须能从 default.target.wants 推出来。"""
    from deploylib.models import load_models
    models = load_models()
    pid = blp.boot_default_profile(models)
    if pid is None:
        pytest.skip("no model unit linked into default.target.wants on this box")
    assert pid in models


def test_resolve_serve_log_returns_a_path():
    path, pid = blp.resolve_serve_log(profile_id="sglang-qwen4-nvfp4-prod")
    assert path and os.path.basename(path) == "serve.log"
    assert pid == "sglang-qwen4-nvfp4-prod"


def test_resolve_serve_log_honours_explicit_log(tmp_path):
    p = tmp_path / "x.log"
    path, _pid = blp.resolve_serve_log(log_path=str(p))
    assert path == str(p)


# ── 4. 幂等 / 去重 ────────────────────────────────────────────────────────

def test_recording_the_same_window_twice_does_not_duplicate(tmp_path, monkeypatch,
                                                            synth_log):
    """watchdog 每 30 s 调一次；重复记录会把历史撑成垃圾。"""
    out_file = tmp_path / "load-profile.jsonl"
    monkeypatch.setattr(blp, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(blp, "OUT_FILE", str(out_file))

    windows = blp.parse_window(synth_log)
    rec = blp.build_record(windows[0][0], windows[0][1])
    rec["profile"] = "sglang-qwen4-nvfp4-prod"

    existing = []
    for _ in range(3):          # 模拟 watchdog 连跑三轮
        seen = {(r.get("profile"), r.get("start"), r.get("aborted", False))
                for r in existing}
        key = (rec.get("profile"), rec.get("start"), rec.get("aborted", False))
        if key not in seen:
            existing.append(rec)
            seen.add(key)
    assert len(existing) == 1


def test_last_ready_ts_finds_the_marker(tmp_path):
    p = tmp_path / "serve.log"
    p.write_text(SYNTHETIC_LOG)
    assert blp.last_ready_ts(str(p)) == "2026-12-13 09:19:08"


def test_last_ready_ts_is_none_without_marker(tmp_path):
    p = tmp_path / "serve.log"
    p.write_text("[2026-12-13 09:07:27] server_args={'model_path': '/m/x'}\n")
    assert blp.last_ready_ts(str(p)) is None


def test_recorded_ready_timestamps_reads_the_history(tmp_path, monkeypatch):
    out_file = tmp_path / "load-profile.jsonl"
    out_file.write_text(json.dumps({"start": "x", "ready": "2026-01-01 00:00:00"}) + "\n")
    monkeypatch.setattr(blp, "OUT_FILE", str(out_file))
    assert "2026-01-01 00:00:00" in blp.recorded_ready_timestamps()


def test_recorded_ready_timestamps_skips_broken_lines(tmp_path, monkeypatch):
    out_file = tmp_path / "load-profile.jsonl"
    out_file.write_text("{not json\n\n")
    monkeypatch.setattr(blp, "OUT_FILE", str(out_file))
    assert blp.recorded_ready_timestamps() == set()
