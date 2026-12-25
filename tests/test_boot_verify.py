"""开机验收脚本（boot-verify.sh）的测试 —— 纯离线。

为什么需要这个文件
──────────────────
这个脚本的产出是**验收结论**，所以它自己的测量缺陷比它漏掉的问题更危险：
一个会误报绿的验收链路，会让人对一次故障开机也放心。

2026-12-13 第一版被 opencode 无头跑出来的 AI 分析抓出 5 个真缺陷，其中
最要命的一个是**假阳性**：

    | agent e2e 全量 | all_pass | PASS |

它读的是 `logs/agent-e2e/latest.json` 里的 overall，**没有校验新鲜度**。
而那个 all_pass 是上一轮（模型还是热的、栈早就绪）跑出来的，日志里写着
"Stack ready after 0s"。也就是说：一次根本没经历冷启动的运行，会报出
"开机 e2e 通过"。

这个文件守住修复后的判据，以及另外几个测量缺陷的修复：
  · e2e 结果必须比开机时刻新
  · 加载阶段不许 grep serve.log 正文（那里面混着 agent 工具调用引用的旧文本）
  · watchdog 段的固定文案必须按实际条数输出
  · AI 分析必须用 --format json（默认格式带 ANSI 控制码和工具调用流水）
  · 报告不许递归包含自己的上一轮 AI 分析

运行： python3 -m pytest tests/test_boot_verify.py -v
"""

import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERIFY = os.path.join(ROOT, "scripts", "boot-verify.sh")
UNIT = os.path.join(ROOT, "systemd", "deploy-boot-verify.service")
E2E_WORKER = os.path.join(ROOT, "scripts", "agent-e2e-worker.sh")


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ── 脚本本身 ──────────────────────────────────────────────────────────────

def test_script_exists_and_is_executable():
    assert os.path.exists(VERIFY)
    assert os.access(VERIFY, os.X_OK)


def test_script_is_valid_bash():
    r = subprocess.run(["bash", "-n", VERIFY], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_e2e_verdict_requires_freshness():
    """**最关键的一条**：e2e 的结论必须来自本次开机，否则就是假阳性。"""
    src = read(VERIFY)
    assert "BOOT_EPOCH" in src, "must compare against the boot time"
    # 结果文件的 mtime 必须与开机时刻比较
    assert re.search(r'stat -c %Y "\$E2E_JSON".*BOOT_EPOCH', src), \
        "the e2e result's mtime must be compared against BOOT_EPOCH"
    # 陈旧结果必须判 FAIL，不能判 PASS
    assert "STALE" in src or "不是本次开机产生的" in src, \
        "a stale e2e result must be reported as such"


def test_markers_do_not_grep_serve_log():
    """serve.log 是滚动历史，里面混着 agent 工具调用引用的旧文本，
    grep "fired up" 会命中几百 KB 前的旧内容 —— 实测过，完全不可信。"""
    src = read(VERIFY)
    assert not re.search(r'grep -a? .*SERVE_LOG', src), \
        "must not grep the serve.log body for phase markers"
    assert "load-profile.jsonl" in src, "markers must come from the structured record"


def test_watchdog_trailer_is_conditional():
    """固定文案「以上为空 = watchdog 没干预过」在有事件时会误导。"""
    src = read(VERIFY)
    assert "watchdog 全程没有记录任何降级/回收事件" in src
    # 那句固定文案只能是条件分支里的一个分支
    assert "以上为空 = watchdog 全程没做过任何干预" not in src, \
        "the unconditional trailer must be gone"


def test_boot_load_evidence_is_filtered_to_this_boot():
    """tail -3 会把历史记录一起塞进证据段，判定却只取最后一条 —— 证据与判定不一致。"""
    src = read(VERIFY)
    assert "tail -3 \"$BOOT_LOAD_JSONL\"" not in src


def test_boot_metrics_never_fall_back_to_an_older_closed_record():
    """A stale SGLang row must not become this boot's Basalt timing result."""
    src = read(VERIFY)
    assert 'METRICS=$(python3 - "$BOOT_LOAD_JSONL" "$BOOT_EPOCH"' in src
    assert "if started >= boot_epoch" in src


def test_zero_count_shell_commands_do_not_duplicate_zero_lines():
    """grep -c returns 0 and status 1 when there are no matches."""
    src = read(VERIFY)
    assert 'grep -c "已改:" "$CTX_SYNC_LOG" 2>/dev/null || true' in src
    assert 'grep -c "OVER" "$CTX_SYNC_LOG" 2>/dev/null || true' in src


def test_report_title_uses_boot_time():
    """标题用生成时刻会让人误判（生成时刻比开机晚十几分钟）。"""
    src = read(VERIFY)
    assert "开机于 $BOOT_START_HUMAN" in src


def test_ai_analysis_uses_json_format():
    """默认格式输出带 ANSI 控制码和整个工具调用流水，读起来是乱的。"""
    src = read(VERIFY)
    assert "--format json" in src, "must use --format json"
    assert '"type" == "text"' in src or '"type") == "text"' in src, \
        "must extract the final text event from the JSONL"


def test_ai_analysis_does_not_recurse():
    """第一版：报告里含上一轮 AI 分析 → AI 读到自己的输出 → 套娃 1524 行。"""
    src = read(VERIFY)
    # 写报告时不能把 .ai-analysis.md 嵌进去
    assert 'if [[ -f "$OUT_DIR/.ai-analysis.md" ]]' not in src, \
        "the report must be written WITHOUT the previous AI analysis"
    # AI 段是事后追加的
    assert "## AI 分析（opencode 无头跑的那一遍）" in src


def test_ai_analysis_is_fail_safe():
    """opencode 挂了，报告本身仍然要有用。"""
    src = read(VERIFY)
    assert "报告本身仍然有效" in src


def test_push_retries():
    """md-bridge 在开机早期可能还没起来 —— 推送要重试。"""
    src = read(VERIFY)
    assert "mdbridge-push" in src
    assert re.search(r"tries-- > 0|while \(\( tries", src)


# ── systemd unit ──────────────────────────────────────────────────────────

def test_unit_exists():
    assert os.path.exists(UNIT)


def test_unit_timeout_outlasts_the_whole_flow():
    """等 e2e 45 min + 内存回落 5 min + AI 10 min。"""
    src = read(UNIT)
    m = re.search(r"TimeoutStartSec=(\d+)", src)
    assert m
    assert int(m.group(1)) >= 3600


def test_unit_runs_at_boot():
    src = read(UNIT)
    assert "WantedBy=default.target" in src


# ── e2e 脚手架本身的修复（2026-12-13） ───────────────────────────────────

def test_e2e_opencode_flag_is_valid():
    """--pure 在这个 opencode 版本不存在 → 秒退。"""
    src = read(E2E_WORKER)
    # 只看命令行，别看注释（注释里正解释着为什么删掉它）
    cmd_lines = [l for l in src.splitlines()
                 if "--pure" in l and not l.lstrip().startswith("#")]
    assert not cmd_lines, f"--pure must not be on the command line: {cmd_lines}"
    assert re.search(r'"\$BIN_OPENCODE" run --auto', src), \
        "headless runs need --auto to approve permissions"


def test_e2e_dsh_env_prefix():
    """`timeout 180 VAR=val cmd` 会把 VAR=val 当成命令名 → exit 127。"""
    src = read(E2E_WORKER)
    assert re.search(r"timeout \"\$AGENT_TIMEOUT\" \\\s*\n\s*env DEEPSEEK_API_KEY", src), \
        "env assignment must go through `env` before the command"


def test_e2e_grok_uses_local_model():
    """grok 默认走 magpie 网关（:3425），那网关没有开机服务 → 开机后是坏的。"""
    src = read(E2E_WORKER)
    assert "-m local" in src, "grok must be pointed at the local chain"
    assert "LITELLM_API_KEY" in src
