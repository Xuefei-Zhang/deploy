"""Unit tests for deploylib.models — registry derived from models/*.yaml."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploylib.models import load_models, known_cli_names, detect_cli_name


def _write(models_dir, name, text):
    models_dir.mkdir(parents=True, exist_ok=True)
    (models_dir / name).write_text(text)


def _fixture(models_dir):
    # Two sibling models sharing a path prefix — the false-positive class.
    _write(models_dir, "qwen38-prod.yaml", """
id: qwen38-prod
folder: qwen38-prod
model:
  display_name: Qwen3.8-27B
  path: /home/xuefeiz2/models/Qwen3.8-27B
  served_name: Qwen3.6-27B-FP8
  pgrep_pattern: "vllm serve /home/xuefeiz2/models/Qwen3.8-27B "
service:
  name: vllm-qwen38
  cli_name: qwen38
engine:
  type: vllm
network:
  port: 9070
  host: 0.0.0.0
""")
    _write(models_dir, "qwen38-fp8-prod.yaml", """
id: qwen38-fp8-prod
folder: qwen38-fp8-prod
model:
  display_name: Qwen3.8-27B-FP8
  path: /home/xuefeiz2/models/Qwen3.8-27B-FP8
  served_name: Qwen3.6-27B-FP8
  pgrep_pattern: "vllm serve /home/xuefeiz2/models/Qwen3.8-27B-FP8 "
service:
  name: vllm-qwen38-fp8
  cli_name: qwen38_fp8
engine:
  type: vllm
network:
  port: 9070
  host: 0.0.0.0
""")
    _write(models_dir, "sglang-qwen38-prod.yaml", """
id: sglang-qwen38-prod
folder: sglang-qwen38-prod
model:
  display_name: Qwen3.8-27B (sglang)
  path: /home/xuefeiz2/models/Qwen3.8-27B
  served_name: Qwen3.6-27B-FP8
  pgrep_pattern: "sglang serve --model-path /home/xuefeiz2/models/Qwen3.8-27B "
service:
  name: sglang-qwen38
  cli_name: sglang_qwen38
engine:
  type: sglang
network:
  port: 9070
  host: 0.0.0.0
""")


def test_load_models_parses_ids(tmp_path):
    models_dir = tmp_path / "models"
    _fixture(models_dir)
    models = load_models(models_dir)
    assert set(models) == {"qwen38-prod", "qwen38-fp8-prod", "sglang-qwen38-prod"}


def test_known_cli_names_derived(tmp_path):
    models_dir = tmp_path / "models"
    _fixture(models_dir)
    names = known_cli_names(load_models(models_dir))
    assert names == ["qwen38", "qwen38_fp8", "sglang_qwen38"]


def test_detect_vllm_bf16_only(tmp_path):
    models_dir = tmp_path / "models"
    _fixture(models_dir)
    models = load_models(models_dir)
    cmd = "vllm serve /home/xuefeiz2/models/Qwen3.8-27B --attention-backend TRITON_ATTN --port 9070"
    assert detect_cli_name(cmd, models) == "qwen38"  # NOT qwen38_fp8


def test_detect_vllm_fp8_only(tmp_path):
    models_dir = tmp_path / "models"
    _fixture(models_dir)
    models = load_models(models_dir)
    cmd = "vllm serve /home/xuefeiz2/models/Qwen3.8-27B-FP8 --quantization fp8 --port 9070"
    assert detect_cli_name(cmd, models) == "qwen38_fp8"  # NOT qwen38


def test_detect_sglang_vs_vllm_same_dir(tmp_path):
    models_dir = tmp_path / "models"
    _fixture(models_dir)
    models = load_models(models_dir)
    cmd = "sglang serve --model-path /home/xuefeiz2/models/Qwen3.8-27B --tp 1 --port 9070"
    assert detect_cli_name(cmd, models) == "sglang_qwen38"  # engine disambiguates


def test_detect_no_match(tmp_path):
    models_dir = tmp_path / "models"
    _fixture(models_dir)
    models = load_models(models_dir)
    assert detect_cli_name("python3 -m http.server 8000", models) is None
    assert detect_cli_name("", models) is None


def test_longest_pattern_wins(tmp_path):
    models_dir = tmp_path / "models"
    _fixture(models_dir)
    models = load_models(models_dir)
    # An sglang cmdline for the FP8 dir: only the FP8 sglang pattern could match,
    # but we have no FP8 sglang profile, so it must NOT match the BF16 sglang one.
    cmd = "sglang serve --model-path /home/xuefeiz2/models/Qwen3.8-27B-FP8 --tp 1"
    assert detect_cli_name(cmd, models) is None
