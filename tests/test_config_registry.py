"""`model-deploy/config.yaml` 注册表不变式 —— 纯离线，不碰 GPU / 9070 / 15721。

为什么需要这个文件
──────────────────
`models/*.yaml` 是**生成物的事实源**（start.sh / service / e2e / proxy profile），
但 deploy-tui 与 `deploy` CLI **不读它** —— 它们读 `model-deploy/config.yaml`
的 `profiles:` 段。两套事实源之间的落差不会报错，只会让链路**在 TUI 里消失**：

  2026-10-20 实测：`sglang-coder390-1m-prod` 的 start.sh / service / CLI 全部
  由 YAML 正确生成、能跑、能验收，但 config.yaml 里没有条目 ⇒ TUI 的 `P`
  选择器里根本看不到它，也就无法切换。人工发现时已隔了一次完整验收。

本文件锁三件事：
  1. **可切换性**：注册表条目齐备（engine/port/start_script/pgrep_pattern），
     且 start_script 真实存在。
  2. **状态可见性**：条目的 pgrep_pattern 必须能匹配**它自己那条真实 cmdline**
     （cmdline 由 <folder>/start.sh 的 serve 段反推，与
     tests/test_chain_identity.py 同源）。pattern 一过期，TUI 就永远显示
     「未运行」，而进程其实好好跑着。
  3. **兄弟隔离**：同端口的两条 coder390 链路的 pattern 不得互相命中
     （错的 pattern 会让 watchdog 把生产记成 1M，见 test_chain_identity.py）。

运行： python3 -m pytest tests/test_config_registry.py -v
"""

import os
import re
import sys

import pytest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
sys.path.insert(0, TESTS_DIR)

from test_chain_identity import serve_cmdline  # noqa: E402

CONFIG_YAML = os.path.join(ROOT, "model-deploy", "config.yaml")
MODELS_DIR = os.path.join(ROOT, "model-deploy", "models")

NEW_CHAIN = "sglang-coder390-1m-prod"
SIBLING = "sglang-coder390-mixed-prod"
REQUIRED_KEYS = ("engine", "port", "start_script", "pgrep_pattern", "systemd_service")


def load_registry():
    import yaml

    with open(CONFIG_YAML) as f:
        return yaml.safe_load(f).get("profiles", {})


def load_models():
    import yaml

    out = {}
    for name in sorted(os.listdir(MODELS_DIR)):
        if not name.endswith(".yaml"):
            continue
        with open(os.path.join(MODELS_DIR, name)) as f:
            data = yaml.safe_load(f)
        out[data["id"]] = data
    return out


REGISTRY = load_registry()
MODELS = load_models()


def folder_of(cfg):
    """注册表条目 → 部署目录名（由 start_script 的父目录反推）。"""
    script = os.path.expanduser(cfg.get("start_script", ""))
    return os.path.basename(os.path.dirname(script))


# ──────────────────── 覆盖度：测试不能静默空转 ────────────────────


class TestCoverage:
    def test_registry_not_empty(self):
        assert len(REGISTRY) >= 10, f"only {len(REGISTRY)} profiles in config.yaml"

    def test_new_chain_registered(self):
        assert NEW_CHAIN in REGISTRY, (
            f"{NEW_CHAIN} 不在 config.yaml —— TUI/deploy 看不到这条链路，无法切换。"
            f" 现有条目: {sorted(REGISTRY)}"
        )


# ──────────────────── 条目齐备性 ────────────────────


class TestEntryShape:
    @pytest.mark.parametrize("name", sorted(REGISTRY))
    def test_required_keys(self, name):
        cfg = REGISTRY[name]
        missing = [k for k in REQUIRED_KEYS if not cfg.get(k)]
        assert not missing, f"{name}: missing {missing}"

    @pytest.mark.parametrize("name", sorted(REGISTRY))
    def test_port_is_int(self, name):
        assert isinstance(REGISTRY[name]["port"], int), f"{name}: port must be int"

    @pytest.mark.parametrize("name", sorted(REGISTRY))
    def test_start_script_exists_and_executable(self, name):
        path = os.path.expanduser(REGISTRY[name]["start_script"])
        assert os.path.isfile(path), f"{name}: start_script not found: {path}"
        assert os.access(path, os.X_OK), f"{name}: start_script not executable: {path}"


# ──────────────────── 状态可见性：pattern 必须匹配真实 cmdline ────────────────────


class TestPatternMatchesOwnCmdline:
    @pytest.mark.parametrize("name", sorted(REGISTRY))
    def test_pattern_matches_own_cmdline(self, name):
        """pattern 过期 ⇒ TUI 永远显示「未运行」（进程其实在跑）。"""
        cfg = REGISTRY[name]
        folder = folder_of(cfg)
        cmd = serve_cmdline(folder)  # 从 <folder>/start.sh 反推真实 serve 命令
        assert re.search(cfg["pgrep_pattern"], cmd), (
            f"{name}: pgrep_pattern 不匹配自己 start.sh 的 serve 段\n"
            f"  pattern: {cfg['pgrep_pattern']}\n  cmdline: {cmd[:220]}"
        )


# ──────────────────── 兄弟隔离（同 9070 的两条 coder390）────────────────────


class TestSiblingIsolation:
    def test_1m_pattern_does_not_match_mixed(self):
        pat = REGISTRY[NEW_CHAIN]["pgrep_pattern"]
        assert not re.search(pat, serve_cmdline(folder_of(REGISTRY[SIBLING]))), (
            "1M 的 pattern 命中了生产链路 —— watchdog 会把生产记成 1M"
        )

    def test_mixed_pattern_does_not_match_1m(self):
        pat = REGISTRY[SIBLING]["pgrep_pattern"]
        assert not re.search(pat, serve_cmdline(folder_of(REGISTRY[NEW_CHAIN]))), (
            "生产的 pattern 命中了 1M 链路 —— TUI 会同时点亮两个 profile"
        )


# ──────────────────── 1M 条目与 YAML 事实源一致 ────────────────────


class TestNewChainMatchesYaml:
    def test_pgrep_matches_yaml(self):
        assert REGISTRY[NEW_CHAIN]["pgrep_pattern"] == MODELS[NEW_CHAIN]["model"]["pgrep_pattern"]

    def test_systemd_service_matches_yaml(self):
        assert REGISTRY[NEW_CHAIN]["systemd_service"] == MODELS[NEW_CHAIN]["service"]["name"]

    def test_start_script_points_at_yaml_cli(self):
        expected = os.path.join(ROOT, MODELS[NEW_CHAIN]["folder"],
                                MODELS[NEW_CHAIN]["service"]["cli_name"])
        assert os.path.expanduser(REGISTRY[NEW_CHAIN]["start_script"]) == expected

    def test_model_points_at_shadow_dir(self):
        """1M 加载的是影子目录（config.json 由 make_longctx_config.py 派生），
        不是检查点 —— 注册表若指检查点，TUI 的展示会谎报实际加载路径。"""
        shadow = MODELS[NEW_CHAIN]["sglang"]["shadow_model_dir"]
        assert REGISTRY[NEW_CHAIN]["model"] == shadow
        assert os.path.basename(shadow) in REGISTRY[NEW_CHAIN]["pgrep_pattern"]

    def test_context_length_arg(self):
        assert REGISTRY[NEW_CHAIN]["args"]["context-length"] == 1048576
