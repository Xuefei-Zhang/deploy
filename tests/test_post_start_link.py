"""开机后置链（post-start-link）+ e2e 就绪判据的测试 —— 纯离线。

为什么需要这个文件
──────────────────
2026-12-13 那次开机暴露了两条**静默**的链路断裂：

1. **开机不走 CLI 后置链。** systemd 直接拉起 start.sh，而 start.sh 里
   没有 `set_desired_state` / `register_litellm`。于是每次开机：
      · 6 个 agent 的上下文窗口从来没被 sync（/tmp/ctx-sync-last.log
        根本不存在）
      · 代理继续用上一次写下的配置（实测 mtime 停在开机前一天）
   `scripts/post-start-link.sh` 就是补这一段的。

2. **就绪判据只测端口。** 端口 09:17:01 开了，但引擎随后卡在 freeze_gc
   上 105 秒。旧判据（`/v1/models` 里有没有 "id"）在那一刻判 "ready"，
   于是 4 个 agent 全部在这个窗口里失败，没有任何一层报出"服务是坏的"。

这个文件守住：判据必须是**数据路径**（真的发一个 chat 并确认出词），
以及后置链的各个组成部件都在。

运行： python3 -m pytest tests/test_post_start_link.py -v
"""

import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "deploy-lib"))

POST_START = os.path.join(ROOT, "scripts", "post-start-link.sh")
E2E_WORKER = os.path.join(ROOT, "scripts", "agent-e2e-worker.sh")
UNIT = os.path.join(ROOT, "systemd", "deploy-post-start.service")
ROUTING_CHECK = os.path.join(ROOT, "deploy-lib", "verify_routing_check.py")


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ── 后置链脚本 ────────────────────────────────────────────────────────────

def test_post_start_script_exists_and_is_executable():
    assert os.path.exists(POST_START)
    assert os.access(POST_START, os.X_OK), "must be executable"


def test_post_start_script_is_valid_bash():
    r = subprocess.run(["bash", "-n", POST_START], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_post_start_does_both_missing_steps():
    """开机缺的就是这两步：ctx_sync（窗口对齐）和代理重新注册。"""
    src = read(POST_START)
    assert "set_desired_state" in src, "must set desired-state (triggers ctx_sync)"
    assert "register_litellm" in src, "must re-register LiteLLM from the live backend"


def test_post_start_waits_for_real_readiness_not_just_the_port():
    """就绪判据必须是数据路径。端口开了 ≠ 能服务。"""
    src = read(POST_START)
    assert "verify_routing_check.py" in src, "must use the two-layer verdict"
    assert "chat/completions" in src, "must actually send a request"


def test_post_start_marker_wait_is_bounded():
    """日志可能已被 logrotate 轮转，等标记必须有界，不能挡住真正的判据。"""
    src = read(POST_START)
    assert "MARKER_BUDGET" in src
    # 标记等待的上限必须小于整体就绪超时，否则两者等价、标记就失去意义
    m = re.search(r"MARKER_BUDGET=\"\$\{MARKER_BUDGET:-(\d+)\}", src)
    t = re.search(r"READY_TIMEOUT=\"\$\{READY_TIMEOUT:-(\d+)\}", src)
    assert m and t, "both budgets must have defaults"
    assert int(m.group(1)) < int(t.group(1))


def test_post_start_picks_the_boot_default_profile():
    """不能写死某个 profile —— 开机默认已经换过一次（commit 8b58b97）。"""
    src = read(POST_START)
    assert "boot_default_profile" in src
    assert "sglang-qwen4-nvfp4-prod" not in src, "profile must not be hardcoded"


def test_post_start_uses_the_shared_registry_helpers():
    src = read(POST_START)
    assert "deploylib.models" in src
    assert "serve_log_path" in src


# ── systemd unit ──────────────────────────────────────────────────────────

def test_unit_exists():
    assert os.path.exists(UNIT)


def test_unit_has_a_generous_timeout():
    """默认的 90 s oneshot 超时会直接把这个 unit 杀掉 —— 冷启要 ~720 s。"""
    src = read(UNIT)
    m = re.search(r"TimeoutStartSec=(\d+)", src)
    assert m, "TimeoutStartSec must be set explicitly"
    assert int(m.group(1)) >= 1800, "must outlast a cold start (~720 s measured)"


def test_unit_does_not_hardcode_a_model():
    """开机默认会变；unit 里写死模型名就会悄悄过期。"""
    src = read(UNIT)
    assert "sglang-qwen4-nvfp4.service" not in src
    assert "After=" not in src or "sglang-" not in src


def test_unit_is_enabled_for_boot():
    src = read(UNIT)
    assert "WantedBy=default.target" in src


# ── e2e 就绪判据 ──────────────────────────────────────────────────────────

def test_e2e_worker_ready_timeout_is_900():
    """600 s 会让 sweep 在模型刚好的那一刻被判 skipped（11-07/11-08 两次）。"""
    src = read(E2E_WORKER)
    m = re.search(r'READY_TIMEOUT="\$\{READY_TIMEOUT:-(\d+)\}"', src)
    assert m, "READY_TIMEOUT must have a default"
    assert int(m.group(1)) >= 900


def test_e2e_readiness_uses_the_data_path():
    """旧判据：curl /v1/models | grep '"id"' —— 端口 200 就判 ready。"""
    src = read(E2E_WORKER)
    assert "verify_routing_check.py" in src
    assert "chat/completions" in src
    # 旧的"只看端口"判据不能还在
    assert not re.search(r'backend_ready\(\)\s*\{\s*\n\s*curl .*grep -q .\'"id"\'', src), \
        "the port-only readiness check must be gone"


def test_e2e_readiness_checks_the_proxy_path_too():
    """agent 实际走的是代理，代理这条路径也得测。"""
    src = read(E2E_WORKER)
    assert "15721" in src
    assert "sk-litellm-proxy" in src


def test_e2e_probe_has_a_timeout():
    """探测必须有超时，否则卡死的后端会把 e2e worker 挂死。"""
    src = read(E2E_WORKER)
    m = re.search(r"curl -sf -m (\d+)", src)
    assert m, "the probe must bound itself with -m"
    assert int(m.group(1)) <= 180


# ── 判据本身（可单测的那个） ──────────────────────────────────────────────

def test_verdict_requires_both_identity_and_output():
    """两层缺一不可：身份对但没出词 = 假阳性；出词但身份错 = 路由到了别人。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("vrc", ROUTING_CHECK)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    # 身份对 + 有词 → OK
    assert m.classify(
        {"model": "X", "choices": [{"message": {"content": "hi"}}]}, "X") == "OK"
    # 身份对 + 只有 reasoning_content → 也要 OK（推理模型的老坑）
    assert m.classify(
        {"model": "X", "choices": [{"message": {"content": None, "reasoning_content": "hmm"}}]}, "X") == "OK"
    # 身份对 + 什么都没生成 → 不行
    assert m.classify({"model": "X", "choices": [{"message": {}}]}, "X") == "NO_OUTPUT"
    # 身份错 → MISMATCH（哪怕它出词了）
    assert m.classify(
        {"model": "Y", "choices": [{"message": {"content": "hi"}}]}, "X").startswith("MISMATCH")
