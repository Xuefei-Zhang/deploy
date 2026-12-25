"""scripts/make_longctx_config.py 的单元测试 —— 全离线，不碰 GPU / 9070。

为什么这个文件存在
──────────────────
2026-10-20 的事故：1M profile 用 `--json-model-override-args` 把
`{"text_config": {"rope_parameters": …}}` 施加到 HF config 上。transformers 的
`PretrainedConfig.update()` 是**浅 setattr**，`text_config` 被**整体替换**
（原生 34 个键 → 只剩 1 个），服务启动即崩：

    AttributeError: 'PreTrainedConfig' object has no attribute
                    'max_position_embeddings'

崩点在 DFlash2 草稿的 config 解析（`get_hf_text_config()` 把只含
rope_parameters 的 dict `PretrainedConfig(**dict)` 化），而不是「位置编码偏一点」。

所以现在的机制是：**从检查点原生 config 派生完整 config**（只改
rope_parameters 的三个键），其余键逐字节保留。本文件把下面这条不变式钉死：

    生成结果的 text_config 键集合 == 原生 text_config 键集合

运行： python3 -m pytest tests/test_longctx_config.py -v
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

NATIVE_MAX_POSITION = 262144
TARGET = 1048576

NATIVE_ROPE = {
    "rope_type": "default",
    "rope_theta": 10000000,
    "mrope_interleaved": True,
    "mrope_section": [11, 11, 10],
    "partial_rotary_factor": 0.25,
}

NATIVE_TEXT_CONFIG = {
    "hidden_size": 5120,
    "num_hidden_layers": 64,
    "num_attention_heads": 40,
    "num_key_value_heads": 4,
    "head_dim": 256,
    "layer_types": ["full_attention"] * 4,
    "max_position_embeddings": NATIVE_MAX_POSITION,
    "rope_parameters": dict(NATIVE_ROPE),
}


def base_config():
    return {
        "model_type": "qwen3_5",
        "architectures": ["Qwen3_5ForConditionalGeneration"],
        "text_config": json.loads(json.dumps(NATIVE_TEXT_CONFIG)),
    }


# ─────────────────────── 生成结果的不变式 ───────────────────────

class TestBuildLongctxConfig:
    def test_preserves_every_text_config_key(self):
        """回归网核心：键一个都不能少（浅替换事故的直接指纹）。"""
        base = base_config()
        out = ML.build_longctx_config(base, TARGET)
        assert set(out["text_config"]) == set(base["text_config"])
        for key in ("hidden_size", "num_hidden_layers", "num_attention_heads",
                    "num_key_value_heads", "head_dim", "layer_types"):
            assert out["text_config"][key] == base["text_config"][key], key

    def test_never_mutates_max_position_embeddings(self):
        """YaRN **覆盖** max_position_embeddings，不是改它。"""
        out = ML.build_longctx_config(base_config(), TARGET)
        assert out["text_config"]["max_position_embeddings"] == NATIVE_MAX_POSITION

    def test_patches_exactly_three_rope_keys(self):
        base = base_config()
        out = ML.build_longctx_config(base, TARGET)
        got = out["text_config"]["rope_parameters"]
        assert got["rope_type"] == "yarn"
        assert got["factor"] == 4.0
        assert got["original_max_position_embeddings"] == NATIVE_MAX_POSITION
        # 其余原生键原样
        for key in ("rope_theta", "mrope_interleaved", "mrope_section",
                    "partial_rotary_factor"):
            assert got[key] == base["text_config"]["rope_parameters"][key], key

    def test_does_not_mutate_input(self):
        base = base_config()
        snapshot = json.dumps(base, sort_keys=True)
        ML.build_longctx_config(base, TARGET)
        assert json.dumps(base, sort_keys=True) == snapshot

    def test_factor_scales_with_target(self):
        for target, factor in ((524288, 2.0), (786432, 3.0), (1048576, 4.0)):
            out = ML.build_longctx_config(base_config(), target)
            assert out["text_config"]["rope_parameters"]["factor"] == factor

    def test_extra_top_level_keys_survive(self):
        out = ML.build_longctx_config(base_config(), TARGET)
        assert out["model_type"] == "qwen3_5"
        assert out["architectures"] == ["Qwen3_5ForConditionalGeneration"]


class TestRefusals:
    """结构不满足前提时 REFUSED（exit 3），不许「猜着补」。"""

    def test_refuses_without_text_config(self):
        with pytest.raises(ML.Refused, match="text_config"):
            ML.build_longctx_config({"model_type": "llama"}, TARGET)

    def test_refuses_without_rope_parameters(self):
        base = base_config()
        del base["text_config"]["rope_parameters"]
        with pytest.raises(ML.Refused, match="rope_parameters"):
            ML.build_longctx_config(base, TARGET)

    def test_refuses_without_mrope_keys(self):
        """缺 mrope_section 会静默退化成 1-D RoPE —— 宁可拒绝。"""
        base = base_config()
        base["text_config"]["rope_parameters"] = {"rope_type": "default",
                                                  "rope_theta": 10000000}
        with pytest.raises(ML.Refused, match="mrope_section"):
            ML.build_longctx_config(base, TARGET)

    def test_refuses_non_integer_factor(self):
        with pytest.raises(ML.Refused, match="不是整数"):
            ML.build_longctx_config(base_config(), NATIVE_MAX_POSITION + 1000)

    def test_refuses_target_not_larger_than_native(self):
        with pytest.raises(ML.Refused, match="<= 原生"):
            ML.build_longctx_config(base_config(), NATIVE_MAX_POSITION)

    def test_refuses_missing_native_max_position(self):
        base = base_config()
        del base["text_config"]["max_position_embeddings"]
        with pytest.raises(ML.Refused, match="max_position_embeddings"):
            ML.build_longctx_config(base, TARGET)


class TestDumpsDeterminism:
    def test_same_input_same_bytes(self):
        a = ML.dumps(ML.build_longctx_config(base_config(), TARGET))
        b = ML.dumps(ML.build_longctx_config(base_config(), TARGET))
        assert a == b

    def test_trailing_newline(self):
        assert ML.dumps(base_config()).endswith("\n")


# ─────────────────────── CLI / --check ───────────────────────

class TestCli:
    def _write(self, tmp_path, cfg):
        p = tmp_path / "config.json"
        p.write_text(json.dumps(cfg))
        return str(p)

    def test_writes_then_check_is_identical(self, tmp_path):
        base = self._write(tmp_path, base_config())
        out = str(tmp_path / "out.json")
        assert ML.main(["--base", base, "--out", out,
                        "--context-length", str(TARGET)]) == 0
        assert ML.main(["--base", base, "--out", out,
                        "--context-length", str(TARGET), "--check"]) == 0

    def test_check_detects_hand_edit(self, tmp_path):
        base = self._write(tmp_path, base_config())
        out = tmp_path / "out.json"
        assert ML.main(["--base", base, "--out", str(out),
                        "--context-length", str(TARGET)]) == 0
        cfg = json.loads(out.read_text())
        cfg["text_config"]["rope_parameters"]["factor"] = 2.0   # 手改成错的
        out.write_text(json.dumps(cfg))
        assert ML.main(["--base", base, "--out", str(out),
                        "--context-length", str(TARGET), "--check"]) == 1

    def test_check_missing_file_is_mismatch(self, tmp_path):
        base = self._write(tmp_path, base_config())
        assert ML.main(["--base", base, "--out", str(tmp_path / "nope.json"),
                        "--context-length", str(TARGET), "--check"]) == 1

    def test_refusal_exit_code_is_3(self, tmp_path):
        base = self._write(tmp_path, {"model_type": "llama"})
        assert ML.main(["--base", base, "--out", str(tmp_path / "o.json"),
                        "--context-length", str(TARGET)]) == 3

    def test_json_summary_shape(self, tmp_path, capsys):
        base = self._write(tmp_path, base_config())
        rc = ML.main(["--base", base, "--out", str(tmp_path / "o.json"),
                      "--context-length", str(TARGET), "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["factor"] == 4.0
        assert payload["rope_type"] == "yarn"
        assert payload["text_config_keys"] == payload["base_text_config_keys"]


# ─────────────────────── 影子目录 ───────────────────────

class TestShadowDir:
    def test_links_everything_but_config(self, tmp_path):
        src = tmp_path / "ckpt"
        src.mkdir()
        (src / "config.json").write_text("{}")
        (src / "model.safetensors").write_text("w")
        (src / "tokenizer.json").write_text("t")
        shadow = tmp_path / "shadow"
        touched = ML.build_shadow_dir(str(src), str(shadow), "{}\n")
        assert sorted(touched) == ["model.safetensors", "tokenizer.json"]
        assert os.path.islink(shadow / "model.safetensors")
        assert not os.path.islink(shadow / "config.json")
        assert (shadow / "config.json").read_text() == "{}\n"

    def test_is_idempotent(self, tmp_path):
        src = tmp_path / "ckpt"
        src.mkdir()
        (src / "config.json").write_text("{}")
        (src / "w.safetensors").write_text("w")
        shadow = tmp_path / "shadow"
        ML.build_shadow_dir(str(src), str(shadow), "{}\n")
        assert ML.build_shadow_dir(str(src), str(shadow), "{}\n") == []

    def test_refuses_to_overwrite_a_real_file(self, tmp_path):
        src = tmp_path / "ckpt"
        src.mkdir()
        (src / "config.json").write_text("{}")
        (src / "w.safetensors").write_text("w")
        shadow = tmp_path / "shadow"
        shadow.mkdir()
        (shadow / "w.safetensors").write_text("i am a real copy")
        with pytest.raises(ML.Refused, match="真实文件"):
            ML.build_shadow_dir(str(src), str(shadow), "{}\n")

    def test_repoints_a_stale_symlink(self, tmp_path):
        src = tmp_path / "ckpt"
        src.mkdir()
        (src / "config.json").write_text("{}")
        (src / "w.safetensors").write_text("w")
        shadow = tmp_path / "shadow"
        shadow.mkdir()
        os.symlink(str(tmp_path / "elsewhere"), shadow / "w.safetensors")
        touched = ML.build_shadow_dir(str(src), str(shadow), "{}\n")
        assert touched == ["w.safetensors"]
        assert os.readlink(shadow / "w.safetensors") == str(src / "w.safetensors")


# ─────────────────────── 真 profile 的实参对齐 ───────────────────────

class TestRealProfileAlignment:
    """YAML 里的 shadow_model_dir 与生成器产物必须同源，不许两边各写一份。"""

    @pytest.fixture(scope="class")
    def profile(self):
        yaml = pytest.importorskip("yaml")
        with open(os.path.join(ROOT, "model-deploy", "models",
                               "sglang-coder390-1m-prod.yaml")) as fh:
            return yaml.safe_load(fh)

    def test_shadow_dir_is_inside_chain_folder(self, profile):
        sglang = profile["sglang"]
        folder = profile["folder"]
        assert sglang["shadow_model_dir"].endswith("/model-1m")
        assert f"/{folder}/model-1m" in sglang["shadow_model_dir"]

    def test_start_sh_invokes_the_generator(self, profile):
        body = open(os.path.join(ROOT, profile["folder"], "start.sh")).read()
        assert "make_longctx_config.py" in body
        assert "--shadow-from" in body
        assert profile["sglang"]["shadow_model_dir"] in body

    def test_generator_is_pure_stdlib(self):
        """云 runner 上没有 sglang/torch —— 生成器必须只用标准库。"""
        src = open(os.path.join(SCRIPTS, "make_longctx_config.py")).read()
        for heavy in ("import torch", "import sglang", "import transformers",
                      "import numpy"):
            assert heavy not in src
        # 至少能编译（CI 里另有 py_compile 步骤）
        subprocess.run([sys.executable, "-m", "py_compile",
                        os.path.join(SCRIPTS, "make_longctx_config.py")],
                       check=True)
