"""链身份（pgrep_pattern）不变式测试 —— 纯离线，不碰 GPU / 9070 / 15721。

为什么需要这个文件
──────────────────
9070 现在是**多链路共享同一个端口**的格局：两条链路可能是同一个模型目录、
同一个端口，它们的 cmdline 只在「可调值」上不同（--mem-fraction-static /
--context-length / --mamba-full-memory-ratio …）。此时 pgrep_pattern 很容易
写出「看着很像，实际同时命中别人」的 pattern，而后果不是显示问题：

  · deploylib.models.detect_cli_name（watchdog 用）→「最长 pattern 胜」。
    pattern 误命中生产，watchdog 的 last-healthy-wins 就会把当前模型记成
    另一条链路；真出故障时它「恢复」的是**另一条链路**（scripts/watchdog.sh
    :126-152：上一次同类事故把 Coder390 记成了 vllm_fp8）。
  · 生成物里的 force_kill_pattern / stop_force_kill_pattern（同源 pattern）
    被 e2e teardown 当 pkill 用 → 误命中就意味着**拆掉别人的实例**。
  · 各 CLI wrapper 的 stop/status 也按自己的 pgrep 变体匹配。

2026-10-19 实测踩到：sglang-coder390-1m-prod 最初的 pattern
（"...--port 9070 --tp-size 1 "）**同时命中正在跑的生产进程**；已改为用
「只有本链路才有的结构特征」--json-model-override-args 做判别子。

判据取自**生成物本身**（<folder>/start.sh 的 serve 段）而不是 YAML 复述，
这样模板一改、命令行顺序一变，测试跟着变，不会悄悄失真。

运行： python3 -m pytest tests/test_chain_identity.py -v
"""

import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "deploy-lib"))

from deploylib.models import load_models, detect_cli_name  # noqa: E402

SERVE_ANCHORS = ("sglang serve", "vllm serve", "llama-server", "ft serve")  # 文档用
# 这两条链路同模型目录、同端口，是本文件的重点保护对象
SIBLING_PAIR = ("sglang-coder390-mixed-prod", "sglang-coder390-1m-prod")
NEW_CHAIN = "sglang-coder390-1m-prod"

_ASSIGN_RE = re.compile(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"')


def _resolve_vars(text, start_dir):
    """把 start.sh 里的 $VAR / ${VAR} 尽量展开（只用于得到「真实 cmdline」）。

    展开不了的原样保留（如 ${LD_LIBRARY_PATH:-}），不影响 serve 段的匹配判据。
    """
    values = {"HOME": os.path.expanduser("~")}
    for line in text.splitlines():
        m = _ASSIGN_RE.match(line)
        if m:
            values[m.group(1)] = m.group(2)
    for _ in range(4):  # 让 $HOME 之类的间接引用收敛
        for key, val in list(values.items()):
            values[key] = re.sub(
                r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?",
                lambda mm: values.get(mm.group(1), mm.group(0)),
                val,
            )
    values.setdefault("BUILD_DIR", start_dir)
    return re.sub(
        r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?",
        lambda mm: values.get(mm.group(1), mm.group(0)),
        text,
    )


_SHELL_NOISE = ("if ", "then", "else", "elif ", "fi", "echo ", "#", "while ", "for ")


def _is_serve_start(stripped):
    """判断这一行是不是「启动服务进程」的命令，而不是提到二进制的 if/echo 行。"""
    if stripped.startswith(_SHELL_NOISE):
        return False
    s = re.sub(r"^exec\s+", "", stripped)
    if s.startswith(("sglang serve", "vllm serve", "ft serve")):
        return True
    tokens = s.split()
    if not tokens:
        return False
    return tokens[0].strip("\"'").endswith("llama-server")


def serve_cmdline(folder):
    """从生成的 start.sh 抽出真实 serve 命令行（续行合并、变量展开、去引号）。

    返回 None 表示该 profile 没有可解析的 start.sh。
    """
    path = os.path.join(ROOT, folder, "start.sh")
    if not os.path.isfile(path):
        return None
    raw = open(path).read()
    lines = _resolve_vars(raw, ROOT).splitlines()
    block, started = [], False
    for line in lines:
        stripped = line.strip()
        if not started:
            if not _is_serve_start(stripped):
                continue
            started = True
        block.append(stripped)
        if not stripped.endswith("\\"):
            break
    if not block:
        return None
    joined = " ".join(part.rstrip("\\").strip() for part in block)
    joined = joined.replace('"', "").replace("'", "")
    joined = re.sub(r"^exec\s+", "", joined)  # 真实进程没有 exec 前缀
    return re.sub(r"\s+", " ", joined).strip()


def _profiles_with_pattern():
    return {pid: p for pid, p in load_models().items()
            if (p.get("model") or {}).get("pgrep_pattern")}


def _cmdlines():
    out = {}
    for pid, prof in _profiles_with_pattern().items():
        cl = serve_cmdline(prof.get("folder") or pid)
        if cl:
            out[pid] = cl
    return out


PROFILES = _profiles_with_pattern()
CMDLINES = _cmdlines()


# ──────────────────── 覆盖度：测试不能静默空转 ────────────────────

class TestCoverage:
    def test_every_patterned_profile_has_a_parseable_cmdline(self):
        missing = sorted(set(PROFILES) - set(CMDLINES))
        assert not missing, f"这些 profile 的 start.sh 解析不出 serve 命令行: {missing}"

    def test_sibling_pair_is_covered(self):
        for pid in SIBLING_PAIR:
            assert pid in CMDLINES
            assert pid in PROFILES

    def test_parse_expands_variables(self):
        # qwen35b 的 serve 段用 $MODEL_PATH；不展开就永远匹配不上（假缺陷）
        cl = CMDLINES.get("qwen35b-prod", "")
        assert "$MODEL_PATH" not in cl
        assert "llama-server --model /home/xuefeiz2/models/" in cl


# ──────────────────── 核心不变式 ────────────────────

class TestIdentityInvariant:
    @pytest.mark.parametrize("pid", sorted(CMDLINES))
    def test_each_chain_identifies_as_itself(self, pid):
        """detect_cli_name（watchdog 的判据）必须认出这条链自己。"""
        own = (PROFILES[pid].get("service") or {}).get("cli_name")
        assert detect_cli_name(CMDLINES[pid]) == own

    @pytest.mark.parametrize("pid", sorted(CMDLINES))
    def test_no_foreign_pattern_can_outrank_the_owner(self, pid):
        """别人的 pattern 可以「命中」，但必须更短 —— 否则最长胜会指错链路。

        同模型同端口的兄弟必然共享前缀，所以「只允许一个 pattern 命中」做不到；
        能要求的是：命中本链路的外来 pattern 一律比本链路的短（永远轮不到它胜）。
        """
        own_pat = (PROFILES[pid].get("model") or {}).get("pgrep_pattern")
        own_cli = (PROFILES[pid].get("service") or {}).get("cli_name")
        for other, prof in PROFILES.items():
            if other == pid:
                continue
            pat = (prof.get("model") or {}).get("pgrep_pattern")
            if pat and re.search(pat, CMDLINES[pid]):
                assert len(pat) < len(own_pat), (
                    f"{other} 的 pattern 命中了 {pid} 的 cmdline 且不更短 "
                    f"→ detect_cli_name 可能把 {pid} 认成 {other}"
                )
        assert detect_cli_name(CMDLINES[pid]) == own_cli


# ──────────────────── 1M 链的专项回归（2026-10-19 事故）────────────────────

class TestNewChainPattern:
    def test_1m_pattern_does_not_match_the_sibling_cmdline(self):
        """真正的安全属性：1M 的 pattern 绝不许命中生产链路。

        违反过：最初的 "...--port 9070 --tp-size 1 " 同时命中正在跑的生产。
        """
        pat = (PROFILES[NEW_CHAIN]["model"]).get("pgrep_pattern")
        assert not re.search(pat, CMDLINES[SIBLING_PAIR[0]]), (
            "1M 的 pgrep_pattern 命中了 sglang-coder390-mixed-prod 的 cmdline："
            "watchdog 会把生产记成 1M，e2e teardown 的 pkill 也会打到生产"
        )

    def test_1m_pattern_is_longer_than_sibling_pattern(self):
        """最长胜：本链路的 pattern 必须比兄弟长，否则会被兄弟抢走。"""
        own = PROFILES[NEW_CHAIN]["model"]["pgrep_pattern"]
        sibling = PROFILES[SIBLING_PAIR[0]]["model"]["pgrep_pattern"]
        assert len(own) > len(sibling)

    def test_1m_pattern_discriminator_exists_only_in_this_chain(self):
        """判别子必须是「只有本链路才有的结构特征」，不是可调值。"""
        pat = PROFILES[NEW_CHAIN]["model"]["pgrep_pattern"]
        assert "--json-model-override-args" in pat
        sibling_cl = CMDLINES[SIBLING_PAIR[0]]
        assert "--json-model-override-args" not in sibling_cl
        # 值锚点（验收期会调）+ 子串陷阱（生产的 --speculative-draft-kv-cache-dtype
        # 里也含 "kv-cache-dtype"）都不该出现在判别子里
        for fragile in ("--context-length", "--mem-fraction-static",
                        "--mamba-full-memory-ratio", "--kv-cache-dtype"):
            assert fragile not in pat, f"{fragile} 是可调值/子串陷阱，不能做判别子"

    def test_generated_kill_patterns_do_not_match_the_sibling(self):
        """同一个 pattern 也流进 e2e 的 force_kill_pattern（pkill 用）。

        误命中 = e2e teardown 拆掉生产实例，所以这条独立钉住。
        """
        import yaml

        cfg_path = os.path.join(ROOT, "model-deploy", "e2e-test-config",
                                f"{NEW_CHAIN}.yaml")
        cfg = yaml.safe_load(open(cfg_path))
        sibling_cl = CMDLINES[SIBLING_PAIR[0]]
        patterns = [
            cfg.get("offload", {}).get("force_kill_pattern"),
            cfg.get("fail_safe", {}).get("stop_force_kill_pattern"),
        ]
        assert any(patterns), "e2e 配置里没找到 kill pattern，测试已失效"
        for pat in filter(None, patterns):
            assert not re.search(pat, sibling_cl), (
                f"e2e kill pattern 命中了生产 cmdline: {pat}"
            )
