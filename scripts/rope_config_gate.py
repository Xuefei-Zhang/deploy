#!/usr/bin/env python3
"""rope_config_gate.py — 「门 0」长上下文 RoPE 配置正确性门（零 GPU，秒级）。

为什么需要这道门
────────────────
把 context_length 抬到 checkpoint 原生 max_position_embeddings 之上，有**三种**
结局，其中两种是坏的，而门 0 是唯一能在不占 GPU 的前提下当场分辨它们的检查：

  1. 只抬 context、不给 YaRN  → ModelConfig._derive_context_length 直接
     ValueError（响，好办）。
  2. 给了 YaRN 但不完整       → **服务器正常启动**，但位置编码已经错了：
       · 少 rope_theta        → get_rope_config 回落到 1e4（模型原生 1e7），
                                静默；
       · 少 mrope_interleaved/mrope_section → 从 YaRNScalingMRotaryEmbedding
                                退化成 1-D YaRNScalingRotaryEmbedding，
                                mrope 静默失效；
       · 动过 max_position_embeddings → cos/sin cache 覆盖范围变成
                                factor 倍，与预期不符。
     这类错误「server ready / 短请求成功」完全看不出来。
  3. 完整 YaRN override + env 放行 → YaRNScalingMRotaryEmbedding，base 保持 1e7，
     cache 行数 = 原生 max_position_embeddings × factor，覆盖目标 context。

本脚本按引擎**真实调用链**复算第 3 种，并把第 1/2 种作为反向测试：
  get_config(model_override_args=…) → get_hf_text_config → get_rope_config
  → get_rope(...)            （与 srt/models/qwen3_5.py:1198-1220 同参）
  → ModelConfig._derive_context_length  （真实反射，不是复刻逻辑）

用法
────
  # 按 profile（读 model-deploy/models/*.yaml，是单一事实源）
  python3 scripts/rope_config_gate.py --profile sglang-coder390-1m-prod

  # 手工指定（改 YAML 前先试算）
  python3 scripts/rope_config_gate.py --model-path DIR --context-length 1048576 \
      --factor 4.0 --override-json '{"text_config": {"rope_parameters": {...}}}'

  # 从检查点原生参数生成「完整 override」JSON（可直接贴进 YAML）
  python3 scripts/rope_config_gate.py --model-path DIR --factor 4.0 --print-override

  # 机器可读（验收记录 / CI）
  python3 scripts/rope_config_gate.py --profile X --json

退出码
──────
  0 = PASS    （所有检查通过；WARN 不影响退出码）
  1 = FAIL    （配置错：门 0 判定不可上 GPU）
  3 = REFUSED （无法探测：模型目录不存在 / sglang 不可导入 / 关键步骤跑不起来
              —— 「没测到」不等于「通过」）

设计约束
────────
· 纯 CPU：只读 config.json + 生成 cos/sin cache（几 MB 内存），不初始化 CUDA、
  不加载权重、不碰 9070/15721。
· 审计逻辑（audit/expected_rope_params）是**纯函数**，输入是从检查点抽出的
  事实字典 → 可在无 torch/sglang 的机器上单测（见 tests/test_rope_config_gate.py）。
  需要 sglang/torch 的只有 IO 探测层。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

DEPLOY_ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = DEPLOY_ROOT / "model-deploy" / "models"

# override 必须携带的整套 rope_parameters。少任何一个都可能静默降级（见 docstring）。
OVERRIDE_ROPE_KEYS = (
    "rope_type",
    "factor",
    "original_max_position_embeddings",
    "rope_theta",
    "mrope_interleaved",
    "mrope_section",
    "partial_rotary_factor",
)
# override 里被允许改值的 key（其余必须与检查点原生一致 = 「完整性」的定义）
_OVERRIDE_CHANGES = {"rope_type", "factor", "original_max_position_embeddings"}
# transformers 5.x 在 rope_parameters 里同时维护 rope_type 与其 legacy 别名 `type`
# （实测原生 dict = {"rope_type": "default", "type": "default", ...})，校验机制会把
# `type` 一起改写成 "yarn"。它是别名不是独立语义 → 不参与「原生 key 必须保留」比对。
_ROPE_TYPE_ALIASES = {"rope_type", "type"}

EXPECTED_YARN_CLASS = "YaRNScalingMRotaryEmbedding"
DEGRADED_YARN_CLASS = "YaRNScalingRotaryEmbedding"  # mrope 丢了
NATIVE_CLASS = "MRotaryEmbedding"  # 未扩上下文时应有的类

PASS, FAIL, WARN, NORUN = "PASS", "FAIL", "WARN", "NORUN"


# ──────────────────────────────────────────────────────────────
# 纯逻辑层（无 torch / sglang 依赖，可离线单测）
# ──────────────────────────────────────────────────────────────


@dataclass
class Check:
    name: str
    status: str
    detail: str
    hint: str = ""

    def as_dict(self) -> dict:
        return {"name": self.name, "status": self.status,
                "detail": self.detail, "hint": self.hint}


def verdict(checks: list[Check]) -> int:
    """0 PASS / 1 FAIL / 3 REFUSED（NORUN 优先于 PASS，低于 FAIL）。"""
    if any(c.status == FAIL for c in checks):
        return 1
    if any(c.status == NORUN for c in checks):
        return 3
    return 0


def expected_rope_params(native_rope_params: dict, native_max_position: int,
                         factor: float) -> dict:
    """从检查点**原生**参数生成完整 override（7 key 全给）。

    这是「不许手写、必须从检查点推」的那份清单：rope_theta / mrope_* /
    partial_rotary_factor 一律照抄原生值，只把 rope_type/factor/
    original_max_position_embeddings 换成 YaRN。
    """
    native = native_rope_params or {}
    out: dict[str, Any] = {
        "rope_type": "yarn",
        "factor": float(factor),
        "original_max_position_embeddings": int(native_max_position),
    }
    for key in ("rope_theta", "mrope_interleaved", "mrope_section",
                "partial_rotary_factor"):
        if key in native:
            out[key] = native[key]
    return out


def wrap_text_config(rope_params: dict) -> dict:
    """包成 --json-model-override-args 要的形态。"""
    return {"text_config": {"rope_parameters": dict(rope_params)}}


def _fmt(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def check_config_identity(config_sha256: Optional[str],
                          expected_sha: Optional[str]) -> Check:
    if not config_sha256:
        return Check("config_identity", NORUN, "未能计算 config.json 指纹")
    if expected_sha and config_sha256 != expected_sha:
        return Check("config_identity", FAIL,
                     f"config.json sha256={config_sha256[:16]}… 与预期 {expected_sha[:16]}… 不符",
                     "检查点被改过 → 本次「门 0」结论不可迁移到旧记录")
    return Check("config_identity", PASS, f"config.json sha256={config_sha256[:16]}…")


def check_override_completeness(native_expected: dict, effective_rope: dict) -> Check:
    """override 是否「完整」：原生有的语义 key，生效值里必须都还在且值相同。

    缺 key 的后果不是报错而是静默降级（transforemrs 5.12 的 update 是浅
    setattr；嵌套 dict 整体替换，不做递归合并）。
    """
    if not effective_rope:
        return Check("override_completeness", FAIL,
                     "生效的 rope_parameters 为空 —— override 没进到 text_config",
                     "检查 --json-model-override-args 是否真的渲染进了 cmdline")
    missing = []
    changed = []
    for key, want in (native_expected or {}).items():
        if key in _OVERRIDE_CHANGES or key in _ROPE_TYPE_ALIASES:
            continue
        if key not in effective_rope:
            missing.append(key)
        elif effective_rope[key] != want:
            changed.append(f"{key}: {_fmt(want)} → {_fmt(effective_rope[key])}")
    if missing:
        return Check("override_completeness", FAIL,
                     "override 丢了原生 key: " + ", ".join(missing),
                     "缺 rope_theta 会静默回落到 1e4；缺 mrope_* 会静默退化成 "
                     "1-D rope。用 --print-override 生成完整清单后逐字复制")
    if changed:
        return Check("override_completeness", FAIL,
                     "override 改动了不该动的原生 key: " + "; ".join(changed),
                     "只有 rope_type/factor/original_max_position_embeddings 可以改")
    return Check("override_completeness", PASS,
                 f"原生 {len(native_expected or {})} 个语义 key 全部保留")


def check_scaling_params(native_expected: dict, effective_rope: dict,
                         factor: float, native_max_position: int,
                         effective_max_position: int, expect_yarn: bool) -> Check:
    """YaRN 生效参数是否指向正确的缩放基准。"""
    if not expect_yarn:
        # 没抬上下文：不该有 yarn
        if (effective_rope or {}).get("rope_type") in (None, "default"):
            return Check("scaling_params", PASS, "未扩上下文，保持原生 rope_type=default")
        return Check("scaling_params", WARN,
                     f"未扩上下文却带了 rope_type={(effective_rope or {}).get('rope_type')}",
                     "确认这是有意为之")
    got_type = (effective_rope or {}).get("rope_type", (effective_rope or {}).get("type"))
    if got_type != "yarn":
        return Check("scaling_params", FAIL, f"rope_type={got_type!r}，期望 'yarn'",
                     "少了 rope_type 或整个 rope_parameters 没生效")
    got_factor = (effective_rope or {}).get("factor")
    if got_factor != factor:
        return Check("scaling_params", FAIL, f"factor={got_factor}，期望 {factor}",
                     f"factor 决定 cache 覆盖 {native_max_position}×factor")
    got_orig = (effective_rope or {}).get("original_max_position_embeddings")
    if got_orig != native_max_position:
        return Check("scaling_params", FAIL,
                     f"original_max_position_embeddings={got_orig}，期望原生 {native_max_position}",
                     "缩放基准必须等于检查点的原生 max_position_embeddings，"
                     "否则所有位置都按错误的基准缩放")
    if (native_expected or {}).get("rope_theta") not in (None, (effective_rope or {}).get("rope_theta")):
        return Check("scaling_params", FAIL,
                     f"rope_theta={ (effective_rope or {}).get('rope_theta') }，"
                     f"期望原生 {(native_expected or {}).get('rope_theta')}",
                     "get_rope_config 在 rope_parameters 缺 rope_theta 时会回落到 1e4 "
                     "（config.py:503-505 附近），位置编码静默错")
    if effective_max_position != native_max_position:
        return Check("scaling_params", FAIL,
                     f"max_position_embeddings={effective_max_position}，"
                     f"期望原生 {native_max_position}",
                     "改它会让 cos/sin cache 覆盖范围变成 factor 倍（虚耗显存）；"
                     "YaRN 应由 factor 扩展，不要动这个字段")
    return Check("scaling_params", PASS,
                 f"yarn factor={factor} original_max={native_max_position} "
                 f"theta={(effective_rope or {}).get('rope_theta')}")


def check_dispatch(rope_class: str, expect_yarn: bool) -> Check:
    if not rope_class:
        return Check("rope_dispatch", NORUN, "未能取得 rope 实现类名")
    if not expect_yarn:
        if rope_class == NATIVE_CLASS:
            return Check("rope_dispatch", PASS, f"类={rope_class}（原生，符合预期）")
        return Check("rope_dispatch", WARN, f"类={rope_class}（未扩上下文）")
    if rope_class == EXPECTED_YARN_CLASS:
        return Check("rope_dispatch", PASS, f"类={rope_class}（mrope 保住了）")
    if rope_class == DEGRADED_YARN_CLASS:
        return Check("rope_dispatch", FAIL,
                     f"类={rope_class} —— mrope 静默降级成 1-D rope",
                     "override 里缺 mrope_interleaved / mrope_section，"
                     "或它们被写成了别的值。本模型是 mrope，必须保住")
    return Check("rope_dispatch", FAIL,
                 f"类={rope_class}，期望 {EXPECTED_YARN_CLASS}",
                 "YaRN 没生效（override 未进 text_config，或 rope_type 不为 yarn）")


def check_base(native_expected: dict, base: Any) -> Check:
    want = (native_expected or {}).get("rope_theta")
    if want is None:
        return Check("rope_base", WARN, "检查点未声明原生 rope_theta，跳过比对")
    if base is None:
        return Check("rope_base", NORUN, "未取得 base")
    if float(base) != float(want):
        return Check("rope_base", FAIL, f"base={base}，原生 rope_theta={want}",
                     "典型成因: override 少了 rope_theta → 回落到默认 1e4")
    return Check("rope_base", PASS, f"base={base} == 原生 rope_theta")


def check_cache(cache_rows: Optional[int], target_context: int,
                expected_rows: Optional[int]) -> Check:
    if not cache_rows:
        return Check("cos_sin_cache", NORUN, "未取得 cos/sin cache 行数")
    if cache_rows < target_context:
        return Check("cos_sin_cache", FAIL,
                     f"cache 覆盖 {cache_rows} < context_length {target_context}",
                     "超出 cache 的位置编码会静默错/崩，必须扩大 factor")
    if expected_rows and cache_rows != expected_rows:
        return Check("cos_sin_cache", WARN,
                     f"cache={cache_rows}，期望 {expected_rows}"
                     "（= 原生 max_position × factor）")
    return Check("cos_sin_cache", PASS,
                 f"cache={cache_rows} ≥ context_length={target_context}")


def check_negative_test(derived_native: Optional[int], target_context: int,
                        raises_without_env: Optional[bool],
                        expect_yarn: bool = True) -> Check:
    """反向测试：只抬 context_length、不给 YaRN 时必须被引擎拒绝（而不是静默放行）。

    测的是真实代码路径 ModelConfig._derive_context_length，不是复刻的判断逻辑。
    expect_yarn=False（目标 ≤ 原生 derived）时本测试不适用 —— 那是合法配置
    （如把 profile 限到更小上下文），不是失败。
    """
    if derived_native is None:
        return Check("negative_test", NORUN, "未取得原生 derived context_length")
    if not expect_yarn:
        return Check("negative_test", WARN,
                     f"未扩上下文（目标 {target_context} ≤ 原生 derived {derived_native}）"
                     "，反向测试不适用")
    if raises_without_env is None:
        return Check("negative_test", NORUN, "未能调用 _derive_context_length")
    if raises_without_env:
        return Check("negative_test", PASS,
                     f"原生 {derived_native} < 目标 {target_context}，"
                     "抬 context 而不给 YaRN 会被 ValueError 拒绝（响）")
    return Check("negative_test", FAIL,
                 "引擎接受了「只抬 context」的配置（未抛错）",
                 "这等于把静默错的配置放行，必须查 ModelConfig 行为"
                 "（SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN / is_in_ci 分支）")


def check_positive_test(positive_ok: Optional[bool], positive_ctx: Optional[int],
                        target_context: int, expect_yarn: bool = True) -> Check:
    if not expect_yarn:
        return Check("positive_test", WARN, "未扩上下文，无需 env 放行")
    if positive_ok is None:
        return Check("positive_test", NORUN, "未能调用 _derive_context_length")
    if not positive_ok:
        return Check("positive_test", FAIL,
                     "带 override + env 时 _derive_context_length 仍然失败",
                     "env 放行开关没生效（start.sh export / systemd Environment=）")
    if positive_ctx != target_context:
        return Check("positive_test", FAIL,
                     f"context_len={positive_ctx}，期望 {target_context}")
    return Check("positive_test", PASS,
                 f"override + env ⇒ context_len={positive_ctx}")


def check_draft(draft: Optional[dict],
                num_draft_tokens_explicit: bool) -> Check:
    """草稿侧耦合（风险，不是判决）。

    --json-model-override-args 是**全局**的：它同时进了 DFlash2 草稿的 config
    加载路径（arg_groups/speculative_hook.py:355 与 :848-858）。草稿 config
    （architectures=['DFlash2DraftModel']）本来没有 text_config，被塞进一个
    dict 就是「污染」。今天的行为是良性的（前者只在未显式给
    speculative-num-draft-tokens 时走，后者只在 draft_backend=trtllm_mha 时走），
    但这是**依赖默认值**才安全 —— 所以本 profile 显式给了 num_draft_tokens。
    真实影响只能由验收期的 α（验收率）回答。
    """
    if draft is None:
        return Check("draft_config", WARN,
                     "未提供草稿模型（无 DFlash2/投机解码）→ 草稿侧耦合不适用")
    if draft.get("skipped_no_override"):
        return Check("draft_config", PASS, "无 override（未扩上下文），草稿 config 不受影响")
    if not draft.get("polluted"):
        return Check("draft_config", PASS, "草稿 config 未被 override 污染 text_config")
    detail = (f"草稿 config 被塞入 text_config（{draft.get('clean_text_type')} → "
              f"{draft.get('polluted_text_type')}）")
    if not num_draft_tokens_explicit:
        return Check("draft_config", FAIL, detail + "，且未显式给 num_draft_tokens",
                     "快补 speculative.num_draft_tokens（YAML）/"
                     "--speculative-num-draft-tokens（CLI）的显式值，"
                     "否则会走进 speculative_hook.py:355 的推断分支")
    extra = ""
    if draft.get("draft_rope_class"):
        extra = (f"；草稿 rope 类={draft.get('draft_rope_class')} "
                 f"rows={draft.get('draft_cache_rows')}")
    return Check("draft_config", WARN, detail + extra,
                 "显式 num_draft_tokens 已规避主要风险分支；残留影响看验收 α。"
                 "另注意 model_config.py:1127: 草稿 is_draft_model 时会把它的 "
                 "max_position_embeddings 改成 context_length → 草稿 cache 可能放大 factor 倍"
                 "（本脚本无法离线复算该分支，需看启动日志）")


def check_mechanism(shadow_model_dir: Optional[str],
                    legacy_override: Optional[dict],
                    target_context: int, native_max: int) -> Check:
    """机制选择：长上下文只能走影子目录，不能走 --json-model-override-args。

    2026-10-20 实测：后者是 transformers PretrainedConfig.update()（浅 setattr），
    把 text_config 整体替换（34 键 → 1 键），启动即崩。这条检查的意义是
    「别再悄悄回去」。
    """
    if legacy_override:
        return Check("mechanism", FAIL,
                     "profile 仍在使用 --json-model-override-args",
                     "该机制会整体替换 text_config（实测 34 键→1），启动崩在 draft 的 "
                     "get_hf_text_config；改用 sglang.shadow_model_dir + "
                     "scripts/make_longctx_config.py")
    if native_max and target_context > native_max and not shadow_model_dir:
        return Check("mechanism", FAIL,
                     f"context_length {target_context} > 原生 {native_max}，但无影子目录",
                     "补 sglang.shadow_model_dir：否则 YaRN 无处落地（能启动但仍是 native RoPE）")
    if shadow_model_dir:
        return Check("mechanism", PASS, f"影子模型目录: {shadow_model_dir}")
    return Check("mechanism", WARN, "未扩上下文且无 override → 机制检查不适用")


def check_text_config_intact(native_keys: Optional[int],
                             effective_keys: Optional[int]) -> Check:
    """生效 text_config 的键数不能少于原生 —— 这是浅替换事故的直接指纹。"""
    if not native_keys or not effective_keys:
        return Check("text_config_intact", WARN, "未取得 text_config 键数")
    if effective_keys < native_keys:
        return Check("text_config_intact", FAIL,
                     f"生效 text_config 只剩 {effective_keys}/{native_keys} 个键",
                     "浅 setattr 把 text_config 整体替换了：主模型会丢 "
                     "hidden_size/num_hidden_layers 等结构参数")
    return Check("text_config_intact", PASS,
                 f"text_config {effective_keys} 个键（原生 {native_keys}）")


def check_text_config_resolvable(ok: Optional[bool],
                                 error: Optional[str] = None) -> Check:
    """get_hf_text_config() 必须不抛异常 —— 2026-10-20 的崩溃就发生在这里。"""
    if ok is None:
        return Check("text_config_resolvable", WARN, "未执行 get_hf_text_config()")
    if not ok:
        return Check("text_config_resolvable", FAIL,
                     f"get_hf_text_config() 抛异常: {error or ''}",
                     "真实崩溃路径：draft config 被塞入残缺 text_config 后 "
                     "PretrainedConfig(**dict) 化，yarn 校验读 max_position_embeddings")
    return Check("text_config_resolvable", PASS, "get_hf_text_config() 正常（与引擎同路径）")


def check_shadow_current(current: Optional[bool],
                         shadow_dir: Optional[str]) -> Check:
    """影子 config 必须与「从检查点现算」的结果逐字节一致（防手改/防检查点漂移）。"""
    if current is None:
        return Check("shadow_config_current", WARN, "无影子目录 → 不适用")
    if not current:
        return Check("shadow_config_current", FAIL,
                     f"{shadow_dir}/config.json 与派生结果不一致",
                     "重跑 scripts/make_longctx_config.py --shadow-from <ckpt> "
                     "（启动脚本每次都会重算，手改过的影子文件会被覆盖）")
    return Check("shadow_config_current", PASS,
                 "影子 config 与从检查点派生的结果逐字节一致")


def audit(facts: dict) -> list[Check]:
    """纯函数：事实字典 → 检查清单。（tests/test_rope_config_gate.py 的主入口）"""
    target_context = int(facts["target_context"])
    native_max = int(facts.get("native_max_position") or 0)
    derived_native = facts.get("derived_native_context")
    expect_yarn = bool(derived_native is not None and target_context > int(derived_native))
    native_expected = facts.get("native_expected") or {}
    # factor 的权威来源是 override 本身；facts["factor"] 只是快捷方式。
    # 缺了就从「生效的 rope 参数」里取，避免把一个 spec 完整的 override 误判成 FAIL。
    factor = (facts.get("factor")
              or (facts.get("effective_rope") or {}).get("factor")
              or 0.0)
    expected_rows = int(native_max * factor) if native_max and factor else None

    checks = [
        check_config_identity(facts.get("config_sha256"), facts.get("expected_config_sha")),
        check_override_completeness(native_expected, facts.get("effective_rope") or {}),
        check_scaling_params(native_expected, facts.get("effective_rope") or {},
                             float(factor), native_max,
                             int(facts.get("effective_max_position") or native_max),
                             expect_yarn),
        check_dispatch(facts.get("rope_class") or "", expect_yarn),
        check_base(native_expected, facts.get("base")),
        check_cache(facts.get("cache_rows"), target_context, expected_rows),
        check_negative_test(derived_native, target_context, facts.get("negative_raises"),
                            expect_yarn),
        check_positive_test(facts.get("positive_ok"), facts.get("positive_ctx"),
                            target_context, expect_yarn),
        check_draft(facts.get("draft"), bool(facts.get("num_draft_tokens_explicit"))),
        check_mechanism(facts.get("shadow_model_dir"), facts.get("legacy_override"),
                        target_context, native_max),
        check_text_config_intact(facts.get("text_config_keys_native"),
                                 facts.get("text_config_keys_effective")),
        check_text_config_resolvable(facts.get("hf_text_config_ok"),
                                     facts.get("hf_text_config_error")),
        check_shadow_current(facts.get("shadow_current"), facts.get("shadow_model_dir")),
    ]
    return checks


# ──────────────────────────────────────────────────────────────
# IO 探测层（需要 sglang + torch；只读 config.json）
# ──────────────────────────────────────────────────────────────


class ProbeUnavailable(RuntimeError):
    pass


def _sha256_file(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _load_sglang():
    try:
        from sglang.srt.configs.model_config import ModelConfig
        from sglang.srt.layers.rotary_embedding.factory import get_rope
        from sglang.srt.utils.hf_transformers.common import get_hf_text_config
        from sglang.srt.utils.hf_transformers_utils import (
            get_config, get_context_length, get_rope_config)
        from sglang.srt.environ import envs
    except Exception as exc:  # noqa: BLE001
        raise ProbeUnavailable(f"sglang 不可导入: {exc}") from exc
    return dict(ModelConfig=ModelConfig, get_rope=get_rope,
                get_hf_text_config=get_hf_text_config, get_config=get_config,
                get_context_length=get_context_length, get_rope_config=get_rope_config,
                envs=envs)


def _rope_facts(cfg, sg) -> dict:
    """按 srt/models/qwen3_5.py:1198-1220 的同参调用复算 rope。"""
    import torch

    text = sg["get_hf_text_config"](cfg)
    rope_theta, rope_scaling = sg["get_rope_config"](text)
    # 与 qwen3_5.py:1202-1204 一致：只有 rope_scaling 不带 rope_type/type 时视为无缩放
    if rope_scaling and not ("rope_type" in rope_scaling or "type" in rope_scaling):
        rope_scaling = None
    prf = getattr(text, "partial_rotary_factor", 1.0)
    head_dim = getattr(text, "head_dim", None) or (
        text.hidden_size // getattr(text, "num_attention_heads", 1))
    max_position = getattr(text, "max_position_embeddings", 8192)
    rope = sg["get_rope"](
        head_size=head_dim,
        rotary_dim=head_dim,
        max_position=max_position,
        rope_scaling=rope_scaling,
        base=rope_theta,
        partial_rotary_factor=prf,
        is_neox_style=True,
        dtype=torch.get_default_dtype(),
    )
    cache = getattr(rope, "cos_sin_cache", None)
    return {
        "rope_class": type(rope).__name__,
        "base": rope_theta,
        "rope_params": dict(rope_scaling) if rope_scaling else None,
        "max_position": int(max_position),
        "cache_rows": int(cache.shape[0]) if cache is not None else None,
    }


def _native_expectations(text, rope_params: dict) -> dict:
    """「原生应有」的语义 key 集合：rope_parameters 优先，text config 兜底。"""
    native = dict(rope_params or {})
    for key in ("rope_theta", "partial_rotary_factor"):
        if key not in native:
            val = getattr(text, key, None)
            if val is not None:
                native[key] = val
    return native


def probe(model_path: str, override: Optional[dict], context_length: int,
          draft_path: Optional[str] = None,
          expected_override: Optional[dict] = None,
          shadow_model_dir: Optional[str] = None) -> dict:
    """抽出 audit() 需要的事实。任何一步跑不起来都抛 ProbeUnavailable（→ REFUSED）。"""
    sg = _load_sglang()
    path = Path(model_path)
    if not path.is_dir():
        raise ProbeUnavailable(f"模型目录不存在: {model_path}")

    facts: dict[str, Any] = {
        "target_context": context_length,
        "config_sha256": _sha256_file(path / "config.json"),
    }

    # ── 原生（不带 override）──────────────────────────────────
    native_cfg = sg["get_config"](model_path, trust_remote_code=True)
    native_text = sg["get_hf_text_config"](native_cfg)
    _, native_rope_params = sg["get_rope_config"](native_text)
    native_rope = _rope_facts(native_cfg, sg)
    derived_native = sg["get_context_length"](native_text)

    facts.update({
        "native_max_position": native_rope["max_position"],
        "native_rope_params": native_rope["rope_params"],
        "native_expected": _native_expectations(native_text, native_rope_params),
        "native_rope_class": native_rope["rope_class"],
        "derived_native_context": int(derived_native),
        "factor": (override or {}).get("text_config", {}).get("rope_parameters", {}).get(
            "factor"),
    })
    if facts["factor"] is None and expected_override:
        facts["factor"] = expected_override.get("text_config", {}).get(
            "rope_parameters", {}).get("factor")

    # ── 反向测试：只抬 context、不给 YaRN → 必须 ValueError ─────
    from types import SimpleNamespace
    holder = SimpleNamespace(hf_config=native_cfg, hf_text_config=native_text,
                             is_draft_model=False)
    try:
        sg["ModelConfig"]._derive_context_length(holder, context_length)
        facts["negative_raises"] = False
    except ValueError:
        facts["negative_raises"] = True
    except Exception:  # noqa: BLE001
        facts["negative_raises"] = None

    # ── 生效配置 ──────────────────────────────────────────────
    # 机制 A（现行）: 引擎 --model-path 指影子目录，config.json 是完整配置。
    # 机制 B（历史）: --json-model-override-args —— 浅 setattr，整体替换
    #   text_config。保留读取路径只为把它判成 FAIL（check_mechanism）。
    facts["legacy_override"] = override
    if shadow_model_dir:
        if not Path(shadow_model_dir).is_dir():
            raise ProbeUnavailable(
                f"影子模型目录不存在: {shadow_model_dir}（先跑 "
                f"scripts/make_longctx_config.py --shadow-from <ckpt>）")
        facts["shadow_model_dir"] = shadow_model_dir
        eff_cfg = sg["get_config"](shadow_model_dir, trust_remote_code=True)
        # 影子 config 必须与「从检查点现算」的结果逐字节一致
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from make_longctx_config import build_longctx_config, dumps
            base_dict = json.loads((Path(model_path) / "config.json").read_text())
            want = dumps(build_longctx_config(base_dict, context_length))
            have = (Path(shadow_model_dir) / "config.json").read_text()
            facts["shadow_current"] = (want == have)
        except Exception as exc:  # noqa: BLE001
            facts["shadow_current"] = None
            facts["shadow_error"] = f"{type(exc).__name__}: {exc}"
    elif override:
        eff_cfg = sg["get_config"](model_path, trust_remote_code=True,
                                   model_override_args=override)
    else:
        eff_cfg = sg["get_config"](model_path, trust_remote_code=True)

    facts["text_config_keys_native"] = len(native_text.to_dict())
    # get_hf_text_config() 是 2026-10-20 的真实崩溃点。它抛异常不能变成
    # REFUSED（那是「没测到」），而是要如实记成 FAIL 事实。
    try:
        eff_text = sg["get_hf_text_config"](eff_cfg)
        facts["hf_text_config_ok"] = True
        facts["text_config_keys_effective"] = len(eff_text.to_dict())
    except Exception as exc:  # noqa: BLE001
        facts["hf_text_config_ok"] = False
        facts["hf_text_config_error"] = f"{type(exc).__name__}: {exc}"
        facts["text_config_keys_effective"] = None
        eff_text = getattr(eff_cfg, "text_config", None) or eff_cfg

    try:
        eff = _rope_facts(eff_cfg, sg)
    except Exception as exc:  # noqa: BLE001
        eff = {}
        facts["effective_error"] = f"{type(exc).__name__}: {exc}"
    facts.update({
        "effective_rope": eff.get("rope_params"),
        "effective_max_position": eff.get("max_position"),
        "rope_class": eff.get("rope_class"),
        "base": eff.get("base"),
        "cache_rows": eff.get("cache_rows"),
    })

    # ── 正向测试：override + env 放行 → 必须成功且等于目标 ──────
    holder2 = SimpleNamespace(hf_config=eff_cfg, hf_text_config=eff_text,
                              is_draft_model=False)
    with sg["envs"].SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN.override(True):
        try:
            sg["ModelConfig"]._derive_context_length(holder2, context_length)
            facts["positive_ok"] = True
            facts["positive_ctx"] = int(holder2.context_len)
        except Exception:  # noqa: BLE001
            facts["positive_ok"] = False
            facts["positive_ctx"] = None

    # ── 草稿侧（风险观测）───────────────────────────────────
    # 只有存在 override 才可能污染草稿 config；没 override 时不必读草稿文件，
    # 直接给出「不适用」的结论（省钱且诚实）。
    if draft_path:
        if override:
            facts["draft"] = _probe_draft(draft_path, override, sg)
        else:
            facts["draft"] = {"polluted": False, "skipped_no_override": True}

    return facts


def _probe_draft(draft_path: str, override: dict, sg) -> dict:
    def _t(cfg):
        sub = getattr(cfg, "text_config", None)
        return type(sub).__name__ if sub is not None else "NoneType"

    clean = sg["get_config"](draft_path, trust_remote_code=True)
    polluted_cfg = sg["get_config"](draft_path, trust_remote_code=True,
                                   model_override_args=override)
    out = {
        "clean_text_type": _t(clean),
        "polluted_text_type": _t(polluted_cfg),
        "polluted": _t(clean) != _t(polluted_cfg),
    }
    try:
        rope = _rope_facts(polluted_cfg, sg)
        out["draft_rope_class"] = rope["rope_class"]
        out["draft_cache_rows"] = rope["cache_rows"]
    except Exception:  # noqa: BLE001
        pass
    return out


# ──────────────────────────────────────────────────────────────
# profile / CLI
# ──────────────────────────────────────────────────────────────


def load_profile(profile_id: str) -> dict:
    path = MODELS_DIR / f"{profile_id}.yaml"
    if not path.is_file():
        raise SystemExit(f"profile 不存在: {path}")
    import yaml
    return yaml.safe_load(path.read_text())


def profile_to_args(profile: dict) -> dict:
    sglang = profile.get("sglang") or {}
    # 旧机制：只解析、不使用 —— 出现即 FAIL（见 check_mechanism）
    legacy = sglang.get("json_model_override_args")
    override = legacy if legacy else None
    shadow = sglang.get("shadow_model_dir")
    spec = sglang.get("speculative") or {}
    return {
        "model_path": profile["model"]["path"],
        "context_length": int(sglang.get("context_length", 0)),
        "override": override,
        "shadow_model_dir": shadow,
        # factor 的权威来源是「生效的 rope_parameters」（probe 读出来），
        # 不在 YAML 里另设一个可漂移的副本。
        "factor": None,
        "draft_path": spec.get("draft_model_path"),
        "num_draft_tokens_explicit": spec.get("num_draft_tokens") is not None,
        "allow_longer_context": bool(sglang.get("allow_longer_context")),
    }


def _print_report(profile_id: Optional[str], facts: dict, checks: list[Check]) -> None:
    head = f"门 0 · RoPE 配置正确性 [{profile_id or facts.get('model_path', '')}]"
    print(head)
    print("─" * len(head))
    print(f"  checkpoint : {facts.get('model_path')}")
    print(f"  config.json: {(facts.get('config_sha256') or '?')[:16]}…")
    print(f"  原生       : max_position={facts.get('native_max_position')} "
          f"derived_context={facts.get('derived_native_context')} "
          f"theta={((facts.get('native_expected') or {}).get('rope_theta'))} "
          f"class={facts.get('native_rope_class')}")
    print(f"  目标       : context_length={facts.get('target_context')} "
          f"factor={facts.get('factor')}")
    if facts.get("shadow_model_dir"):
        print(f"  机制       : 影子模型目录 {facts.get('shadow_model_dir')}")
    print(f"  生效       : class={facts.get('rope_class')} base={facts.get('base')} "
          f"cache_rows={facts.get('cache_rows')}")
    print()
    icon = {PASS: "✓", FAIL: "✗", WARN: "⚠", NORUN: "·"}
    for c in checks:
        print(f"  {icon.get(c.status, '?')} {c.name:24s} {c.status:5s} {c.detail}")
        if c.hint and c.status in (FAIL, WARN, NORUN):
            print(f"      → {c.hint}")
    code = verdict(checks)
    label = {0: "PASS", 1: "FAIL", 3: "REFUSED"}[code]
    print()
    print(f"  结论: {label} (exit {code})")
    if code == 3:
        print("  注意: REFUSED = 没测到，不等于通过。")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="门 0: 长上下文 RoPE 配置正确性（零 GPU）")
    ap.add_argument("--profile", help="profile id（读 model-deploy/models/<id>.yaml）")
    ap.add_argument("--model-path", help="模型目录（与 --profile 二选一）")
    ap.add_argument("--context-length", type=int, help="目标上下文长度")
    ap.add_argument("--factor", type=float, help="YaRN factor")
    ap.add_argument("--override-json", help="--json-model-override-args 的 JSON")
    ap.add_argument("--draft-model-path", help="草稿模型目录（观测草稿侧耦合）")
    ap.add_argument("--shadow-dir", help="影子模型目录（长上下文的 --model-path）")
    ap.add_argument("--expect-config-sha", help="期望的 config.json sha256")
    ap.add_argument("--print-override", action="store_true",
                   help="打印从检查点原生参数生成的完整 override，然后退出")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = ap.parse_args(argv)

    prof = None
    if args.profile:
        prof = load_profile(args.profile)

    if prof:
        pa = profile_to_args(prof)
        model_path = args.model_path or pa["model_path"]
        context_length = args.context_length or pa["context_length"]
        override = pa["override"]
        factor = args.factor or pa["factor"]
        draft_path = args.draft_model_path or pa["draft_path"]
        num_draft_explicit = pa["num_draft_tokens_explicit"]
        shadow = args.shadow_dir or pa["shadow_model_dir"]
    else:
        if not args.model_path:
            ap.error("需要 --profile 或 --model-path")
        model_path = args.model_path
        context_length = args.context_length or 0
        override = json.loads(args.override_json) if args.override_json else None
        factor = args.factor or (
            (override or {}).get("text_config", {}).get("rope_parameters", {}).get("factor", 4.0))
        draft_path = args.draft_model_path
        num_draft_explicit = True  # 手工模式下不评草稿风险
        shadow = args.shadow_dir

    if args.print_override:
        # 只读检查点原生参数，生成完整 override
        try:
            sg = _load_sglang()
            cfg = sg["get_config"](model_path, trust_remote_code=True)
            text = sg["get_hf_text_config"](cfg)
            _, rope_params = sg["get_rope_config"](text)
            native = _native_expectations(text, rope_params)
            max_pos = int(getattr(text, "max_position_embeddings", 0))
        except Exception as exc:  # noqa: BLE001
            print(f"REFUSED: 无法读取检查点原生参数: {exc}", file=sys.stderr)
            return 3
        print(json.dumps(wrap_text_config(
            expected_rope_params(native, max_pos, factor)), ensure_ascii=False))
        return 0

    try:
        facts = probe(model_path, override, context_length,
                      draft_path=draft_path, shadow_model_dir=shadow)
    except ProbeUnavailable as exc:
        payload = {
            "profile": args.profile, "model_path": model_path,
            "target_context": context_length, "verdict": "REFUSED",
            "exit_code": 3, "error": str(exc), "checks": [],
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(f"REFUSED: {exc}", file=sys.stderr)
            print("  注意: REFUSED = 没测到，不等于通过（缺 sglang/torch 或模型目录）",
                  file=sys.stderr)
        return 3

    facts["model_path"] = model_path
    facts["expected_config_sha"] = args.expect_config_sha
    facts["num_draft_tokens_explicit"] = num_draft_explicit
    checks = audit(facts)
    code = verdict(checks)

    if args.json:
        print(json.dumps({
            "profile": args.profile,
            "model_path": model_path,
            "target_context": context_length,
            "factor": facts.get("factor"),
            "config_sha256": facts.get("config_sha256"),
            "native": {
                "max_position_embeddings": facts.get("native_max_position"),
                "derived_context_length": facts.get("derived_native_context"),
                "rope_class": facts.get("native_rope_class"),
                "rope_parameters": facts.get("native_rope_params"),
            },
            "effective": {
                "rope_class": facts.get("rope_class"),
                "base": facts.get("base"),
                "cache_rows": facts.get("cache_rows"),
                "max_position_embeddings": facts.get("effective_max_position"),
                "rope_parameters": facts.get("effective_rope"),
            },
            "draft": facts.get("draft"),
            "verdict": {0: "PASS", 1: "FAIL", 3: "REFUSED"}[code],
            "exit_code": code,
            "checks": [c.as_dict() for c in checks],
        }, ensure_ascii=False, indent=2))
    else:
        _print_report(args.profile, facts, checks)
    return code


if __name__ == "__main__":
    sys.exit(main())
