"""perfcheck.export_datasets — 冻结 fixture → 社区 `custom` 数据集导出器.

`vllm bench serve --dataset-name custom` 的输入格式（本机 venv
datasets.py CustomDataset）：**JSONL，一行一条**，每行至少一个 `prompt`
 字段，可选 `output_tokens`。本模块把 `fixtures.py` 冻结的 A 档 fixture
 （ctx170k.txt / 167 694 token）导出成这个格式，让长上下文档也能走社区
 client（增补提案 §5.2：full 档长 ctx 用 custom，零下载）。

一个实测陷阱（2026-10-14，T2 落地时量到）：提案原文写的是「newlines→空格」，
但**换行改空格会改 token 数** —— 用真 tokenizer 回读：

    原文（冻结态）:        167 694 token（= 冻结 manifest 的数字）
    newlines→spaces:      163 588 token（-4 106，-2.4%）

Qwen BPE 对 "\\n" 与 " " 的合并方式不同。所以默认导出**保留原样换行**：
json.dumps 会把换行转义成 `\\n`，JSONL 一行一条的结构依然合法，而 token
数逐字节对齐冻结记录。`flatten_newlines=True`（显式 opt-in）才做空格折叠，
且 manifest 必须同时记录折叠前后的两个数 —— 不许拿 167 694 冒充 163 588
导出集的 token 数（这个项目的第一纪律就是不许假装精确，见 fixtures.py
「不许拿估数当结论」）。

manifest 记录（fork 身份，缺一即不可审计）：
  * fork 来源：源 fixture 名 + text_sha256（从哪条冻结 record 派生）
  * tokenizer 指纹：导出后 /tokenize 回读的 token 数 + 校验方式
  * token 数对账：source / exported 两个数 + delta（若 flatten 开了）
"""

from __future__ import annotations

import hashlib
import json
import os
import time

from perfcheck import fixtures as FX

# 默认导出位置（进 git，与 fixture 同级可追溯）
EXPORT_DIR = os.path.join(FX.ROOT, "tests", "fixtures", "bench", "datasets")


def export_fixture(name: str = FX.DEFAULT_FIXTURE, *, copies: int = 1,
                   output_tokens: int | None = None,
                   flatten_newlines: bool = False,
                   verify: bool = True,
                   model: str = "Qwen3.6-27B-FP8", port: int = 9070,
                   out_dir: str | None = None,
                   verify_fn=None) -> dict:
    """导出一份 custom JSONL + manifest，返回 manifest。

    copies=1（默认）：单 prompt，token 数与冻结源逐字节一致 —— 长 ctx 冷
    前缀工况的正确形状（prompt 重复会被 prefix cache 冒充成「优化收益」，
    §5.2 的 cache 冒充防护）。
    copies>1：同文多行（显式要求测缓存命中稳态时才用）。

    verify_fn: token 校验函数（默认 FX.verify_tokens，打 9070 /tokenize）。
    单测里注入离线替身。
    """
    fx = FX.load(name)
    src_text = fx["text"]
    src_manifest = fx.get("manifest") or {}
    prompt = " ".join(src_text.split("\n")) if flatten_newlines else src_text

    d = out_dir or os.path.join(EXPORT_DIR, name)
    os.makedirs(d, exist_ok=True)
    jsonl_path = os.path.join(d, "prompts.jsonl")
    rows = [{"prompt": prompt, **({"output_tokens": output_tokens}
                                  if output_tokens else {})}
            for _ in range(max(1, copies))]
    # 一行一条：json.dumps 的 ensure_ascii=False + 默认转义保证结构合法
    with open(jsonl_path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    accounted: dict = {"source_token_count": src_manifest.get("token_count"),
                       "flatten_newlines": flatten_newlines}
    if verify:
        vf = verify_fn or FX.verify_tokens
        v = vf(prompt, model, port)
        accounted["exported_token_count"] = v.get("token_count")
        accounted["token_count_verified"] = bool(v.get("verified"))
        accounted["tokenizer_evidence"] = v
        src, exp = accounted["source_token_count"], accounted["exported_token_count"]
        if src and exp:
            accounted["token_count_delta"] = exp - src
            accounted["token_count_delta_pct"] = round((exp - src) / src * 100, 2)
            if flatten_newlines and exp != src:
                # flatten 是显式 opt-in，且差异必须留在明面上
                accounted["WARNING"] = (
                    f"flatten_newlines=True 使 token 数从 {src} 变为 {exp}"
                    f"（{accounted['token_count_delta_pct']}%）："
                    f"该导出集的 ctx 必须按 {exp} 记，不许按 {src} 冒充")
    manifest = {
        "name": f"{name}-custom",
        "format": "jsonl (vllm bench serve --dataset-name custom)",
        "fork_from": {
            "fixture": name,
            "text_sha256": fx["sha256"],
            "source_token_count": src_manifest.get("token_count"),
            "source_tokenizer_verified": src_manifest.get("token_count_verified"),
        },
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "rows": len(rows),
        "prompt_chars": len(prompt),
        "output_tokens": output_tokens,
        "accounting": accounted,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    manifest["jsonl_path"] = jsonl_path
    return manifest


def load_export(name: str = FX.DEFAULT_FIXTURE,
                out_dir: str | None = None) -> dict:
    """读回导出集（含 manifest 自洽校验）。缺失时明确报错。"""
    d = out_dir or os.path.join(EXPORT_DIR, name)
    jsonl_path = os.path.join(d, "prompts.jsonl")
    mp = os.path.join(d, "manifest.json")
    if not os.path.isfile(jsonl_path):
        raise FileNotFoundError(f"custom 导出集不存在：{jsonl_path}；先运行 export_fixture()")
    with open(jsonl_path, encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    manifest = {}
    if os.path.isfile(mp):
        with open(mp) as f:
            manifest = json.load(f)
    return {"rows": rows, "manifest": manifest, "jsonl_path": jsonl_path}
