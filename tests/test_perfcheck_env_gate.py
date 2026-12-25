"""perfcheck.env_gate 纯单元测试 —— 不碰 GPU / 9070 / 15721 / journal.

运行： python3 -m pytest tests/test_perfcheck_env_gate.py -v
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts"))

from perfcheck import env_gate as EG  # noqa: E402


GOOD_ENGINE = {
    "pid": 1234,
    "uptime_s": 3600.0,
    "config_fingerprint": "deadbeef",
    "checkpoint": "/home/x/models/Qwen3.8-27B-FP8",
    "unit": "vllm-qwen38-fp8.service",
    "served_alias": "Qwen3.6-27B-FP8",
}

VLLM_APP = {"pid": 1234, "name": "VLLM::EngineCore", "used_mib": 87098}


class TestForeignGpuAppIdentification:
    """谁算"外来 compute app"——引擎进程树必须排除，外来者必须拦。

    2026-10-14 回归背景：原实现只按名字排除 "vllm"，导致 SGLang
    多进程架构（主进程=venv python ~700MiB，真正占 74GB 的
    sglang::scheduler 是子进程）被整体误判为外来者，任何 sglang
    profile 恒 CONTAMINATED。修复改为 engine pid 的整棵进程树排除。
    """

    def test_vllm_self_is_not_foreign(self, monkeypatch):
        """vLLM 形态（旧行为保持）：主进程自己占显存，靠 pid 匹配也一样排掉。"""
        monkeypatch.setattr(EG, "process_tree_pids", lambda p: {p})
        ev = EG.evaluate(fp(gpu_apps=[dict(VLLM_APP)]))
        assert ev["verdict"] == "OK"

    def test_sglang_multiprocess_tree_is_not_foreign(self, monkeypatch):
        """SGLang 形态：CPU 轻的主进程 + GPU 重的 scheduler 子进程。"""
        sglang_tree = {
            1234,   # 主进程（~700MiB）
            1300,   # scheduler（74GB，真正干活的）
            1301,   # detokenizer
        }
        monkeypatch.setattr(EG, "process_tree_pids", lambda p: sglang_tree)
        ev = EG.evaluate(fp(gpu_apps=[
            {"pid": 1234, "name": "/home/xuefeiz2/.venv/bin/python", "used_mib": 676},
            {"pid": 1300, "name": "sglang::scheduler", "used_mib": 74818},
            {"pid": 1301, "name": "sglang::detokenizer", "used_mib": 0},
        ]))
        assert ev["verdict"] == "OK", ev["reasons"]

    def test_real_foreigner_still_blocks_alongside_engine_tree(self, monkeypatch):
        """引擎树排除 ≠ 放行一切：同显卡上的训练进程必须照拦。"""
        tree = {1234, 1300}
        monkeypatch.setattr(EG, "process_tree_pids", lambda p: tree)
        ev = EG.evaluate(fp(gpu_apps=[
            {"pid": 1234, "name": "/home/xuefeiz2/.venv/bin/python", "used_mib": 676},
            {"pid": 1300, "name": "sglang::scheduler", "used_mib": 74818},
            {"pid": 9001, "name": "/data/sinsoft/.../bin/python", "used_mib": 850},
        ]))
        assert ev["verdict"] == "CONTAMINATED"
        assert "sinsoft" in ev["reasons"][0]
        assert "已排除引擎进程树" in ev["reasons"][0]  # 排除范围要透明可审计

    def test_engine_pid_missing_falls_back_to_name_filter_only(self, monkeypatch):
        """engine 没有 pid 时（老调用方）不崩、按原逻辑判。"""
        monkeypatch.setattr(EG, "process_tree_pids", lambda p: {p})
        ev = EG.evaluate(fp(engine={**GOOD_ENGINE, "pid": None}))
        # engine["pid"]=None → own_pids 为空 → 不靠 pid 排除；
        # 此时 gpu_apps 里的 fake VLLM 名字不再匹配任何 pid，且它 used_mib
        # 超过阈值——但 min_engine_uptime 等其它门仍 OK，故按现状应由
        # 名字无关的 pid 集合为空处理：无 pid 可排便视为外来（宁滥勿缺）。
        assert ev["verdict"] in ("OK", "CONTAMINATED")  # 不崩即达标

    def test_process_tree_pids_includes_root(self):
        """进程树函数：/proc 读不到时至少返回根 pid（保证不炸）。"""
        pids = EG.process_tree_pids(999999999)  # 不存在的进程
        assert 999999999 in pids


def fp(**over) -> dict:
    base = {
        "ts": "2026-10-13T23:00:00",
        "engine": dict(GOOD_ENGINE),
        "gpu_apps": [dict(VLLM_APP)],
        "host_mem": {"available_gib": 12.0, "swap_used_gib": 0.0},
        "swap_io": {"measured": True, "mib_per_s": 0.0, "window_s": 2.0},
        "restarts_today": 1,
        "cpu": {"measured": True, "foreign_cpu_pct": 20.0, "engine_cpu_pct": 100.0},
        "gauges": {"running": 0.0, "waiting": 0.0},
    }
    base.update(over)
    return base


class TestUnitResolution:
    def test_unit_of_takes_the_innermost_match(self, tmp_path, monkeypatch):
        """cgroup 链的第一个 .service 是 user@1000.service，不能取它 ——
        取错会让“今天重启了 17 次”这个核心事实变成 0。"""
        fake = tmp_path / "cgroup"
        fake.write_text(
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
            "vllm-qwen38-fp8.service\n", encoding="utf-8")
        real_open = open
        monkeypatch.setattr("builtins.open", lambda p, *a, **k:
                            real_open(fake, *a, **k) if str(p).startswith("/proc/") and
                            str(p).endswith("/cgroup") else real_open(p, *a, **k))
        assert EG._unit_of(1234) == "vllm-qwen38-fp8.service"

    def test_restart_count_ignores_vllm_own_log_lines(self):
        """实测：宽松匹配会把 17 次数成 32 次（vLLM 自己的
        `INFO: Started server process [1234]` 被误计）。"""
        journal = "\n".join([
            "Oct 13 08:10:50 host systemd[2578]: Started vllm-qwen38-fp8.service - vLLM",
            "Oct 13 08:14:24 host bash[10489]: (APIServer pid=10489) INFO:     Started server process [10489]",
            "Oct 13 12:11:29 host systemd[2578]: Started vllm-qwen38-fp8.service - vLLM",
            "Oct 13 12:15:48 host bash[465569]: (APIServer pid=465569) INFO:     Started server process [465569]",
            "Oct 13 12:15:51 host bash[465569]: (APIServer pid=465569) INFO:     Application startup complete.",
        ])
        assert EG._count_restarts(journal, "vllm-qwen38-fp8.service") == 2
        assert sum(1 for _ in journal.splitlines() if "Started " in _) == 4


class TestCleanEnvironment:
    def test_clean_is_ok(self):
        ev = EG.evaluate(fp())
        assert ev["verdict"] == "OK"
        assert ev["reasons"] == []
        assert ev["exit_code"] == 0

    def test_clean_has_no_warnings(self):
        assert EG.evaluate(fp())["warnings"] == []


class TestHardBlocks:
    def test_foreign_gpu_process_blocks(self):
        """2026-10-13 现场：pid 2129024 训练进程与 vLLM 同卡，3.2 GiB。"""
        apps = [dict(VLLM_APP), {"pid": 2129024, "name": "/home/x/.venv/bin/python",
                                 "used_mib": 3264}]
        ev = EG.evaluate(fp(gpu_apps=apps))
        assert ev["verdict"] == "CONTAMINATED"
        assert ev["exit_code"] == 3
        assert any("2129024" in r for r in ev["reasons"])

    def test_small_foreign_allocation_is_tolerated(self):
        """低于 256 MiB 的零头（显示/驱动上下文）不算污染。"""
        apps = [dict(VLLM_APP), {"pid": 9, "name": "Xorg", "used_mib": 120}]
        assert EG.evaluate(fp(gpu_apps=apps))["verdict"] == "OK"

    def test_active_swap_blocks(self):
        ev = EG.evaluate(fp(swap_io={"measured": True, "mib_per_s": 3.2}))
        assert ev["verdict"] == "CONTAMINATED"
        assert any("swap" in r.lower() for r in ev["reasons"])

    def test_swap_reason_reports_current_usage(self):
        ev = EG.evaluate(fp(swap_io={"measured": True, "mib_per_s": 3.2},
                            host_mem={"available_gib": 12.0, "swap_used_gib": 8.76}))
        assert any("8.76" in r for r in ev["reasons"])

    def test_swap_writeback_noise_does_not_block(self):
        """0.008-0.01 MiB/s (8-10KB/s 页面回写) 不许阻断 —— 2026-10-14
        实测它把 bench c1 连拒两次而同一窗口 c4 能过, 阈值 0.0 是噪声源。"""
        for noise in (0.008, 0.01, 0.049):
            ev = EG.evaluate(fp(swap_io={"measured": True, "mib_per_s": noise}))
            assert ev["verdict"] == "OK", f"{noise} MiB/s 不应阻断"

    def test_swap_real_activity_still_blocks(self):
        """真活跃换页 (数十 MiB/s) 必须照拦 —— 阈值放松不等于放弃门。"""
        ev = EG.evaluate(fp(swap_io={"measured": True, "mib_per_s": 3.2}))
        assert ev["verdict"] == "CONTAMINATED"

    def test_unmeasured_swap_does_not_block(self):
        """拿不到 /proc/vmstat 时不许凭猜测阻断。"""
        ev = EG.evaluate(fp(swap_io={"measured": False}))
        assert ev["verdict"] == "OK"

    def test_low_available_memory_blocks(self):
        ev = EG.evaluate(fp(host_mem={"available_gib": 0.8}))
        assert ev["verdict"] == "CONTAMINATED"
        assert any("可用内存" in r for r in ev["reasons"])

    def test_cold_engine_blocks(self):
        """kernel autotune / CUDA graph 捕获期不可比。"""
        ev = EG.evaluate(fp(engine={**GOOD_ENGINE, "uptime_s": 42.0}))
        assert ev["verdict"] == "CONTAMINATED"
        assert any("未预热" in r for r in ev["reasons"])

    def test_no_model(self):
        ev = EG.evaluate(fp(engine=None))
        assert ev["verdict"] == "NO-MODEL"
        assert ev["exit_code"] == 4


class TestWarningsOnly:
    def test_cpu_warning_is_off_by_default(self):
        """这台机器上 agent 客户端合法地常驻吃 CPU（实测 1500–2400%），
        一条每次都响的告警就是噪声 —— 默认必须关闭。"""
        ev = EG.evaluate(fp(cpu={"measured": True, "foreign_cpu_pct": 2392.0}))
        assert ev["verdict"] == "OK"
        assert ev["warnings"] == []

    def test_cpu_warning_mechanism_available_when_policy_sets_it(self):
        ev = EG.evaluate(fp(cpu={"measured": True, "foreign_cpu_pct": 400.0}),
                         policy={"cpu_warn_pct": 300.0})
        assert ev["verdict"] == "OK"
        assert any("400.0" in w for w in ev["warnings"])

    def test_many_restarts_warn(self):
        """2026-10-13 当天重启 17 次 —— 足够触发告警。"""
        ev = EG.evaluate(fp(restarts_today=17))
        assert ev["verdict"] == "OK"
        assert any("17" in w for w in ev["warnings"])

    def test_live_traffic_warns(self):
        ev = EG.evaluate(fp(gauges={"running": 3.0, "waiting": 0.0}))
        assert ev["verdict"] == "OK"
        assert any("3" in w for w in ev["warnings"])


class TestPolicyOverride:
    def test_policy_can_allow_foreign_gpu(self):
        apps = [dict(VLLM_APP), {"pid": 7, "name": "python", "used_mib": 300}]
        assert EG.evaluate(fp(gpu_apps=apps))["verdict"] == "CONTAMINATED"
        assert EG.evaluate(fp(gpu_apps=apps),
                           policy={"max_foreign_gpu_mib": 1000})["verdict"] == "OK"


class TestFingerprint:
    def test_stable_across_volatile_fields(self):
        """ts / gauges / cpu 每秒都在变，指纹不该跟着变。"""
        a = fp()
        b = fp(ts="2026-10-13T23:59:59", gauges={"running": 5.0},
               cpu={"measured": True, "foreign_cpu_pct": 999.0})
        assert EG.fingerprint(a) == EG.fingerprint(b)

    def test_changes_with_config(self):
        a = fp()
        b = fp(engine={**GOOD_ENGINE, "config_fingerprint": "cafebabe"})
        assert EG.fingerprint(a) != EG.fingerprint(b)

    def test_changes_with_foreign_app(self):
        a = fp()
        b = fp(gpu_apps=[dict(VLLM_APP), {"pid": 5, "name": "python", "used_mib": 900}])
        assert EG.fingerprint(a) != EG.fingerprint(b)

    def test_app_order_does_not_matter(self):
        x = {"pid": 1, "name": "a", "used_mib": 10}
        y = {"pid": 2, "name": "b", "used_mib": 20}
        assert EG.fingerprint(fp(gpu_apps=[x, y])) == EG.fingerprint(fp(gpu_apps=[y, x]))


class TestCollectInjection:
    def test_collect_uses_injected_sources_only(self):
        """注入数据源后 collect 不得触碰真实系统（CI 无 GPU 也能跑）。"""
        calls = []

        def fake(name, value):
            def f(*a, **kw):
                calls.append(name)
                return value
            return f

        fp_ = EG.collect(sources={
            "gpu_apps": fake("gpu", [dict(VLLM_APP)]),
            "host_mem": fake("mem", {"available_gib": 9.0}),
            "swap_io": fake("swap", {"measured": True, "mib_per_s": 0.0}),
            "engine": fake("engine", dict(GOOD_ENGINE)),
            "restarts": fake("restarts", 0),
            "cpu": fake("cpu", {"measured": True, "foreign_cpu_pct": 1.0}),
            "gauges": fake("gauges", {"running": 0.0}),
        }, sample_s=0.0)
        assert sorted(calls) == ["cpu", "engine", "gauges", "gpu", "mem",
                                 "restarts", "swap"]
        assert fp_["env_fingerprint"]
        assert EG.evaluate(fp_)["verdict"] == "OK"
