"""L0 assets — 磁盘事实层：硬件规格 + 模型 config/权重字节.

一切理论计算（L1）与对照（L4）的输入都必须来自这一层，禁止手填
"我记得这卡是 2TB/s"。硬件规格默认从 nvidia-smi 实测；型号表
HARDWARE 只作为带宽/算力标称值的来源（这些拿不到，必须用官方规格）。
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field, asdict
from typing import Any


# 官方标称值（nvidia-smi 拿不到的只有带宽和算力；显存/SM 数都实测）
HARDWARE: dict[str, dict[str, Any]] = {
    "RTX PRO 6000": {
        "memory_bandwidth_gbs": 1792.0,   # GDDR7 512-bit @ 28Gbps
        # 实测标定优先（probe.gemm 会覆写）；这里是 Blackwell sm_120 的粗标称，
        # 仅在没有实测标定时兜底，且必须被报告标注 "标称值，未实测"。
        "fp8_tflops_nominal": None,
        "notes": "188 SM, sm_120, 450W TDP",
    },
    "H100": {"memory_bandwidth_gbs": 3350.0, "fp8_tflops_nominal": 1979.0},
    "H200": {"memory_bandwidth_gbs": 4800.0, "fp8_tflops_nominal": 1979.0},
    "B200": {"memory_bandwidth_gbs": 8000.0, "fp8_tflops_nominal": 4500.0},
}


@dataclass
class Hardware:
    name: str = ""
    gpu_count: int = 0
    memory_total_gib: float = 0.0
    sm_count: int = 0
    arch: str = ""                       # e.g. "12.0" -> sm_120
    power_limit_w: float = 0.0
    driver: str = ""
    cuda: str = ""
    memory_bandwidth_gbs: float = 0.0    # 标称
    fp8_tflops: float = 0.0              # 实测标定优先，否则标称
    fp8_tflops_source: str = "none"      # measured | nominal | none


@dataclass
class ModelAsset:
    path: str = ""
    served_name: str = ""
    architecture: str = ""
    layers: int = 0
    layer_types: dict[str, int] = field(default_factory=dict)  # full vs linear
    hidden_size: int = 0
    num_attention_heads: int = 0
    num_key_value_heads: int = 0
    head_dim: int = 0
    intermediate_size: int = 0
    vocab_size: int = 0
    max_position_embeddings: int = 0
    kv_dtype: str = ""                   # fp8 / auto / e5m2 ...
    quant_method: str = ""
    weight_bytes_gib: float = 0.0        # 磁盘权重总字节
    weight_bytes_source: str = "du"      # safetensors-scan | du
    mtp_head_bytes_gib: float = 0.0
    mtp_layers: int = 0
    # 每 full-attention 层、每 token 的 KV 字节数（decode 时按 ctx 读取）
    kv_bytes_per_token_per_full_layer: float = 0.0
    has_visual_tower: bool = False

    def kv_bytes_per_token(self) -> float:
        """单 token 的 KV 总字节 = 每层字节 × full-attention 层数.

        线性注意力（Gated DeltaNet）层是固定大小的 SSM 状态，不随 ctx
        增长，不计入 decode 的逐 token KV 读取。
        """
        return self.kv_bytes_per_token_per_full_layer * self.layer_types.get("full_attention", 0)


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout
    except Exception:
        return ""


def scan_hardware(cuda_bin: str = "nvidia-smi") -> Hardware:
    out = _run([cuda_bin, "--query-gpu=name,memory.total,power.limit,driver_version,count",
                "--format=csv,noheader"])
    hw = Hardware()
    if out.strip():
        first = out.strip().splitlines()[0]
        name, mem, power, driver, count = [x.strip() for x in first.split(",")]
        hw.name = name
        hw.memory_total_gib = float(mem[:-3]) / 1024
        try:
            hw.power_limit_w = float(power[:-2])
        except ValueError:
            pass
        hw.driver = driver
        hw.gpu_count = int(count)
    # SM 数 / 架构：走 torch（vLLM venv 里一定有）
    for py in ("python3", os.path.expanduser("~/deploy/vllm-prod/.venv/bin/python")):
        r = subprocess.run(
            [py, "-c",
             "import torch;p=torch.cuda.get_device_properties(0);"
             "print(p.multi_processor_count, p.major, p.minor)"],
            capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            sm, major, minor = r.stdout.split()
            hw.sm_count, hw.arch = int(sm), f"{major}.{minor}"
            hw.cuda = f"torch {torch_ver(py)}"
            break
    # 带宽/算力：型号表标称（实测标定见 probe.gemm）
    for key, spec in HARDWARE.items():
        if key.lower() in hw.name.lower():
            hw.memory_bandwidth_gbs = spec["memory_bandwidth_gbs"]
            if spec.get("fp8_tflops_nominal"):
                hw.fp8_tflops = spec["fp8_tflops_nominal"]
                hw.fp8_tflops_source = "nominal"
            break
    return hw


def torch_ver(py: str) -> str:
    r = subprocess.run([py, "-c", "import torch;print(torch.__version__)"],
                       capture_output=True, text=True, timeout=30)
    return r.stdout.strip()


def _kv_bytes_per_token_per_full_layer(cfg_tc: dict, kv_dtype: str) -> float:
    """full-attention 层单 token KV 字节 = 2(K+V) × n_kv_heads × head_dim × dtype_size."""
    n_kv = cfg_tc.get("num_key_value_heads", 0)
    head_dim = cfg_tc.get("head_dim") or (
        cfg_tc.get("hidden_size", 0) // max(cfg_tc.get("num_attention_heads", 1), 1))
    dt_size = {"fp8": 1, "e4m3": 1, "e5m2": 1, "auto": 2, "bf16": 2, "fp16": 2}.get(kv_dtype, 2)
    return 2 * n_kv * head_dim * dt_size


def scan_model(path: str, served_name: str = "") -> ModelAsset:
    path = os.path.expanduser(path)
    a = ModelAsset(path=path, served_name=served_name)
    cfg_path = os.path.join(path, "config.json")
    if os.path.exists(cfg_path):
        cfg = json.load(open(cfg_path))
        tc = cfg.get("text_config", cfg)
        a.architecture = (cfg.get("architectures") or ["?"])[0]
        a.layers = tc.get("num_hidden_layers", 0)
        lt = tc.get("layer_types") or []
        a.layer_types = {k: lt.count(k) for k in set(lt)} if lt else {}
        a.hidden_size = tc.get("hidden_size", 0)
        a.num_attention_heads = tc.get("num_attention_heads", 0)
        a.num_key_value_heads = tc.get("num_key_value_heads", 0)
        a.head_dim = tc.get("head_dim", 0)
        a.intermediate_size = tc.get("intermediate_size", 0)
        a.vocab_size = tc.get("vocab_size", 0)
        a.max_position_embeddings = tc.get("max_position_embeddings", 0)
        a.mtp_layers = tc.get("mtp_num_hidden_layers", 0)
        a.kv_dtype = cfg.get("kv_cache_dtype", "")  # 由调用方补
        a.quant_method = (cfg.get("quantization_config") or {}).get("quant_method", "")
        a.has_visual_tower = "vision_config" in cfg
        if not a.kv_dtype:
            a.kv_dtype = "auto"
        a.kv_bytes_per_token_per_full_layer = _kv_bytes_per_token_per_full_layer(tc, a.kv_dtype)
    # 权重字节：safetensors 扫描（准）> du（兜底）
    a.weight_bytes_gib, a.weight_bytes_source = _weight_bytes(path)
    a.mtp_head_bytes_gib = _mtp_bytes(path)
    return a


def _weight_bytes(path: str) -> tuple[float, str]:
    try:
        import glob
        from safetensors import safe_open
        total, is_exact = 0, True
        for f in glob.glob(os.path.join(path, "*.safetensors")):
            with safe_open(f, framework="pt") as sf:
                for k in sf.keys():
                    t = sf.get_slice(k)
                    shape, dt = t.get_shape(), t.get_dtype()
                    item = 2 if dt in ("F16", "BF16") else (1 if dt in ("F8_E4M3", "F8_E5M2", "I8", "U8") else 4)
                    n = 1
                    for d in shape:
                        n *= d
                    total += n * item
        if total:
            return total / 2**30, "safetensors-scan"
    except Exception:
        pass
    r = _run(["du", "-sb", path]).split()
    if r and r[0].isdigit():
        return int(r[0]) / 2**30, "du"
    return 0.0, "none"


def _mtp_bytes(path: str) -> float:
    try:
        idx = json.load(open(os.path.join(path, "model.safetensors.index.json")))
        mtp_files = {v for k, v in idx.get("weight_map", {}).items() if k.lower().startswith("mtp.")}
        if not mtp_files:
            return 0.0
        from safetensors import safe_open
        total = 0
        for f in mtp_files:
            p = os.path.join(path, f)
            if not os.path.exists(p):
                continue
            with safe_open(p, framework="pt") as sf:
                for k in sf.keys():
                    if not k.lower().startswith("mtp."):
                        continue
                    t = sf.get_slice(k)
                    dt = t.get_dtype()
                    item = 2 if dt in ("F16", "BF16") else (1 if dt in ("F8_E4M3", "F8_E5M2", "I8", "U8") else 4)
                    n = 1
                    for d in t.get_shape():
                        n *= d
                    total += n * item
        return total / 2**30
    except Exception:
        return 0.0


def scan_layer_params(path: str) -> dict[str, float]:
    """逐层参数量分解（language model only，单张量计数 = 参数量）.

    返回 {mlp, full_attn, lin_attn, other, emb}：mlp/full_attn/lin_attn
    是**代表层**（layer_types 里第一个 full / 第一个 linear 层）的单层参数量，
    FLOPs 模型据此按层类型加权，不再拍脑袋。
    """
    import glob
    import re
    from safetensors import safe_open
    per_layer: dict[int, dict[str, int]] = {}
    other = 0
    emb = 0
    for f in glob.glob(os.path.join(path, "*.safetensors")):
        with safe_open(f, framework="pt") as sf:
            for k in sf.keys():
                kl = k.lower()
                if kl.startswith(("mtp.", "model.visual", "visual.", "lm_head")):
                    continue
                if "embed_tokens" in kl:
                    emb += _count(sf, k)
                    continue
                m = re.match(r"^model\.language_model\.layers\.(\d+)\.(mlp|self_attn|linear_attn)\.", kl)
                if not m:
                    other += _count(sf, k)
                    continue
                idx, bucket = int(m.group(1)), m.group(2)
                b = per_layer.setdefault(idx, {})
                b[bucket] = b.get(bucket, 0) + _count(sf, k)
    out = {"mlp": 0, "full_attn": 0, "lin_attn": 0, "other": other, "emb": emb}
    cfg = json.load(open(os.path.join(path, "config.json")))
    tc = cfg.get("text_config", cfg)
    lt = tc.get("layer_types", [])
    full_idx = next((i for i, t in enumerate(lt) if t == "full_attention"), None)
    lin_idx = next((i for i, t in enumerate(lt) if t == "linear_attention"), None)
    if full_idx is not None and full_idx in per_layer:
        out["mlp"] = per_layer[full_idx].get("mlp", 0)
        out["full_attn"] = per_layer[full_idx].get("self_attn", 0)
    if lin_idx is not None and lin_idx in per_layer:
        out["lin_attn"] = per_layer[lin_idx].get("linear_attn", 0)
    return out


def _count(sf, key) -> int:
    t = sf.get_slice(key)
    n = 1
    for d in t.get_shape():
        n *= d
    return n


def dump(hw: Hardware, model: ModelAsset) -> dict:
    return {"hardware": asdict(hw), "model": asdict(model)}
