"""deploy test 子命令的边界测试 —— 只验证外部行为，不碰 9070 生命周期。

为什么需要这一层：`model-deploy/deploy` 是使用者实际键入的入口，而在此之前
没有任何 workflow 检查过它（连语法检查都没有）。往它加了 `test` 子命令之后，
CI 绿着也可能带着语法错误。这个文件补上那个缺口。

判据是外部行为：退出码、以及"计划模式绝不触发档位执行"。
这里**不是** red→green 循环 —— 被验证的行为在本次改动前就已存在，这是刻画测试，
价值在于防回退。

运行： python3 -m pytest tests/test_deploy_test_cli.py -v
"""

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPLOY = os.path.join(ROOT, "model-deploy", "deploy")


def run(*args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, DEPLOY, *args],
                          capture_output=True, text=True, timeout=timeout, cwd=ROOT)


class TestHelp:
    def test_help_lists_every_tier(self):
        r = run("test", "--help")
        assert r.returncode == 0
        for tier in ("quick", "full", "sweep"):
            assert tier in r.stdout


class TestSweepIsPlanOnly:
    """sweep 是唯一会中断全机 agent 后端的档位，默认必须是只出计划。"""

    def test_sweep_without_yes_prints_plan_and_exits_zero(self):
        r = run("test", "sweep")
        assert r.returncode == 0, f"stderr={r.stderr[-400:]}"
        assert '"mode": "plan"' in r.stdout
        assert "9070" in r.stdout, "计划里必须写明它会碰什么"

    def test_sweep_plan_never_runs_the_suite(self):
        r = run("test", "sweep")
        assert "per_req_tok_s" not in r.stdout, "计划模式不得产出任何速度数字"
        assert "REFUSE" not in r.stdout and "REFUSED" not in r.stdout

    def test_sweep_requires_explicit_yes_to_execute(self):
        r = run("test", "sweep")
        assert "--yes" in r.stdout, "必须告诉使用者执行需要显式授权"


class TestDelegation:
    def test_banner_comes_first_even_when_piped(self):
        """stdout 是管道时也必须有确定的顺序。

        这是回归测试：cmd_test 曾经在 fork 前不 flush，块缓冲把表头推到输出末尾，
        重定向到日志（CI 的常态）后表头就和它标注的内容分家。
        """
        r = run("test", "sweep")
        assert r.stdout.index("== deploy test sweep ==") < r.stdout.index('"mode": "plan"')

    def test_env_check_runs_before_the_suite(self):
        """入口先做环境体检，让「为什么这次不出数」一眼可见。"""
        r = run("test", "sweep")
        assert r.stdout.index('"env"') < r.stdout.index('"mode": "plan"')
        assert '"gate"' in r.stdout

    def test_unknown_tier_is_a_usage_error(self):
        """argparse 约定：非法取值 = 退出码 2，不是 1，也不是静默通过。"""
        r = run("test", "nonsense")
        assert r.returncode == 2
