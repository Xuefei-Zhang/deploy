"""perfcheck.fixtures — A 档激励集（冻结的合成 prompt）.

A 档的定义（GLOSSARY）：固化在仓库里的合成 prompt 集，每次测试使用同一份。

关键在于**冻结**：
  * 文本一旦生成就提交进仓库（`tests/fixtures/bench/*.txt`），此后不再重算；
  * manifest 记录来源文件及其 SHA256、目标 token 数、**经真实 tokenizer 校验**
    的实际 token 数、文本自身 SHA256；
  * 源文档后续被改动**不会**影响已冻结的 fixture（这正是冻结的意义）；
  * 重算必须显式 `--rebuild`，并会在 manifest 里留下新的来源指纹。

为什么用仓库自己的文档当语料：本机是零外网环境，而 agent 会话的系统上下文
恰恰就是这类项目文档（几十K ~ 上百K）。用随机的 lorem ipsum 测不出真实形态；
用仓库文档既不依赖网络，又是真实分布的语料。
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FIXTURE_DIR = os.path.join(ROOT, "tests", "fixtures", "bench")

# 语料来源（固定顺序 = 确定性）。全部是仓库内的真实项目文档。
CORPUS = [
    "AGENTS.md",
    "GLOSSARY.md",
    "docs/perfcheck-verification-framework.md",
    "docs/vllm-27b-blackwell-optimization-analysis-20261008.md",
]

# 冻结目标：170K 落在线上真实会话的观测区间（121K–171K，见 .scratch 采样）
DEFAULT_FIXTURE = "ctx170k"
TARGETS = {"ctx170k": 170_000}

SEP = "\n\n<!-- ─────────────────────────────── -->\n\n"


def corpus_files() -> list[tuple[str, str]]:
    """返回 [(相对路径, 绝对路径)]，跳过不存在的。"""
    out = []
    for rel in CORPUS:
        p = os.path.join(ROOT, rel)
        if os.path.isfile(p):
            out.append((rel, p))
    return out


def build_text(target_tokens: int, chars_per_token: float = 4.0) -> str:
    # 注：默认 4.0 只是第一遍的估计值，build() 会用真实 tokenizer 标定后重建。
    """按固定顺序拼接语料直到字符数达标，在段落边界截断。

    chars_per_token 只用于决定"要多少字符"，**不作为 token 数的结论** ——
    真实 token 数由 verify_tokens() 用模型的 tokenizer 定。
    """
    parts = []
    for _, p in corpus_files():
        with open(p, encoding="utf-8", errors="replace") as f:
            parts.append(f.read().strip())
    if not parts:
        raise RuntimeError("语料为空：仓库文档都不存在？")
    blob = SEP.join(parts)
    need = int(target_tokens * chars_per_token)
    if len(blob) >= need:
        cut = blob.rfind("\n\n", 0, need)
        return blob[:cut if cut > need * 0.9 else need]
    reps = need // len(blob) + 1
    out = (SEP + blob).join([""] * (reps + 1)).lstrip(SEP)
    cut = out.rfind("\n\n", 0, need)
    return out[:cut if cut > need * 0.9 else need]


def verify_tokens(text: str, model: str, port: int = 9070) -> dict:
    """用真实 tokenizer 数 token（vLLM /tokenize）。失败则显式标记未校验。"""
    try:
        body = json.dumps({"model": model, "prompt": text}).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/tokenize", data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer sk-vllm-local"})
        with urllib.request.urlopen(req, timeout=120) as r:
            d = json.loads(r.read().decode())
        return {"verified": True, "token_count": d.get("count"),
                "tokenizer": model, "method": "server /tokenize"}
    except Exception as e:
        return {"verified": False, "token_count": None,
                "reason": f"{type(e).__name__}: {e}",
                "method": "未校验（/tokenize 不可用）"}


def build(name: str = DEFAULT_FIXTURE, target_tokens: int | None = None,
          model: str = "Qwen3.6-27B-FP8", verify: bool = True,
          out_dir: str | None = None) -> dict:
    """生成并落盘一份 fixture + manifest。返回 manifest。"""
    tgt = target_tokens or TARGETS.get(name, 170_000)
    d = out_dir or FIXTURE_DIR
    os.makedirs(d, exist_ok=True)

    # 两遍标定（2026-10-13 实测教训）：
    # 先按 4 字符/token 估一版，用真实 tokenizer 量出实际比值，再重建一次。
    # 否则中文占比较高的语料会被高估 —— 第一次跑的“170K”fixture 实际是
    # 289 179 token（真实比值 2.351，不是 4.0）。**不许拿估数当结论。**
    text = build_text(tgt)
    calib: dict = {}
    if verify:
        v0 = verify_tokens(text, model)
        calib["pass1"] = {"target_tokens": tgt, "measured": v0.get("token_count"),
                         "ratio_chars_per_token": 4.0, "verified": bool(v0.get("verified"))}
        if v0.get("verified") and v0.get("token_count"):
            real_cpt = len(text) / v0["token_count"]
            if abs(v0["token_count"] - tgt) / tgt > 0.05:
                text = build_text(tgt, chars_per_token=real_cpt)
                calib["pass2"] = {"ratio_chars_per_token": round(real_cpt, 3), "rebuilt": True}
    ver = verify_tokens(text, model) if verify else {"verified": False,
                                                    "reason": "verify=False"}
    manifest = {
        "name": name,
        "target_tokens": tgt,
        "token_count": ver.get("token_count"),
        "token_count_verified": bool(ver.get("verified")),
        "tokenizer_evidence": ver,
        "chars": len(text),
        "chars_per_token_actual": (round(len(text) / ver["token_count"], 3)
                                   if ver.get("token_count") else None),
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "corpus": [{"path": rel,
                    "sha256": hashlib.sha256(open(p, "rb").read()).hexdigest()[:16]}
                   for rel, p in corpus_files()],
        "calibration": calib,
        "built_at": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
    }
    with open(os.path.join(d, f"{name}.txt"), "w", encoding="utf-8") as f:
        f.write(text)
    with open(os.path.join(d, f"{name}.manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    return manifest


def load(name: str = DEFAULT_FIXTURE, out_dir: str | None = None) -> dict:
    """读取冻结的 fixture。缺失时明确报错，不静默回退到合成内容。"""
    d = out_dir or FIXTURE_DIR
    tp = os.path.join(d, f"{name}.txt")
    mp = os.path.join(d, f"{name}.manifest.json")
    if not os.path.isfile(tp):
        raise FileNotFoundError(f"fixture '{name}' 未冻结（{tp}）；先运行 build()/--rebuild")
    with open(tp, encoding="utf-8") as f:
        text = f.read()
    manifest = {}
    if os.path.isfile(mp):
        with open(mp, encoding="utf-8") as f:
            manifest = json.load(f)
    actual = hashlib.sha256(text.encode()).hexdigest()
    if manifest.get("text_sha256") and manifest["text_sha256"] != actual:
        raise RuntimeError(f"fixture '{name}' 内容与 manifest 不符 —— 被手改过？")
    return {"name": name, "text": text, "manifest": manifest, "sha256": actual}
