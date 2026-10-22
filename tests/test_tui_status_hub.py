"""deploy-tui 的 StatusHub：把阻塞探测搬出渲染线程的行为契约。

为什么要有这层测试（2026-10-22）：TUI「打开要接近 30 秒」的真实原因是渲染
循环里同步跑探测 —— `gather_topology()` 每帧都调（约 3 次/秒），而它内部每个
探针都是带 2–3 s 超时的阻塞 HTTP（LiteLLM /health、/v1/models、后端
/v1/models）加 nvidia-smi。后端「端口在听但不回话」（模型 load_weight 中、
代理挂死）时，一帧实测 8 s，三帧就是 30 s；期间按键全部在等网络。

这里锁死的行为：
  1. `snapshot()` 永不阻塞，第一轮没跑完时返回占位符（gen=0）。
  2. `start()` 立即返回，即使探针要 1 s —— 打开界面不等 I/O。
  3. 一轮内各探针**并行**：耗时是 max(超时)，不是 timeout 之和。
  4. 同一时刻只有一轮在飞：慢探针不能把轮次堆起来。
  5. 探针抛异常只让对应字段保持旧值，绝不把 TUI 拖死。
  6. 渲染循环里不再有同步探测（静态检查，防止有人「顺手加回来」）。

Run: python3 -m pytest tests/test_tui_status_hub.py -v
"""

import importlib.util
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TUI_PATH = ROOT / "model-deploy" / "deploy-tui.py"


@pytest.fixture(scope="module")
def tui():
    spec = importlib.util.spec_from_file_location("deploy_tui_hub_test", TUI_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def src():
    return TUI_PATH.read_text()


# ──────────────────── 非阻塞读 ────────────────────


class TestSnapshotNeverBlocks:
    def test_placeholders_before_first_round(self, tui):
        hub = tui.StatusHub({}, {})
        snap = hub.snapshot()
        assert snap["gen"] == 0
        assert snap["status"] == {}
        assert snap["gpu"] == ""
        assert snap["gpu_data"] == {}
        # 拓扑占位符必须形状正确，渲染层才能安全地画「采集中」
        assert snap["topology"]["agents"] == []
        assert snap["topology"]["chain_ok"] is False

    def test_view_returns_four_slots(self, tui):
        hub = tui.StatusHub({}, {})
        status, gpu, gpu_data, topology = hub.view()
        assert status == {} and gpu == "" and gpu_data == {}
        assert topology == tui.StatusHub.EMPTY_TOPOLOGY

    def test_start_returns_immediately_even_with_slow_probes(self, tui):
        """打开 TUI 的第一屏不等探测 —— 这是「30 秒」的正面契约。"""
        def slow():
            time.sleep(1.0)
            return "slow"

        hub = tui.StatusHub({}, {}, interval=60, probes={"x": slow})
        t0 = time.perf_counter()
        hub.start()
        elapsed = time.perf_counter() - t0
        try:
            assert elapsed < 0.1, f"start() 阻塞了 {elapsed:.2f}s"
            assert hub.snapshot()["gen"] == 0        # 数据还没到
        finally:
            hub.stop()


# ──────────────────── 并行 ────────────────────


class TestParallelProbes:
    def test_round_costs_max_not_sum(self, tui):
        """四个 0.3 s 探针：一轮 ≈ 0.3 s，而不是 1.2 s。

        单个探针的 3 s 超时没法靠并行消灭，但四类探针不必串行 —— 后端不回话
        时这是 12 s 与 3 s 的差别。
        """
        def make(tag):
            def probe():
                time.sleep(0.3)
                return tag
            return probe

        probes = {n: make(n) for n in ("a", "b", "c", "d")}
        hub = tui.StatusHub({}, {}, interval=60, probes=probes)
        t0 = time.perf_counter()
        snap = hub.collect_once()
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.6, f"探针没并行：{elapsed:.2f}s（串行应为 1.2s）"
        assert snap["gen"] == 1

    def test_only_one_round_in_flight(self, tui):
        """interval 远小于探针耗时，也不能多轮重叠把 CPU/连接堆爆。"""
        active = {"now": 0, "max": 0}
        lock = threading.Lock()

        def probe():
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.2)
            with lock:
                active["now"] -= 1
            return "v"

        # 同一个探针名只会在同一轮里跑一次；如果轮次重叠，它会与自己并发
        hub = tui.StatusHub({}, {}, interval=0.02, probes={"p": probe})
        hub.start()
        try:
            time.sleep(0.9)
        finally:
            hub.stop()
        assert active["max"] == 1, f"出现 {active['max']} 轮重叠"
        assert hub.snapshot()["gen"] >= 2, "后台线程没有持续刷新"


# ──────────────────── 失败隔离 ────────────────────


class TestFailureIsolation:
    def test_raising_probe_keeps_previous_value(self, tui):
        state = {"boom": False}

        def flaky():
            if state["boom"]:
                raise RuntimeError("proxy hung")
            return {"running": True}

        def other():
            return "gpu-ok"

        hub = tui.StatusHub({}, {}, interval=60, probes={"status": flaky, "gpu": other})
        first = hub.collect_once()
        assert first["status"] == {"running": True}

        state["boom"] = True
        second = hub.collect_once()
        assert second["status"] == {"running": True}, "探测失败应保留旧值，而不是清空"
        assert second["gpu"] == "gpu-ok"
        assert second["gen"] == 2

    def test_probe_failure_never_propagates(self, tui):
        def always_boom():
            raise RuntimeError("no backend")

        hub = tui.StatusHub({}, {}, interval=60, probes={"status": always_boom})
        snap = hub.collect_once()          # 不抛
        assert snap["status"] == {}

    def test_background_loop_survives_probe_errors(self, tui):
        hub = tui.StatusHub({}, {}, interval=0.05,
                            probes={"status": lambda: (_ for _ in ()).throw(RuntimeError("x"))})
        hub.start()
        try:
            time.sleep(0.4)
        finally:
            hub.stop()
        assert hub.snapshot()["gen"] >= 2, "探针一直抛异常，后台线程也应继续轮询"


# ──────────────────── 有界等待 ────────────────────


class TestWaitForNext:
    def test_returns_true_when_a_new_round_lands(self, tui):
        hub = tui.StatusHub({}, {}, interval=60, probes={"gpu": lambda: "g"})
        hub.start()
        try:
            hub.request_refresh()
            assert hub.wait_for_next(timeout=2.0) is True
            assert hub.snapshot()["gen"] >= 1
        finally:
            hub.stop()

    def test_times_out_instead_of_hanging(self, tui):
        hub = tui.StatusHub({}, {}, interval=60)   # 不 start：永远不会结束一轮
        t0 = time.perf_counter()
        assert hub.wait_for_next(timeout=0.2) is False
        assert time.perf_counter() - t0 < 1.0

    def test_rebind_swaps_inputs_without_restarting(self, tui):
        seen = []
        hub = tui.StatusHub({"old": {}}, {"a": 1}, interval=60,
                            probes={"status": lambda: (seen.append(list(hub.profiles)), {})[1]})
        hub.start()
        try:
            hub.wait_for_next(timeout=2.0)
            hub.rebind({"new": {}}, {"a": 2})
            hub.wait_for_next(timeout=2.0)
        finally:
            hub.stop()
        assert seen[-1] == ["new"], "reload 配置后 hub 必须用新的 profiles"


# ──────────────────── 渲染线程里不许有同步探测 ────────────────────


class TestRenderLoopHasNoBlockingProbes:
    """静态契约：防止有人把探测「顺手加回」渲染循环。"""

    def test_no_per_frame_gather_topology(self, src):
        assert "topology = gather_topology()" not in src, (
            "渲染循环里不许再直接调 gather_topology()：它每帧 0.45 s（后端不回话时 6 s），"
            "必须走 StatusHub 的后台快照"
        )

    def test_no_synchronous_refresh_status_in_main(self, src):
        assert "status = refresh_status(profiles" not in src, (
            "main() 里不许同步 refresh_status()：它含每 profile 的 2 s 超时健康检查"
        )

    def test_hub_is_started_before_the_loop(self, src):
        body = src[src.index("def main(stdscr):"):]
        assert "hub = StatusHub(profiles, defaults).start()" in body
        # 必须在进入 while 之前启动，否则第一屏还是空的
        assert body.index("StatusHub(") < body.index("while True:")

    def test_loop_requests_refresh_and_reads_snapshot(self, src):
        loop = src[src.index("while True:", src.index("def main(stdscr):")):]
        assert "hub.request_refresh()" in loop
        assert "hub.view()" in loop

    def test_stale_data_is_surfaced_not_hidden(self, src):
        """采集卡住时界面要明说「数据滞后」，不能假装数字是新的。"""
        assert "数据滞后" in src
        assert "采集中" in src


# ──────────────────── 第一帧：未知 ≠ 故障 ────────────────────
#
# 用户反馈（2026-10-22）：「打开的一瞬间整个是红的，都在报错，然后马上就正常」。
# 占位快照把「还没采到」画成了红色 FAIL / ✗ DEGRADED —— 假警报，观感也差。
# 这里锁死：第一帧必须是中性灰的「采集中」，而**真的探测失败**仍然要红。


class _RecordingScr:
    """够用的假 stdscr：记录每次 addstr 的行号/文本/颜色属性。"""

    def __init__(self, h=40, w=140):
        self.h, self.w = h, w
        self.lines = []

    def getmaxyx(self):
        return self.h, self.w

    def addstr(self, y, x, text, attr=0):
        self.lines.append((y, text, attr))

    def clear(self):
        pass

    def refresh(self):
        pass

    def __getattr__(self, name):
        return lambda *a, **k: None


# 红色 = color_pair(8)；把 color_pair(n) 变成 n<<8 才能在假终端里辨认
_RED_PAIRS = {8}


def _pair(attr):
    return attr >> 8


@pytest.fixture()
def fake_curses(tui, monkeypatch):
    monkeypatch.setattr(tui.curses, "color_pair", lambda n=0: n << 8)
    monkeypatch.setattr(tui.curses, "init_pair", lambda *a, **k: None)
    return tui


def _render(tui, topology, gpu="", gpu_data=None):
    scr = _RecordingScr()
    tui.render_topology(scr, topology, gpu=gpu, status={}, profiles={},
                        defaults={}, profile_names=[], gpu_data=gpu_data)
    return scr.lines


def _healthy_topology(tui):
    return {
        "agents": [{"name": "OpenCode", "running": True, "installed": True,
                    "pid": "12345", "detail": "PID 12345"}],
        "litellm": {"ok": True, "detail": "LiteLLM PID 1 — upstream 3↑/0↓",
                    "models": ["Qwen3.6-27B-FP8"], "error": "", "routing_ok": True},
        "cc_switch": {"ok": False, "detail": "",
                      "error": "Deprecated — merged into LiteLLM"},
        "vllm": {"ok": True, "detail": "serving", "models": ["Qwen3.6-27B-FP8"],
                 "error": ""},
        "chain_ok": True,
    }


class TestFirstFrameIsNotRed:
    def test_placeholder_frame_shows_pending_not_failure(self, fake_curses):
        tui = fake_curses
        lines = _render(tui, dict(tui.StatusHub.EMPTY_TOPOLOGY), gpu="")
        text = "".join(t for _y, t, _a in lines)

        red = [t.strip() for _y, t, a in lines if _pair(a) in _RED_PAIRS and t.strip()]
        assert not red, f"第一帧（还没采到）就报红：{red[:3]}"

        assert "采集中" in text
        assert "FAIL" not in text, "还没探测就写 FAIL 是假警报"
        assert "DEGRADED" not in text, "还没探测就写 DEGRADED 是假警报"
        assert "✗" not in text, "第一帧不该出现 ✗"

    def test_real_failure_still_shows_red(self, fake_curses):
        """三态不能把真故障也洗白：探测过的失败必须保持红色 + FAIL。"""
        tui = fake_curses
        topology = _healthy_topology(tui)
        topology["litellm"] = {"ok": False, "detail": "", "models": [],
                               "error": "Connection refused", "routing_ok": False}
        topology["vllm"] = {"ok": False, "detail": "", "models": [],
                            "error": "Connection refused"}
        topology["chain_ok"] = False

        lines = _render(tui, topology)
        text = "".join(t for _y, t, _a in lines)
        red = [t.strip() for _y, t, a in lines if _pair(a) in _RED_PAIRS and t.strip()]

        assert "FAIL" in text and "DEGRADED" in text
        assert red, "探测确认为故障时必须还是红的"
        assert "采集中" not in text

    def test_layout_does_not_jump_between_first_and_second_frame(self, fake_curses):
        """第一帧到第二帧不能整屏跳动（GPU 框/各层行数必须一致）。"""
        tui = fake_curses
        first = _render(tui, dict(tui.StatusHub.EMPTY_TOPOLOGY), gpu="")
        second = _render(tui, _healthy_topology(tui),
                         gpu="GPU: 13365MiB/97887MiB  util 0%",
                         gpu_data={"gpu_util": 0, "mem_util": 0, "temp": 40,
                                   "mem_used": 13365, "mem_total": 97887,
                                   "power_draw": 98.0, "power_limit": 450.0,
                                   "clk_gr": 2805, "clk_mem": 13365})
        assert max(y for y, _t, _a in first) == max(y for y, _t, _a in second), (
            "占位帧与真实帧的行数不一致：屏幕会跳"
        )

    def test_node_bar_marks_unknown_as_pending_not_stopped(self, fake_curses):
        tui = fake_curses
        topology = dict(tui.StatusHub.EMPTY_TOPOLOGY)
        nodes = tui.build_interactive_nodes(topology, "")
        scr = _RecordingScr()
        tui.render_node_bar(scr, nodes, 0, 38, 140)
        text = scr.lines[0][1]
        assert "…" in text, f"节点条应把未知画成 …：{text}"
        assert text.count("○") == 0, "未知状态不该画成「停止」"
