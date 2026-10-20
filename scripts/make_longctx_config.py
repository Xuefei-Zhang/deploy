#!/usr/bin/env python3
"""从检查点原生 config.json 派生「长上下文」config.json。

为什么需要它（2026-10-20 实测，血的教训）
------------------------------------------
`--json-model-override-args` 走的是 transformers `PretrainedConfig.update()`，
它是**浅 setattr**：`{"text_config": {"rope_parameters": {...}}}` 会把
`text_config` **整体替换**，而不是递归合并。实测原生 text_config 有 34 个键
（hidden_size / num_hidden_layers / layer_types / …），施加该 override 后只剩
1 个键 `rope_parameters`。

后果不是「位置编码不对」，而是**直接崩**：
  - 主模型失去全部结构参数，本来也加载不了；
  - 更早触发的是 DFlash2 draft 的 config 解析 —— 草稿 config 原本没有
    text_config，被塞进一个只含 rope_parameters 的 dict 后，
    sglang `get_hf_text_config()` 会把它 `PretrainedConfig(**dict)` 化，
    transformers 的 yarn 校验再去读 `max_position_embeddings`：
      AttributeError: 'PreTrainedConfig' object has no attribute
                      'max_position_embeddings'

所以正确做法不是「把 override 写全」，而是**产出完整 config 文件**，通过
`--decrypted-config-file`（sglang 支持绝对文件路径，见 transformers
`configuration_utils._get_config_dict` 的 `os.path.isfile` 分支）喂给引擎。
这样：
  - 主模型拿到的是完整配置（只改 rope_parameters 三个键）；
  - draft 走它自己的 `decrypted_draft_config_file` 通路（未设置 → 读它自己的
    config.json），**不会被污染**；
  - `max_position_embeddings` 保持原生值 —— YaRN 的 factor 覆盖它，不是改它。

用法
----
  python3 scripts/make_longctx_config.py \\
      --base <ckpt>/config.json --out <chain>/config-1m.json --context-length 1048576

  python3 scripts/make_longctx_config.py ... --check     # 只比对，不写
  exit 0 = 一致 / 1 = 不一致或缺文件 / 3 = REFUSED（checkpoint 结构不支持）

为什么最终用「影子模型目录」而不是 `--decrypted-config-file`
----------------------------------------------------------
`sglang --decrypted-config-file` 最终落到 transformers 的
`_get_config_dict`，只有当 `pretrained_model_name_or_path` **本身是文件**时才
直接用它；传绝对路径给 `_configuration_file` 会被 `cached_file()` 当相对文件名
解析，静默回落到检查点原生的 config.json（实测：rope_type 仍是 default）。
写入检查点目录又不该做（冻结产物）。所以这里把完整 config 落成影子目录里的真
文件，其余条目 symlink 到检查点，用 `--model-path` 指影子目录 —— 路径干净、
不需要引擎补丁、草稿模型完全不受影响。
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys

EXIT_OK = 0
EXIT_MISMATCH = 1
EXIT_REFUSED = 3

# 原生 rope_parameters 里必须已经存在的键。缺任何一个都说明这个检查点不是
# 我们分析过的那一族（例如缺 mrope_section 会静默退化成 1-D RoPE，不报错），
# 所以宁可 REFUSED 也不要「猜着补」。
REQUIRED_NATIVE_ROPE_KEYS = (
    "rope_theta",
    "partial_rotary_factor",
    "mrope_section",
    "mrope_interleaved",
)


class Refused(Exception):
    """checkpoint 结构不满足前提 —— 拒绝生成，而不是猜。"""


def build_longctx_config(base: dict, context_length: int) -> dict:
    """返回完整的长上下文 config（深拷贝；不改入参）。

    只动 text_config.rope_parameters 的三个键：
      rope_type                          -> "yarn"
      factor                             -> context_length / native_max_pos
      original_max_position_embeddings   -> native_max_pos
    其余键（含 max_position_embeddings）逐字节保留。
    """
    if not isinstance(base, dict):
        raise Refused("base config 不是 JSON 对象")
    text_config = base.get("text_config")
    if not isinstance(text_config, dict):
        raise Refused("base config 没有 text_config 对象（不是多模态嵌套结构）")

    native_max_pos = text_config.get("max_position_embeddings")
    if not isinstance(native_max_pos, int) or native_max_pos <= 0:
        raise Refused(f"text_config.max_position_embeddings 不可用: {native_max_pos!r}")

    if context_length <= native_max_pos:
        raise Refused(
            f"context_length({context_length}) <= 原生 max_position_embeddings"
            f"({native_max_pos})：这条路不需要 YaRN，请直接设 context_length"
        )

    rope = text_config.get("rope_parameters")
    if not isinstance(rope, dict):
        raise Refused("text_config.rope_parameters 不是对象")
    missing = [k for k in REQUIRED_NATIVE_ROPE_KEYS if k not in rope]
    if missing:
        raise Refused(
            "原生 rope_parameters 缺键 %s —— 补猜测值会静默改变位置编码语义"
            % (", ".join(missing),)
        )

    factor = context_length / native_max_pos
    if not float(factor).is_integer():
        raise Refused(
            f"context_length/native_max_pos = {factor} 不是整数："
            "YaRN cache 覆盖范围会与 context_length 不一致（长位置静默错）"
        )

    out = copy.deepcopy(base)
    patched = dict(rope)
    patched["rope_type"] = "yarn"
    patched["factor"] = float(factor)
    patched["original_max_position_embeddings"] = native_max_pos
    out["text_config"]["rope_parameters"] = patched

    # 硬不变式：绝不改 max_position_embeddings（YaRN 覆盖它，不是改它）
    if out["text_config"]["max_position_embeddings"] != native_max_pos:
        raise AssertionError("内部错误：max_position_embeddings 被改动")
    return out


def dumps(config: dict) -> str:
    """稳定序列化（同样的输入 → 逐字节同样的输出，供 --check 比对）。"""
    return json.dumps(config, indent=2, ensure_ascii=False) + "\n"


def load_json(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_atomic(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def build_shadow_dir(src_dir: str, shadow_dir: str, config_text: str) -> list[str]:
    """把 src_dir 下除 config.json 外的条目 symlink 到 shadow_dir，并写入 config。

    幂等：已存在的正确 symlink 不动；指向别处的 symlink 会被改指；真实文件不删
    （避免误删），但会报错返回。返回被创建/修正的条目名（排序后）。
    """
    if not os.path.isdir(src_dir):
        raise Refused(f"检查点目录不存在: {src_dir}")
    os.makedirs(shadow_dir, exist_ok=True)
    touched: list[str] = []
    for entry in sorted(os.listdir(src_dir)):
        if entry == "config.json":
            continue
        target = os.path.join(src_dir, entry)
        link = os.path.join(shadow_dir, entry)
        if os.path.islink(link):
            if os.readlink(link) == target:
                continue
            os.unlink(link)
            os.symlink(target, link)
            touched.append(entry)
        elif os.path.exists(link):
            raise Refused(f"影子目录里 {link} 是真实文件，不覆盖（先人工确认）")
        else:
            os.symlink(target, link)
            touched.append(entry)
    write_atomic(os.path.join(shadow_dir, "config.json"), config_text)
    return touched



def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__ and "生成完整的长上下文 config.json")
    ap.add_argument("--base", required=True, help="检查点原生 config.json")
    ap.add_argument("--out", required=True, help="输出路径（绝对路径，喂给 --decrypted-config-file）")
    ap.add_argument("--context-length", type=int, required=True)
    ap.add_argument("--check", action="store_true", help="只比对 out 是否与应生成内容一致")
    ap.add_argument(
        "--shadow-from",
        metavar="SRC_DIR",
        help="同时构建影子模型目录：把 SRC_DIR 下除 config.json 外的条目 symlink 到 out 的父目录",
    )
    ap.add_argument("--json", action="store_true", help="输出机读摘要")
    a = ap.parse_args(argv)

    try:
        base = load_json(a.base)
        cfg = build_longctx_config(base, a.context_length)
    except Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return EXIT_REFUSED
    except (OSError, json.JSONDecodeError) as e:
        print(f"REFUSED: 读不了 base config: {e}", file=sys.stderr)
        return EXIT_REFUSED

    want = dumps(cfg)
    native_max_pos = base["text_config"]["max_position_embeddings"]
    rope = cfg["text_config"]["rope_parameters"]
    summary = {
        "base": a.base,
        "out": a.out,
        "context_length": a.context_length,
        "native_max_position_embeddings": native_max_pos,
        "factor": rope["factor"],
        "rope_type": rope["rope_type"],
        "text_config_keys": len(cfg["text_config"]),
        "base_text_config_keys": len(base["text_config"]),
    }

    if a.check:
        try:
            have = open(a.out, encoding="utf-8").read()
        except OSError:
            have = None
        same = have == want
        summary["check"] = "identical" if same else "differs"
        if a.json:
            print(json.dumps(summary, ensure_ascii=False))
        else:
            print(("✓ " if same else "✗ ") + f"{a.out}: {summary['check']}")
        return EXIT_OK if same else EXIT_MISMATCH

    write_atomic(a.out, want)
    summary["shadow_from"] = a.shadow_from
    if a.shadow_from:
        shadow_dir = os.path.dirname(os.path.abspath(a.out))
        try:
            summary["shadow_links_touched"] = build_shadow_dir(a.shadow_from, shadow_dir, want)
        except Refused as e:
            print(f"REFUSED: {e}", file=sys.stderr)
            return EXIT_REFUSED
    if a.json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(
            f"✓ {a.out}: rope_type={rope['rope_type']} factor={rope['factor']} "
            f"（{native_max_pos} → {a.context_length}，text_config 保留 "
            f"{len(cfg['text_config'])}/{len(base['text_config'])} 个键）"
        )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
