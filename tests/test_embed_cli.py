"""独立 CLI（qwen3_embed）的功能测试 —— 不碰 GPU。

为什么要造假的 systemctl/curl/pgrep/nvidia-smi：
  `qwen3_embed start` 真跑一次要占 19 GiB、跑 50 秒，而且会打断用户正在跑的
  训练。但 start() 里的分支恰恰是最容易写错的地方（wait 循环、unit 提前退出、
  主链门禁）。所以用 PATH 注入假命令，把它当纯 shell 逻辑测。

这套假件能抓到的真实 bug（2026-10-22 实际踩到的）：
  · `systemctl is-active` 把 "inactive" 打到 stdout 且返回非零 -> 捕获变量里
    变成两行，status 多打一行 "inactive"
  · 用 /health 当主链门禁 -> GPU 被训练压住时 /health 要 7 s，误判「主链没起」

运行： python3 -m pytest tests/test_embed_cli.py -v
"""

import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "sglang-coder390-embed-prod" / "qwen3_embed"

# 一套假命令：状态只落在一个 state 文件里（key=value）。
# 主链和 sidecar 的 unit 状态是分开的 —— 它们本来就是两个单元。
FAKE = r"""
import os, sys, pathlib

STATE = pathlib.Path(os.environ["FAKE_STATE"])

def get(k, d=""):
    if not STATE.exists():
        return d
    for line in STATE.read_text().splitlines():
        if "=" in line:
            key, _, val = line.partition("=")
            if key == k:
                return val
    return d

def put(**kw):
    cur = {}
    if STATE.exists():
        for line in STATE.read_text().splitlines():
            if "=" in line:
                key, _, val = line.partition("=")
                cur[key] = val
    cur.update({k: str(v) for k, v in kw.items()})
    STATE.write_text("\n".join(f"{k}={v}" for k, v in cur.items()) + "\n")

name = os.path.basename(sys.argv[1]) if len(sys.argv) > 1 else ""
args = sys.argv[2:]

if name == "systemctl":
    verbs = ("is-active", "start", "stop", "restart", "status")
    verb = next((a for a in args if a in verbs), "")
    unit = next((a for a in args if a.endswith(".service") or "embed" in a), "")
    is_main = "mixed" in unit
    key = "main_active" if is_main else "embed_active"

    if verb == "is-active":
        active = get(key) == "1"
        # 真实行为：状态打到 stdout（--quiet 时不打），非 active 时返回非零
        if "--quiet" not in args:
            sys.stdout.write(("active" if active else "inactive") + "\n")
        sys.exit(0 if active else 3)

    if verb == "start":
        if not is_main and get("start_fails") == "1":
            sys.stderr.write("Job failed\n")
            sys.exit(1)
        if is_main:
            put(main_active=1)
        else:
            # unit 起来后进程和端口就绪；crashes_on_start 模拟「起来又秒退」
            put(embed_active=0 if get("crashes_on_start") == "1" else 1,
                started="1", proc_alive="0" if get("crashes_on_start") == "1" else "1",
                sidecar_healthy="0" if get("crashes_on_start") == "1" else "1")
        sys.exit(0)

    if verb == "stop":
        if is_main:
            put(main_active=0)
        else:
            put(embed_active=0, proc_alive=0, sidecar_healthy=0)
        sys.exit(0)

    sys.exit(0)

if name == "curl":
    url = next((a for a in args if a.startswith("http")), "")
    if ":9075/health" in url:
        sys.exit(0 if get("sidecar_healthy") == "1" else 22)
    if ":9070/health" in url:
        # 主链 /health 慢（GPU 被训练压住时实测 7 s）-> 超时，而不是「没起」
        sys.exit(28 if get("main_health_slow") == "1" else 0)
    if ":9075/v1/embeddings" in url:
        sys.stdout.write('{"data":[{"embedding":[1,2,3,4]}],"usage":{"prompt_tokens":1}}\n')
        sys.exit(0)
    sys.exit(0)

if name == "pgrep":
    if get("proc_alive") == "1":
        sys.stdout.write("4242\n")
        sys.exit(0)
    sys.exit(1)

if name == "nvidia-smi":
    joined = " ".join(args)
    if "compute-apps" in joined:
        if get("proc_alive") == "1":
            sys.stdout.write("4242, 19500\n")
        sys.exit(0)
    if "memory.free" in joined:
        sys.stdout.write(get("free_mib", "19588") + "\n")
        sys.exit(0)
    sys.exit(0)

if name == "ss":
    # 主链在跑时端口在听
    if get("main_active") == "1":
        sys.stdout.write("LISTEN 0 2048 0.0.0.0:9070 0.0.0.0:*\n")
    sys.exit(0)

sys.exit(0)
"""


@pytest.fixture
def fake_env(tmp_path):
    """造一个只有假命令的 PATH，外加状态文件控制。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = tmp_path / "fake.py"
    script.write_text(FAKE)
    for tool in ("systemctl", "curl", "pgrep", "nvidia-smi", "ss"):
        p = bindir / tool
        p.write_text(f"#!/bin/sh\nexec python3 {script} \"$0\" \"$@\"\n")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)

    state = tmp_path / "state"
    state.write_text("main_active=1\nembed_active=0\nsidecar_healthy=0\n"
                     "proc_alive=0\nfree_mib=19588\n")

    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["FAKE_STATE"] = str(state)
    env["QWEN3_EMBED_READY_TIMEOUT"] = "6"      # 别让 wait 循环跑满 300 s
    return env, state


def _set(state: Path, **kw):
    cur = {}
    if state.exists():
        for line in state.read_text().splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                cur[k] = v
    cur.update({k: str(v) for k, v in kw.items()})
    state.write_text("\n".join(f"{k}={v}" for k, v in cur.items()) + "\n")


def _state(state: Path) -> dict:
    out = {}
    for line in state.read_text().splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            out[k] = v
    return out


def run(fake_env, *argv):
    env, _ = fake_env
    return subprocess.run(["bash", str(CLI), *argv], capture_output=True,
                          text=True, timeout=120, env=env)


# ──────────────────── start 的门禁与等待 ────────────────────


class TestStart:
    def test_refuses_when_main_chain_down(self, fake_env):
        """主链没跑 ⇒ 拒绝启动（显存顺序铁律不能因为「独立」而失效）。"""
        _, state = fake_env
        _set(state, main_active=0)
        r = run(fake_env, "start")
        assert r.returncode == 1
        assert "FATAL" in r.stdout and "9070" in r.stdout
        assert "sglang_coder390_mixed start" in r.stdout
        assert _state(state).get("started") != "1"      # 根本没动 systemd

    def test_main_chain_gate_ignores_slow_health(self, fake_env):
        """主链 /health 超时（训练压住 GPU 时实测 7 s）= 已起，不是没起。"""
        _, state = fake_env
        _set(state, main_active=1, main_health_slow=1)
        r = run(fake_env, "start")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "ready in" in r.stdout

    def test_happy_path_waits_and_reports(self, fake_env):
        _, state = fake_env
        r = run(fake_env, "start")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "ready in" in r.stdout
        assert "15721/v1/embeddings" in r.stdout
        assert "qwen3_embed stop" in r.stdout          # 必须告诉人怎么释放
        assert _state(state).get("started") == "1"      # 确实调了 systemctl start

    def test_already_serving_is_a_noop(self, fake_env):
        _, state = fake_env
        _set(state, embed_active=1, sidecar_healthy=1, proc_alive=1)
        r = run(fake_env, "start")
        assert r.returncode == 0
        assert "already serving" in r.stdout

    def test_reports_start_failure(self, fake_env):
        _, state = fake_env
        _set(state, start_fails=1)
        r = run(fake_env, "start")
        assert r.returncode == 1
        assert "FAILED" in r.stdout

    def test_unit_exits_early_is_explained(self, fake_env):
        """unit 起来又秒退 —— 最常见是 min_free_mib 预检挡住，要给线索。"""
        _, state = fake_env
        _set(state, crashes_on_start=1)
        r = run(fake_env, "start")
        assert r.returncode == 1
        assert "提前退出" in r.stdout
        assert "显存" in r.stdout


# ──────────────────── stop / status ────────────────────


class TestStopStatus:
    def test_stop_reports_freed_memory(self, fake_env):
        _, state = fake_env
        _set(state, embed_active=1, sidecar_healthy=1, proc_alive=1)
        r = run(fake_env, "stop")
        assert r.returncode == 0, r.stdout
        assert "stopped" in r.stdout
        assert "卡片空闲" in r.stdout
        assert _state(state).get("embed_active") == "0"

    def test_stop_when_not_running_is_not_an_error(self, fake_env):
        r = run(fake_env, "stop")
        assert r.returncode == 0
        assert "没在跑" in r.stdout

    def test_status_prints_single_state_word(self, fake_env):
        """systemctl is-active 的 stdout 必须被吃掉，不能多打一行。"""
        r = run(fake_env, "status")
        assert r.returncode == 0
        lines = [l for l in r.stdout.splitlines() if l.strip()]
        assert sum(1 for l in lines if l.strip() == "inactive") <= 1, r.stdout
        assert "unit" in r.stdout and "inactive" in r.stdout

    def test_status_reports_chain_availability(self, fake_env):
        r = run(fake_env, "status")
        assert "主链" in r.stdout
        assert "在跑" in r.stdout          # fake_env 默认主链是 active


# ──────────────────── 契约 ────────────────────


class TestContract:
    def test_test_verb_delegates_to_smoke(self):
        """test 子命令 exec 到 scripts/embed-smoke.py（唯一实现处）。"""
        assert 'test)    shift; exec python3 "$SMOKE"' in CLI.read_text()

    def test_usage_lists_all_verbs(self, fake_env):
        r = run(fake_env, "bogus")
        for verb in ("start", "stop", "restart", "status", "test", "logs"):
            assert verb in r.stdout
