"""门 0（scripts/rope_config_gate.py）纯单元测试 —— 不碰 GPU / 9070 / 15721 / sglang。

为什么需要这一层
────────────────
把 context_length 抬到 checkpoint 原生 max_position_embeddings 之上，错法有两种，
其中一种**服务器照样正常启动**（少 rope_theta → 回落到 1e4；少 mrope_* → 从
YaRNScalingMRotaryEmbedding 退化成 1-D rope）。这类错误短请求成功、日志干净，
只有「按引擎真实调用链复算 rope」才抓得到 —— 那就是门 0 的 audit()。

本文件的价值：
  1. 给 audit() 的每个判据一个反向用例（坏配置必须 FAIL，不是「看着行」）；
  2. 把 profile YAML 里的 override 钉死在 CI 上：谁改少了 key、把 factor 改成
     和 context_length 不匹配，云 runner 上就会红（不需要 GPU、不需要模型权重）；
  3. 守住「纯逻辑层不依赖 torch/sglang」这条设计约束 —— 靠它，这个门才能进
     云 CI，而不是只在有 GPU 的机器上跑。

运行： python3 -m pytest tests/test_rope_config_gate.py -v
"""

import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)

import make_longctx_config as ML  # noqa: E402
import rope_config_gate as G  # noqa: E402

# ──────────────────────────────────────────────────────────────
# fixtures: 该 checkpoint 的原生 rope_parameters（2026-10-19 实测）
# ──────────────────────────────────────────────────────────────
# 来源: config.json → text_config.rope_parameters。
# 注意它同时带 rope_type 与 legacy 别名 type（transformers 5.x 行为）。
# 这些值不是猜的：scripts/rope_config_gate.py --profile … 会在本地用真实
# config.json 复核，且 config_identity 检查把结论钉在 config.json 的 sha256 上。
NATIVE_ROPE_PARAMS = {
    "rope_type": "default",
    "type": "default",
    "rope_theta": 10000000,
    "mrope_interleaved": True,
    "mrope_section": [11, 11, 10],
    "partial_rotary_factor": 0.25,
}
NATIVE_MAX_POSITION = 262144
NATIVE_EXPECTED = {k: v for k, v in NATIVE_ROPE_PARAMS.items() if k != "type"}

# 冻结的原生 text_config（只保留生成器关心的键 + 两个结构键用于「键不丢」断言）
NATIVE_TEXT_CONFIG = {
    "hidden_size": 5120,
    "num_hidden_layers": 64,
    "num_attention_heads": 40,
    "num_key_value_heads": 4,
    "head_dim": 256,
    "layer_types": ["full_attention"] * 4,
    "max_position_embeddings": NATIVE_MAX_POSITION,
    "rope_parameters": dict(NATIVE_ROPE_PARAMS),
}


def frozen_base_config():
    """最小可用的完整 config（结构同检查点：text_config 嵌套）。"""
    return {"model_type": "qwen3_5", "text_config": dict(NATIVE_TEXT_CONFIG)}


# 「贴对了」的完整 override（7 key）
FULL_OVERRIDE = G.expected_rope_params(NATIVE_ROPE_PARAMS, NATIVE_MAX_POSITION, 4.0)
# 「看着像对了」的朴素 override（只有 yarn 三元组）—— 实测会静默退化
NAIVE_OVERRIDE = {
    "rope_type": "yarn",
    "factor": 4.0,
    "original_max_position_embeddings": NATIVE_MAX_POSITION,
}


def facts_1m(**over):
    """1M profile 的「事实字典」（audit() 的输入）。默认全对。"""
    f = dict(
        target_context=1048576,
        factor=4.0,
        native_max_position=NATIVE_MAX_POSITION,
        native_expected=dict(NATIVE_EXPECTED),
        effective_rope=dict(FULL_OVERRIDE),
        effective_max_position=NATIVE_MAX_POSITION,
        rope_class=G.EXPECTED_YARN_CLASS,
        base=10000000,
        cache_rows=1048576,
        derived_native_context=NATIVE_MAX_POSITION,
        negative_raises=True,
        positive_ok=True,
        positive_ctx=1048576,
        config_sha256="a" * 64,
        draft={"polluted": True, "clean_text_type": "NoneType",
               "polluted_text_type": "dict"},
        num_draft_tokens_explicit=True,
        # 影子目录机制（2026-10-20 起）
        shadow_model_dir="/tmp/shadow-1m",
        legacy_override=None,
        text_config_keys_native=34,
        text_config_keys_effective=34,
        hf_text_config_ok=True,
        shadow_current=True,
    )
    f.update(over)
    return f


def statuses(checks):
    return {c.name: c.status for c in checks}


# ──────────────────── expected_rope_params ────────────────────

class TestExpectedOverride:
    def test_has_all_seven_keys(self):
        assert set(FULL_OVERRIDE) == set(G.OVERRIDE_ROPE_KEYS)

    def test_preserves_native_semantic_values(self):
        assert FULL_OVERRIDE["rope_theta"] == 10000000
        assert FULL_OVERRIDE["mrope_interleaved"] is True
        assert FULL_OVERRIDE["mrope_section"] == [11, 11, 10]
        assert FULL_OVERRIDE["partial_rotary_factor"] == 0.25

    def test_sets_yarn_trio(self):
        assert FULL_OVERRIDE["rope_type"] == "yarn"
        assert FULL_OVERRIDE["factor"] == 4.0
        assert FULL_OVERRIDE["original_max_position_embeddings"] == NATIVE_MAX_POSITION

    def test_original_max_comes_from_config_not_rope_params(self):
        # rope_parameters 里没有 max_position_embeddings，必须由调用者给
        assert G.expected_rope_params({}, 131072, 2.0)[
            "original_max_position_embeddings"] == 131072

    def test_factor_scales_with_target(self):
        for factor, ctx in ((2.0, 524288), (3.0, 786432), (4.0, 1048576)):
            params = G.expected_rope_params(NATIVE_ROPE_PARAMS, NATIVE_MAX_POSITION, factor)
            assert params["factor"] * NATIVE_MAX_POSITION == ctx

    def test_wrap_shape_matches_cli_args(self):
        wrapped = G.wrap_text_config(FULL_OVERRIDE)
        assert list(wrapped) == ["text_config"]
        assert wrapped["text_config"]["rope_parameters"] == FULL_OVERRIDE


# ──────────────────── verdict / 退出码 ────────────────────

class TestVerdict:
    def test_all_pass(self):
        assert G.verdict([G.Check("a", G.PASS, ""), G.Check("b", G.PASS, "")]) == 0

    def test_warn_does_not_fail(self):
        assert G.verdict([G.Check("a", G.WARN, ""), G.Check("b", G.PASS, "")]) == 0

    def test_norun_is_refused(self):
        # 「没测到」不等于「通过」
        assert G.verdict([G.Check("a", G.NORUN, ""), G.Check("b", G.PASS, "")]) == 3

    def test_fail_beats_norun(self):
        assert G.verdict([G.Check("a", G.NORUN, ""), G.Check("b", G.FAIL, "")]) == 1


# ──────────────────── override_completeness ────────────────────

class TestOverrideCompleteness:
    def test_full_override_passes(self):
        assert G.check_override_completeness(
            NATIVE_EXPECTED, FULL_OVERRIDE).status == G.PASS

    def test_rope_type_alias_may_change(self):
        # 原生同时有 rope_type/type；override 后两者变 yarn 都属正常，不是「改错」
        eff = dict(FULL_OVERRIDE, type="yarn")
        assert G.check_override_completeness(NATIVE_EXPECTED, eff).status == G.PASS

    @pytest.mark.parametrize("dropped", ["rope_theta", "mrope_interleaved",
                                         "mrope_section", "partial_rotary_factor"])
    def test_each_dropped_key_fails(self, dropped):
        eff = {k: v for k, v in FULL_OVERRIDE.items() if k != dropped}
        check = G.check_override_completeness(NATIVE_EXPECTED, eff)
        assert check.status == G.FAIL
        assert dropped in check.detail

    def test_changed_native_value_fails(self):
        eff = dict(FULL_OVERRIDE, rope_theta=10000)
        check = G.check_override_completeness(NATIVE_EXPECTED, eff)
        assert check.status == G.FAIL
        assert "rope_theta" in check.detail

    def test_empty_effective_fails(self):
        # override 根本没进 text_config
        check = G.check_override_completeness(NATIVE_EXPECTED, {})
        assert check.status == G.FAIL

    def test_naive_override_lists_exactly_four_missing(self):
        check = G.check_override_completeness(NATIVE_EXPECTED, NAIVE_OVERRIDE)
        assert check.status == G.FAIL
        for key in ("rope_theta", "mrope_interleaved", "mrope_section",
                    "partial_rotary_factor"):
            assert key in check.detail


# ──────────────────── scaling_params ────────────────────

class TestScalingParams:
    def test_full_override_passes(self):
        assert G.check_scaling_params(
            NATIVE_EXPECTED, FULL_OVERRIDE, 4.0, NATIVE_MAX_POSITION,
            NATIVE_MAX_POSITION, expect_yarn=True).status == G.PASS

    def test_missing_rope_theta_fails(self):
        # 这是最阴的一条：rope_type/factor 都对，只有 theta 静默回落到 1e4
        check = G.check_scaling_params(
            NATIVE_EXPECTED, NAIVE_OVERRIDE, 4.0, NATIVE_MAX_POSITION,
            NATIVE_MAX_POSITION, expect_yarn=True)
        assert check.status == G.FAIL
        assert "rope_theta" in check.detail

    def test_wrong_factor_fails(self):
        eff = dict(FULL_OVERRIDE, factor=2.0)
        check = G.check_scaling_params(NATIVE_EXPECTED, eff, 4.0,
                                       NATIVE_MAX_POSITION, NATIVE_MAX_POSITION,
                                       expect_yarn=True)
        assert check.status == G.FAIL and "factor" in check.detail

    def test_wrong_original_max_fails(self):
        eff = dict(FULL_OVERRIDE, original_max_position_embeddings=131072)
        check = G.check_scaling_params(NATIVE_EXPECTED, eff, 4.0,
                                       NATIVE_MAX_POSITION, NATIVE_MAX_POSITION,
                                       expect_yarn=True)
        assert check.status == G.FAIL
        assert "original_max_position_embeddings" in check.detail

    def test_touched_max_position_fails(self):
        # 改 max_position_embeddings 会把 cos/sin cache 覆盖范围放大 factor 倍
        check = G.check_scaling_params(
            NATIVE_EXPECTED, FULL_OVERRIDE, 4.0, NATIVE_MAX_POSITION,
            NATIVE_MAX_POSITION * 4, expect_yarn=True)
        assert check.status == G.FAIL
        assert "max_position_embeddings" in check.detail

    def test_no_scaling_needed_is_pass(self):
        native = dict(NATIVE_ROPE_PARAMS)
        assert G.check_scaling_params(NATIVE_EXPECTED, native, 0.0, NATIVE_MAX_POSITION,
                                      NATIVE_MAX_POSITION,
                                      expect_yarn=False).status == G.PASS

    def test_unexpected_yarn_without_extension_is_warn(self):
        assert G.check_scaling_params(
            NATIVE_EXPECTED, FULL_OVERRIDE, 4.0, NATIVE_MAX_POSITION,
            NATIVE_MAX_POSITION, expect_yarn=False).status == G.WARN


# ──────────────────── rope_dispatch ────────────────────

class TestDispatch:
    def test_expected_class_passes(self):
        assert G.check_dispatch("YaRNScalingMRotaryEmbedding", True).status == G.PASS

    def test_degraded_class_fails_with_mrope_hint(self):
        check = G.check_dispatch("YaRNScalingRotaryEmbedding", True)
        assert check.status == G.FAIL
        assert "mrope" in check.detail and "mrope" in check.hint

    def test_native_class_with_extension_fails(self):
        # override 完全没生效：还是原生 MRotaryEmbedding
        assert G.check_dispatch("MRotaryEmbedding", True).status == G.FAIL

    def test_native_class_without_extension_passes(self):
        assert G.check_dispatch("MRotaryEmbedding", False).status == G.PASS

    def test_missing_class_is_refused(self):
        assert G.check_dispatch("", True).status == G.NORUN


# ──────────────────── base / cache ────────────────────

class TestBaseAndCache:
    def test_base_matches_native(self):
        assert G.check_base(NATIVE_EXPECTED, 10000000).status == G.PASS

    def test_base_1e4_fails(self):
        # 朴素 override 的实测现象：base 静默变 1e4
        check = G.check_base(NATIVE_EXPECTED, 10000.0)
        assert check.status == G.FAIL and "rope_theta" in check.detail

    def test_base_unknown_is_refused(self):
        assert G.check_base(NATIVE_EXPECTED, None).status == G.NORUN

    def test_cache_covers_target(self):
        assert G.check_cache(1048576, 1048576, 1048576).status == G.PASS

    def test_cache_short_of_target_fails(self):
        # 例如忘了把 factor 从 1 调开：cache 还停在原生 262144
        check = G.check_cache(262144, 1048576, 262144)
        assert check.status == G.FAIL

    def test_cache_inconsistent_with_factor_is_warn(self):
        check = G.check_cache(1048576, 1048576, 524288)
        assert check.status == G.WARN

    def test_cache_unknown_is_refused(self):
        assert G.check_cache(None, 1048576, 1048576).status == G.NORUN


# ──────────────────── negative / positive test ────────────────────

class TestDeriveContextLength:
    def test_negative_test_raises_is_pass(self):
        assert G.check_negative_test(262144, 1048576, True, True).status == G.PASS

    def test_negative_test_not_raising_fails(self):
        # 引擎默默接受了「只抬 context」，等于放行静默错配置
        assert G.check_negative_test(262144, 1048576, False, True).status == G.FAIL

    def test_negative_test_inapplicable_when_no_extension(self):
        check = G.check_negative_test(262144, 262144, None, expect_yarn=False)
        assert check.status == G.WARN
        assert G.verdict([check]) == 0  # 不适用 ≠ 失败

    def test_negative_test_missing_derived_is_refused(self):
        assert G.check_negative_test(None, 1048576, True, True).status == G.NORUN

    def test_positive_test_ok(self):
        assert G.check_positive_test(True, 1048576, 1048576, True).status == G.PASS

    def test_positive_test_wrong_ctx_fails(self):
        assert G.check_positive_test(True, 262144, 1048576, True).status == G.FAIL

    def test_positive_test_failure_fails(self):
        check = G.check_positive_test(False, None, 1048576, True)
        assert check.status == G.FAIL and "env" in check.hint

    def test_positive_test_inapplicable_when_no_extension(self):
        assert G.check_positive_test(None, None, 262144, False).status == G.WARN


# ──────────────────── draft（风险观测，非判决） ────────────────────

class TestDraft:
    def test_no_draft_is_warn_not_refused(self):
        check = G.check_draft(None, True)
        assert check.status == G.WARN
        assert G.verdict([check]) == 0

    def test_no_override_is_pass(self):
        assert G.check_draft({"polluted": False, "skipped_no_override": True},
                             True).status == G.PASS

    def test_clean_draft_is_pass(self):
        assert G.check_draft({"polluted": False}, True).status == G.PASS

    def test_polluted_with_explicit_num_draft_tokens_is_warn(self):
        check = G.check_draft({"polluted": True, "clean_text_type": "NoneType",
                               "polluted_text_type": "dict",
                               "draft_rope_class": "YaRNScalingRotaryEmbedding",
                               "draft_cache_rows": 1048576}, True)
        assert check.status == G.WARN
        assert G.verdict([check]) == 0

    def test_polluted_without_explicit_num_draft_tokens_fails(self):
        # 不给显式值时才会走进 speculative_hook.py 的推断分支
        check = G.check_draft({"polluted": True, "clean_text_type": "NoneType",
                               "polluted_text_type": "dict"}, False)
        assert check.status == G.FAIL
        assert "num_draft_tokens" in check.hint


# ──────────────────── audit：端到端 ────────────────────

class TestAudit:
    def test_good_1m_config_passes(self):
        checks = G.audit(facts_1m())
        assert statuses(checks)["override_completeness"] == G.PASS
        assert statuses(checks)["rope_dispatch"] == G.PASS
        assert G.verdict(checks) == 0

    def test_naive_override_fails_on_four_axes(self):
        checks = G.audit(facts_1m(effective_rope=dict(NAIVE_OVERRIDE),
                                  rope_class="YaRNScalingRotaryEmbedding",
                                  base=10000.0))
        st = statuses(checks)
        assert st["override_completeness"] == G.FAIL
        assert st["scaling_params"] == G.FAIL
        assert st["rope_dispatch"] == G.FAIL
        assert st["rope_base"] == G.FAIL
        assert G.verdict(checks) == 1

    def test_prod_profile_without_extension_passes(self):
        # 未扩上下文（如生产 262144）：不该有 YaRN，也不该被判「没测到」
        checks = G.audit(dict(
            facts_1m(),
            target_context=NATIVE_MAX_POSITION,
            effective_rope=dict(NATIVE_ROPE_PARAMS),
            rope_class="MRotaryEmbedding",
            cache_rows=NATIVE_MAX_POSITION,
            derived_native_context=NATIVE_MAX_POSITION,
            negative_raises=False,   # 未扩上下文时不会抛错，属正常
            positive_ok=True, positive_ctx=NATIVE_MAX_POSITION,
            draft={"polluted": False, "skipped_no_override": True},
        ))
        assert G.verdict(checks) == 0

    def test_no_measurement_is_refused(self):
        # 探测失败（无 base/cache/class）：不许判 PASS，也不许判 FAIL
        checks = G.audit(facts_1m(base=None, cache_rows=None, rope_class=""))
        assert G.verdict(checks) == 3

    def test_config_sha_mismatch_fails(self):
        checks = G.audit(facts_1m(expected_config_sha="b" * 64))
        st = statuses(checks)
        assert st["config_identity"] == G.FAIL
        assert G.verdict(checks) == 1

    def test_cache_shorter_than_target_fails(self):
        checks = G.audit(facts_1m(cache_rows=262144))
        assert statuses(checks)["cos_sin_cache"] == G.FAIL


# ──────────────────── profile YAML 钉死（CI 里跑得动） ────────────────────

PROFILE_1M = os.path.join(ROOT, "model-deploy", "models", "sglang-coder390-1m-prod.yaml")


class TestProfileYamlIsConsistent:
    """profile YAML 是单一事实源 → 它的 override 必须过门 0 的**离线**判据。

    这组用例是「把门 0 的结论钉进 CI」：云 runner 没有模型权重，但能读 YAML，
    于是用它 + 冻结的原生参数 fixture 复算 audit()。
    真实 config.json 的一致性由本地跑 --profile 复核（config_identity 检查 sha256）。
    """

    @pytest.fixture(scope="class")
    def profile(self):
        yaml = pytest.importorskip("yaml")
        with open(PROFILE_1M) as fh:
            return yaml.safe_load(fh)

    def test_profile_exists(self):
        assert os.path.isfile(PROFILE_1M)

    def test_uses_shadow_model_dir_not_legacy_override(self, profile):
        """机制必须是影子目录：浅 setattr 的 override 会整体替换 text_config。"""
        sglang = profile["sglang"]
        assert sglang.get("shadow_model_dir"), "长上下文必须走 shadow_model_dir"
        assert "json_model_override_args" not in sglang, (
            "--json-model-override-args 会把 text_config 整体替换（34 键→1），"
            "2026-10-20 实测启动即崩，不许回来"
        )

    def test_context_length_is_native_times_integer_factor(self, profile):
        ctx = profile["sglang"]["context_length"]
        assert ctx % NATIVE_MAX_POSITION == 0
        assert ctx // NATIVE_MAX_POSITION == 4

    def test_generated_config_is_complete_yarn(self, profile):
        """生成器产出的 rope_parameters 必须 7 key 齐、且非 rope 值照抄原生。"""
        cfg = ML.build_longctx_config(frozen_base_config(),
                                      profile["sglang"]["context_length"])
        params = cfg["text_config"]["rope_parameters"]
        for key in ("rope_type", "factor", "original_max_position_embeddings",
                    "rope_theta", "mrope_interleaved", "mrope_section",
                    "partial_rotary_factor"):
            assert key in params, f"生成的 rope_parameters 缺 {key}"
        assert params["rope_type"] == "yarn"
        assert params["factor"] == 4.0
        assert params["original_max_position_embeddings"] == NATIVE_MAX_POSITION
        for key in ("rope_theta", "mrope_interleaved", "mrope_section",
                    "partial_rotary_factor"):
            assert params[key] == NATIVE_ROPE_PARAMS[key], key

    def test_generation_preserves_every_text_config_key(self, profile):
        """这就是 2026-10-20 那个 bug 的回归网：键一个都不能少。"""
        base = frozen_base_config()
        cfg = ML.build_longctx_config(base, profile["sglang"]["context_length"])
        assert set(cfg["text_config"]) == set(base["text_config"])
        assert len(cfg["text_config"]) == len(base["text_config"])
        assert cfg["text_config"]["max_position_embeddings"] == NATIVE_MAX_POSITION

    def test_profile_audits_as_pass_offline(self, profile):
        """用生成的 rope 参数 + 冻结原生 fixture 复算：应 PASS（云 runner 可跑）。"""
        ctx = profile["sglang"]["context_length"]
        params = ML.build_longctx_config(frozen_base_config(), ctx)[
            "text_config"]["rope_parameters"]
        spec = profile["sglang"]["speculative"]
        checks = G.audit(dict(
            facts_1m(),
            target_context=ctx,
            effective_rope=dict(params, type="yarn"),
            rope_class=G.EXPECTED_YARN_CLASS,
            cache_rows=int(NATIVE_MAX_POSITION * params["factor"]),
            base=params["rope_theta"],
            num_draft_tokens_explicit=spec.get("num_draft_tokens") is not None,
        ))
        assert G.verdict(checks) == 0

    def test_allow_longer_context_and_draft_path_present(self, profile):
        sglang = profile["sglang"]
        # 没有 env 放行 → 1M 直接 ValueError；没有草稿路径 → 探不到草稿耦合
        assert sglang["allow_longer_context"] is True
        assert sglang["speculative"]["draft_model_path"]

    def test_ci_status_disabled(self, profile):
        # 这条链路要 offload 生产才能启动，绝不许 CI 自动选中
        assert profile["ci_status"] == "disabled"

    def test_explicit_num_draft_tokens(self, profile):
        assert profile["sglang"]["speculative"]["num_draft_tokens"] is not None

    def test_gate_cli_refuses_without_measurement(self):
        """CLI 跑不出测量时必须 REFUSED，而不是崩、也不是「通过」。

        云 CI 只有 pytest/pyyaml/jinja2/aiohttp（没有 torch/sglang）。不存在
        的模型目录 → ProbeUnavailable → 退出码 3。
        """
        proc = subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "rope_config_gate.py"),
             "--model-path", "/nonexistent/model/dir", "--context-length", "1048576"],
            capture_output=True, text=True, timeout=120,
            env=dict(os.environ, PYTHONPATH=""))
        assert proc.returncode == 3, proc.stdout + proc.stderr
        assert "REFUSED" in (proc.stdout + proc.stderr)

    def test_module_import_pulls_in_no_heavy_deps(self):
        """纯逻辑层不许在模块级拖进 torch/sglang —— 这是它能进云 CI 的前提。"""
        code = (
            "import sys;"
            "sys.path.insert(0, %r);"
            "import rope_config_gate as g;"
            "assert 'torch' not in sys.modules, 'torch 被模块级拖进来了';"
            "assert 'sglang' not in sys.modules, 'sglang 被模块级拖进来了';"
            "assert callable(g.audit) and callable(g.verdict)"
        ) % SCRIPTS
        proc = subprocess.run([sys.executable, "-c", code],
                              capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stdout + proc.stderr

    def test_gate_cli_json_mode_is_machine_readable(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "rope_config_gate.py"),
             "--model-path", "/nonexistent/model/dir", "--context-length", "1048576",
             "--json"],
            capture_output=True, text=True, timeout=120)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        assert proc.returncode == 3
        assert payload["verdict"] == "REFUSED" and payload["exit_code"] == 3
