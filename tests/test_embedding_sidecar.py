"""RAG 嵌入 sidecar 的不变式 —— 纯离线，不碰 GPU / 9070 / 9075 / 15721。

为什么需要这个文件
──────────────────
嵌入 sidecar（Qwen3-Embedding-8B @ 9075）不是一条「可切换链路」，它依附在
`sglang-coder390-mixed-prod` 上。这种依附关系有两个地方会静默坏掉：

  1. **启动顺序**：SGLang 的 --mem-fraction-static 是相对「启动那一刻的空闲
     显存」算的（kv_cache_configurator.py: slack = pre*(1-frac)）。8B 权重
     15.27 GiB，若它先于 27B 起来，27B 会在 KV 池分配阶段直接失败
     「Loaded weights leave no GPU memory」。反过来则两条都成立。
     ⇒ 时序只能靠 start.sh 里的「等主链 ready + 显存预检」和 wrapper 里的
       调用顺序保证，没有任何运行时机制会替你兜底。

  2. **路由可见性**：agent 写死 `qwen3-embedding-8b`。这条路由由
     generate-litellm-config.py 从 models/*.yaml 里 kind: embedding 的
     profile 派生。profile 一改名/改端口，配置就悄悄少一条路由，
     而 15721 的 /health 照样 200（AGENTS.md 里那个「全绿但坏的」老毛病）。

本文件锁的就是这两类「不报错但坏掉」的东西。

运行： python3 -m pytest tests/test_embedding_sidecar.py -v
"""

import json
import os
import re
import subprocess
import sys

import pytest
import yaml

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)

MODELS_DIR = os.path.join(ROOT, "model-deploy", "models")
EMBED_ID = "sglang-coder390-embed-prod"
PARENT_ID = "sglang-coder390-mixed-prod"
EMBED_PORT = 9075
SERVED_NAME = "qwen3-embedding-8b"


def _load(path):
    with open(path) as f:
        return yaml.safe_load(f)


EMBED = _load(os.path.join(MODELS_DIR, f"{EMBED_ID}.yaml"))
PARENT = _load(os.path.join(MODELS_DIR, f"{PARENT_ID}.yaml"))


def _read(*parts):
    with open(os.path.join(ROOT, *parts)) as f:
        return f.read()


# ──────────────────── profile 本身 ────────────────────


class TestProfileShape:
    def test_kind_is_embedding(self):
        assert EMBED.get("kind") == "embedding", (
            "kind: embedding 是生成器的开关：它决定跳过 e2e/proxy-profile，"
            "并让 LiteLLM 配置注入嵌入路由"
        )

    def test_is_embedding_flag_on(self):
        assert EMBED["sglang"]["is_embedding"] is True, (
            "少了 --is-embedding，9075 会对 /v1/embeddings 回 400 "
            "(实测: 'This model does not appear to be an embedding model')"
        )

    def test_port_is_not_9070(self):
        assert EMBED["network"]["port"] == EMBED_PORT
        assert EMBED["network"]["port"] != 9070, "sidecar 绝不与聊天链路抢 9070"

    def test_kv_pool_has_a_cap(self):
        """不封顶时 8B 会吃出 18,884 token，实测只剩 1.1 GiB 空闲。"""
        cap = EMBED["sglang"].get("max_total_tokens")
        assert isinstance(cap, int) and cap > 0, "max_total_tokens 必须显式给出"
        assert cap <= 16384, f"KV 池上限 {cap} 太大：卡片留白会低于 1.5 GiB"

    def test_min_free_mib_covers_weights_plus_runtime(self):
        """8B bf16 权重 15.27 GiB（含未 tie 的 lm_head 1.24 GiB）+ 运行时 ~1.7 GiB。"""
        need = EMBED["sglang"].get("min_free_mib")
        assert isinstance(need, int)
        assert need >= 17000, f"min_free_mib={need} 低于权重(15.27GiB)+运行时，预检形同虚设"

    def test_waits_for_parent(self):
        svc = EMBED["service"]
        assert svc.get("part_of") == f"{PARENT['service']['name']}.service"
        assert svc.get("waits_for_port") == PARENT["network"]["port"]

    def test_served_name_is_stable(self):
        """agent 侧写死这个名字；改名等于让所有 RAG 客户端 400。"""
        assert EMBED["model"]["served_name"] == SERVED_NAME


# ──────────────────── 生成物：start.sh ────────────────────


class TestGeneratedStartScript:
    @pytest.fixture(scope="class")
    def start_sh(self):
        return _read(EMBED["folder"], "start.sh")

    def test_guards_its_own_port(self, start_sh):
        assert f'guard_port {EMBED_PORT} "{EMBED_ID}"' in start_sh
        assert "guard_port9070" not in start_sh, (
            "9075 的服务不该用 9070 的互斥门：那条断言「9070 必须空」"
            "会让 sidecar 在主链运行时永远起不来"
        )

    def test_passes_embedding_flags(self, start_sh):
        assert "--is-embedding" in start_sh
        assert f"--max-total-tokens {EMBED['sglang']['max_total_tokens']}" in start_sh
        assert "--disable-cuda-graph" in start_sh
        assert f"--served-model-name {SERVED_NAME}" in start_sh

    def test_waits_for_parent_before_touching_memory(self, start_sh):
        """顺序：等主链 ready → 查显存 → 起服务。颠倒就是 OOM。"""
        wait_idx = start_sh.index("WAIT_UNIT=")
        free_idx = start_sh.index("FREE_MIB=")
        serve_idx = start_sh.index("sglang serve")
        assert wait_idx < free_idx < serve_idx

    def test_refuses_when_parent_unit_is_not_running(self, start_sh):
        """主链没跑时若放行，14 GiB 会被 sidecar 占住，主链永远起不来。"""
        assert "is-active" in start_sh
        assert "不能单独启动" in start_sh


# ──────────────────── 生成物：systemd unit ────────────────────


class TestGeneratedUnit:
    @pytest.fixture(scope="class")
    def unit(self):
        return _read(EMBED["folder"], "services", f"{EMBED['service']['name']}.service")

    def test_part_of_parent(self, unit):
        assert f"PartOf={PARENT['service']['name']}.service" in unit, (
            "没有 PartOf，stop 主链后 sidecar 会继续占着 14 GiB"
        )

    def test_ordered_after_parent(self, unit):
        assert f"After={PARENT['service']['name']}.service" in unit


# ──────────────────── 主链 wrapper 的生命周期接线 ────────────────────


class TestChainWrapperWiring:
    @pytest.fixture(scope="class")
    def wrapper(self):
        return _read(PARENT["folder"], PARENT["service"]["cli_name"])

    def test_start_does_not_auto_start_the_sidecar(self, wrapper):
        """**独立**：主链启动绝不拉起嵌入（否则 92 GiB 长驻，训练没显存）。

        2026-10-22 的实测事故：主链 73 GiB + sidecar 19.5 GiB 常驻，卡片只剩
        89 MiB，用户的 YOLO 训练被挤在 3.7 GiB 里。所以这条是硬约束：
        start() 里既不能有 start_embedding，也不能直接 systemctl start 它。
        """
        body = wrapper[wrapper.index("start() {"):wrapper.index("stop() {")]
        assert "start_embedding" not in body
        assert f'systemctl --user start "$EMBED_SERVICE"' not in body

    def test_start_tells_you_how_to_get_embeddings(self, wrapper):
        """不自动起，但必须让人知道怎么起 —— 否则就是「功能消失了」。"""
        body = wrapper[wrapper.index("start() {"):wrapper.index("stop() {")]
        assert "qwen3_embed start" in body

    def test_stop_still_reclaims_the_sidecar(self, wrapper):
        """停主链要顺手回收 19 GiB，不能留「没人用却占显存」的孤儿。"""
        body = wrapper[wrapper.index("stop() {"):wrapper.index("# ─── restart")]
        assert "stop_embedding" in body
        assert body.index("stop_embedding") < body.index("systemctl --user stop \"$SERVICE_NAME\""), (
            "先停 sidecar 再停主链：否则主链退出时 sidecar 还在吃显存"
        )

    def test_status_surfaces_sidecar(self, wrapper):
        assert "RAG Embedding sidecar" in wrapper

    def test_embedding_ids_match_profile(self, wrapper):
        assert EMBED["service"]["name"] in wrapper
        assert str(EMBED["network"]["port"]) in wrapper
        assert PARENT["network"]["port"] == 9070  # 主链仍是 9070


# ──────────────────── 独立 CLI（qwen3_embed）────────────────────


class TestStandaloneCli:
    """sidecar 的入口只有一处实现：sglang-coder390-embed-prod/qwen3_embed。"""

    @pytest.fixture(scope="class")
    def cli_path(self):
        return os.path.join(ROOT, EMBED["folder"], "qwen3_embed")

    @pytest.fixture(scope="class")
    def cli(self, cli_path):
        assert os.path.isfile(cli_path), "缺独立 CLI：它不该只能靠主链启动"
        with open(cli_path) as f:
            return f.read()

    def test_declared_in_profile(self):
        assert EMBED["service"]["cli_name"] == "qwen3_embed"

    def test_is_executable(self, cli_path):
        assert os.access(cli_path, os.X_OK), "CLI 必须可执行（要软链进 ~/.local/bin）"

    def test_has_the_four_verbs(self, cli):
        for verb in ("start", "stop", "status", "test"):
            assert re.search(rf"^\s*{verb}\)", cli, re.M), f"缺子命令 {verb}"

    def test_start_requires_the_main_chain(self, cli):
        """顺序铁律不能因为「独立」而失效：主链没在跑就拒绝启动。"""
        body = cli[cli.index("start() {"):cli.index("# ─── stop")]
        assert "main_up" in body
        assert "FATAL" in body

    def test_main_up_does_not_depend_on_slow_health(self, cli):
        """GPU 被训练压住时主链 /health 要 7 s（实测），拿它当门禁会误判。"""
        body = cli[cli.index("main_up() {"):cli.index("gpu_free_mib() {")]
        assert "is-active" in body
        assert "health" not in body

    def test_test_verb_delegates_to_the_single_smoke_impl(self, cli):
        assert "scripts/embed-smoke.py" in cli

    def test_stop_reports_freed_memory(self, cli):
        """释放多少要报数：用户就是靠这个判断能不能开始训练。"""
        body = cli[cli.index("stop() {"):cli.index("# ─── status")]
        assert "gpu_free_mib" in body


# ──────────────────── 链路身份隔离 ────────────────────


class TestChainIdentityIsolation:
    """sidecar 绝不能被读成「当前链路」。

    watchdog 的 detect_current_model 只做一件事：认出在跑的是哪条链路，
    真出故障时按这个名字恢复。若 sidecar 被认成链路，它就会去跑一个
    不存在的 CLI —— 2026-10-15 那次「静默恢复成另一条链路」的同类事故。
    """

    @staticmethod
    def _serve_cmdline(folder):
        sys.path.insert(0, TESTS_DIR)
        from test_chain_identity import serve_cmdline
        return serve_cmdline(folder)

    def test_sidecar_is_not_a_chain(self):
        sys.path.insert(0, os.path.join(ROOT, "deploy-lib"))
        from deploylib.models import detect_cli_name, is_chain, known_cli_names

        assert is_chain(EMBED) is False
        cl = self._serve_cmdline(EMBED["folder"])
        assert cl, "解析不出 sidecar 的 serve 命令行"
        assert detect_cli_name(cl) is None, "sidecar 被认成了链路"
        assert EMBED["service"]["name"] not in known_cli_names(), (
            "sidecar 出现在 watchdog 的「可恢复 CLI」列表里"
        )

    def test_sidecar_pattern_does_not_match_chat_cmdline(self):
        """两条命令行只在模型路径上分叉 —— 这是它们互不误判的唯一保证。"""
        chat = self._serve_cmdline(PARENT["folder"])
        assert chat
        assert not re.search(EMBED["model"]["pgrep_pattern"], chat)

    def test_chat_chain_still_identifies_as_itself(self):
        sys.path.insert(0, os.path.join(ROOT, "deploy-lib"))
        from deploylib.models import detect_cli_name

        chat = self._serve_cmdline(PARENT["folder"])
        assert detect_cli_name(chat) == PARENT["service"]["cli_name"]


# ──────────────────── LiteLLM 路由 ────────────────────

class TestLiteLLMRoute:
    def test_template_has_placeholder(self):
        tpl = _read("proxy-switch", "litellm-proxy-config.template.yaml")
        assert "__EMBEDDING_BLOCK__" in tpl

    def test_generator_emits_route_from_yaml(self):
        """路由必须由 YAML 事实源派生，而不是运行时探测 9075。

        探测式的坏处：sidecar 每次起落都要重启 15721，还要拿聊天链路赌一次。
        """
        code = (
            "import sys; sys.path.insert(0, 'proxy-switch');\n"
            "from importlib import import_module\n"
            "import importlib.util\n"
            "spec = importlib.util.spec_from_file_location('gen', 'proxy-switch/core/generate-litellm-config.py')\n"
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
            "print(m.embedding_block())\n"
        )
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                             capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        block = out.stdout
        assert f"model_name: '{SERVED_NAME}'" in block
        assert f"api_base: http://127.0.0.1:{EMBED_PORT}/v1" in block
        assert "mode: embedding" in block
        assert "openai/" in block, "嵌入走 OpenAI 兼容通道（anthropic/ 是给 Messages API 的）"

    def test_generated_config_on_disk_has_route(self):
        """已经跑过 register_litellm 的机器上，落盘配置必须含这条路由。"""
        path = os.path.join(ROOT, "proxy-switch", "litellm-proxy-config.yaml")
        if not os.path.exists(path):
            pytest.skip("no generated proxy config in this checkout")
        with open(path) as f:
            cfg = yaml.safe_load(f)
        names = [m["model_name"] for m in cfg.get("model_list", [])]
        assert SERVED_NAME in names, f"落盘配置缺嵌入路由，现有: {names}"
