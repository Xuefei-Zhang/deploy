"""开机阶段可观测（deploylib/bootphase）测试 —— 纯离线，不碰 GPU / 9070。

为什么需要这个文件
──────────────────
一次冷启动 10–12 分钟。原来这段时间里**什么都看不到**：`deploy status`
只会说 running（进程在，但还远没到能干活），journal 里全是 SGLang 原始日志。
运维想知道「还差多久」「卡在哪一段」，只能自己翻 400 MB 的 serve.log。

bootphase 把 serve.log 尾部解析成「当前阶段 + 已耗时 + 预计剩余」。这个文件
守住两件容易悄悄坏掉的事：

1. **阶段识别不能被日志格式漂移打瞎。** 新版 SGLang 给日志行加了
   ` PID12345` 前缀，正则不认它就会让所有阶段标记消失（boot-load-profile.py
   已经踩过这个坑，见 tests/test_boot_load_profile.py）。
2. **ETA 不能算错。** 早先的实现减掉了各阶段自身的耗时、把「当前阶段」
   当成「已完成的阶段」，两头都错：一个阶段卡住时 ETA 会显示为 0。

运行： python3 -m pytest tests/test_boot_phase.py -v
"""

import os
import sys
from datetime import datetime

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "deploy-lib"))

from deploylib import bootphase as bp  # noqa: E402

LOG = """\
[2026-12-13 09:07:27] server_args={'model_path': '/m/Qwen4', 'port': 9070}
[2026-12-13 09:07:35 PID14453] Load weight begin. avail mem=94.21 GB
[2026-12-13 09:13:22 PID14453] Load weight end. elapsed=346.81 s, type=Qwen4ExpForConditionalGeneration, avail mem=51.80 GB
[2026-12-13 09:13:48 PID14453] Load weight end. elapsed=9.96 s, type=DFlash2DraftModel, avail mem=50.50 GB
[2026-12-13 09:15:37 PID14453] Memory pool end. avail mem=19.70 GB
[2026-12-13 09:16:19 PID14453] Capture target verify CUDA graph end. bs=[1], elapsed=18.58 s
[2026-12-13 09:16:25 PID14453] Capture draft verify CUDA graph end. bs=[1], elapsed=5.85 s
[2026-12-13 09:16:33] Engine startup timings (s): load_weight=356.77
[2026-12-13 09:17:01] INFO:     Application startup complete.
[2026-12-13 09:19:08] The server is fired up and ready to roll!
"""

BASALT_LOG = """\
[2026-12-22 12:54:52] Starting Qwen4-35B-A3B-NVFP4...
[2026-12-22 12:55:04] [server] ready    http://127.0.0.1:9070/v1  openai+anthropic
[2026-12-22 12:55:45] [server] loaded   34.1GiB 32.6s  cuda0=19.1GiB ram=15.0GiB
[2026-12-22 12:55:45] [server] kv       0.1/23.7GiB cuda0 elastic slots=8 ceiling=2097152
"""


@pytest.fixture()
def log(tmp_path):
    p = tmp_path / "serve.log"
    p.write_text(LOG)
    return str(p)


@pytest.fixture()
def basalt_log(tmp_path):
    p = tmp_path / "basalt.log"
    p.write_text(BASALT_LOG)
    return str(p)


def at(hhmmss):
    return datetime.strptime(f"2026-12-13 {hhmmss}", "%Y-%m-%d %H:%M:%S")


def basalt_at(hhmmss):
    return datetime.strptime(f"2026-12-22 {hhmmss}", "%Y-%m-%d %H:%M:%S")


# ── 阶段识别 ──────────────────────────────────────────────────────────────

def test_missing_log_is_not_a_loading_window(tmp_path):
    assert bp.read_boot_phase(str(tmp_path / "nope.log")) is None


def test_completed_window_is_not_loading(log):
    """ready 之后就叫「已完成」，不是「正在加载」。"""
    assert bp.read_boot_phase(log, now=at("09:20:00")) is None


def test_no_window_before_start(log):
    assert bp.read_boot_phase(log, now=at("09:07:00")) is None


def test_pid_prefixed_markers_are_recognised(log):
    """Load weight end / Memory pool end 这些行带 PID，必须能认出来。"""
    info = bp.read_boot_phase(log, now=at("09:14:00"))
    assert info is not None
    # 09:13:48 刚读完草稿 → 现在在做 KV 内存池
    assert info["last_marker"] == "draft_weight"
    assert info["phase"] == "mem_pool"


def test_current_phase_is_the_next_segment(log):
    """「当前阶段」= 最后一个标记之后该做的那段。"""
    info = bp.read_boot_phase(log, now=at("09:08:00"))
    assert info["last_marker"] == "start"
    assert info["phase"] == "main_weight"
    assert info["phase_label"] == "权重读取"


def test_elapsed_is_time_since_last_marker(log):
    """elapsed 回答的是「这一段已经卡了多久」。"""
    info = bp.read_boot_phase(log, now=at("09:13:40"))
    assert info["last_marker_ts"] == "2026-12-13 09:13:22"
    assert info["elapsed_s"] == 18.0


def test_total_elapsed_is_since_window_start(log):
    info = bp.read_boot_phase(log, now=at("09:13:40"))
    assert info["window_start"] == "2026-12-13 09:07:27"
    assert info["total_elapsed_s"] == 373.0


def test_future_markers_are_ignored(log):
    """回放 / 时钟漂移时，日志里"未来"的标记不能污染当前判断。"""
    info = bp.read_boot_phase(log, now=at("09:14:00"))
    assert info["last_marker"] == "draft_weight"   # 不能是 09:19:08 的 ready


def test_app_up_marks_port_open_not_usable(log):
    """端口开了不等于能用了 —— 这一段是 2026-12-13 那 127 s 的关键。"""
    info = bp.read_boot_phase(log, now=at("09:18:00"))
    assert info["last_marker"] == "app_up"
    assert info["phase"] == "ready"
    assert info["elapsed_s"] == 59.0


def test_basalt_loading_phase_is_visible(basalt_log):
    info = bp.read_boot_phase(basalt_log, now=basalt_at("12:55:30"))
    assert info is not None
    assert info["last_marker"] == "app_up"
    assert info["phase"] == "main_weight"


def test_basalt_kv_phase_is_visible(basalt_log):
    info = bp.read_boot_phase(basalt_log, now=basalt_at("12:55:50"))
    assert info is not None
    assert info["last_marker"] == "mem_pool"
    assert info["phase"] == "ready"


# ── ETA ───────────────────────────────────────────────────────────────────

def test_history_segment_medians(tmp_path, monkeypatch):
    hist = tmp_path / "load-profile.jsonl"
    hist.write_text(
        '{"start":"a","aborted":false,"end_to_end_s":100,"gaps":'
        '{"start_to_main_weight":50,"main_weight_to_draft_weight":10,'
        '"draft_weight_to_mem_pool":20,"mem_pool_to_target_graph":5,'
        '"target_graph_to_draft_graph":5,"draft_graph_to_app_up":5,'
        '"app_up_to_ready":5}}\n')
    monkeypatch.setattr(bp, "HISTORY_FILE", str(hist))
    meds = bp.history_segment_medians(str(hist))
    assert meds["main_weight"] == 50
    assert meds["mem_pool"] == 20
    assert meds["ready"] == 5


def test_eta_includes_the_current_segment(tmp_path, monkeypatch):
    """正在执行的这一段本身也要算进剩余时间，否则卡住时 ETA 会显示 0。"""
    hist = tmp_path / "load-profile.jsonl"
    hist.write_text(
        '{"start":"a","aborted":false,"end_to_end_s":100,"gaps":'
        '{"start_to_main_weight":50,"main_weight_to_draft_weight":10,'
        '"draft_weight_to_mem_pool":20,"mem_pool_to_target_graph":5,'
        '"target_graph_to_draft_graph":5,"draft_graph_to_app_up":5,'
        '"app_up_to_ready":5}}\n')
    monkeypatch.setattr(bp, "HISTORY_FILE", str(hist))
    # 现在在做 draft_weight：还剩 draft_weight(10) + mem_pool(20) + ... + ready(5)
    eta = bp.estimate_eta("draft_weight", str(hist))
    assert eta == 10 + 20 + 5 + 5 + 5 + 5
    # 已经做到最后一段 → 只剩最后那 5 s
    assert bp.estimate_eta("ready", str(hist)) == 5


def test_eta_is_none_without_history(tmp_path):
    hist = tmp_path / "empty.jsonl"
    hist.write_text("")
    assert bp.estimate_eta("main_weight", str(hist)) is None


def test_aborted_records_are_not_used_for_medians(tmp_path):
    """被杀掉的加载不代表正常耗时，不能进基准。"""
    hist = tmp_path / "h.jsonl"
    hist.write_text('{"start":"a","aborted":true,"gaps":{"start_to_main_weight":9999}}\n')
    assert bp.history_segment_medians(str(hist)) == {}


def test_eta_from_real_history_has_the_known_stall():
    """真实历史里 app_up→ready 那一段（中位数 ~127 s）必须进 ETA。"""
    meds = bp.history_segment_medians()
    if "ready" not in meds:
        pytest.skip("no history on this box")
    assert meds["ready"] > 0, "the port-open→usable segment must be visible"


# ── 展示 ──────────────────────────────────────────────────────────────────

def test_format_phase_line_mentions_stage_and_eta(log):
    info = bp.read_boot_phase(log, now=at("09:08:00"))
    line = bp.format_phase_line(info)
    assert "权重读取" in line
    assert "预计剩余" in line
    assert "已 " in line


def test_fmt_dur():
    assert bp.fmt_dur(None) == "—"
    assert bp.fmt_dur(45) == "45s"
    assert bp.fmt_dur(125) == "2m05s"
    assert bp.fmt_dur(3725) == "1h02m"


def test_deploy_status_phase_line_helper_is_safe():
    """deploy CLI 的那个包装函数对未知 profile 必须安静返回 None。"""
    import importlib.machinery
    import importlib.util
    path = os.path.join(ROOT, "model-deploy", "deploy")
    loader = importlib.machinery.SourceFileLoader("deploy_cli", path)
    spec = importlib.util.spec_from_loader("deploy_cli", loader)
    cli = importlib.util.module_from_spec(spec)
    loader.exec_module(cli)
    assert cli._boot_phase_line("no-such-profile-xyz") is None
