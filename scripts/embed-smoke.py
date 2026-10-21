#!/usr/bin/env python3
"""embed-smoke.py — 嵌入服务的活体冒烟：唯一能证明它「真在嵌入」的检查。

为什么需要它
────────────
`/health` 返回 200 只能说明进程活着。嵌入服务有三种「全绿但坏」的方式：

  1. **路由没接上** —— 15721 里没有这条 model_name，或者把它转给了聊天后端
     （那边会回 400 "does not appear to be an embedding model"）。
  2. **没真在算** —— 返回了正确维度的向量，但全是同一个值（`--is-embedding`
     漏了、权重没加载、量化标定坏了）。
  3. **语义坏了** —— 维度对、不报错，但相似度排序乱（RAG 会静默召回垃圾）。

所以判据必须落在数据上（缺一不可）：

  · `usage.prompt_tokens > 0`            —— 确实编码了 token
  · 维度 == profile 声明的 `embedding_dim`
  · 向量非常数（逐元素方差 > 0）
  · 同义对 > 相关对 > 无关对，且 `同义 - 无关 >= 0.15`
  · 检索：5 篇互不相同的文档里，query 必须召回它对应的那篇（top-1 命中）
  · 过代理时 `response.model` == 请求的别名（这才是「路由」，不是「能连上」）

退出码（沿用 perfcheck 的约定）：

  0  全部通过
  1  有检查失败（硬失败）
  3  服务没在跑 / 拿不到数据 —— **不出结论，绝不报通过**

用法
────
    python3 scripts/embed-smoke.py                 # 直连 9075 + 过代理 15721
    python3 scripts/embed-smoke.py --direct-only   # 只测 9075
    python3 scripts/embed-smoke.py --json          # 给 CI / 脚本吃
    sglang_coder390_mixed embed-test               # 同一件事，走链路 wrapper

注意：冒烟和压测都必须用**内容唯一**的文本。嵌入服务有 radix 前缀缓存，
重复文本会命中缓存，测出来的是缓存速度（2026-10-21 实测踩过：8K 文本
"53 ms" 那次就是假的）。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = ROOT / "model-deploy" / "models"
REGISTER_SH = ROOT / "deploy-lib" / "litellm-register.sh"
PROXY_CONFIG = ROOT / "proxy-switch" / "litellm-proxy-config.yaml"

EXIT_PASS, EXIT_FAIL, EXIT_NO_DATA = 0, 1, 3

# ── 判据里的阈值（实测值见注释，改这里要同时改 docs/embedding-rag.md）──────
MIN_SYNONYM_COS = 0.60      # 带 nonce 实测 0.758（不带 nonce 0.889）—— 只做宽松地板
MIN_SYN_MINUS_UNRELATED = 0.15  # 实测 0.37（带 nonce）
MIN_RELATED_MINUS_UNRELATED = 0.05  # 实测 0.19（带 nonce）
# 新鲜的 prefill 实测 19–22K tok/s；命中 radix 前缀缓存可到 240K tok/s。
# 超过这个阈值就怀疑「唯一文本没做到」，把数字标成不可信（不判失败）。
CACHE_SUSPECT_TOK_S = 100_000
NONCE = uuid.uuid4().hex[:8]  # 让每段文本唯一，避开前缀缓存

# 用来拼长文本的单元（长度会被 len() 用来换算「需要几个单元」）
UNIT = "检索增强生成需要把文档切块后嵌入向量库。"

SEPARATION = {
    #            锚点文本                       对比文本
    "synonym": ("向量库的容量应该怎么估算", "给向量数据库做容量规划的方法"),
    "related": ("向量库的容量应该怎么估算", "显存占用与并发请求数的关系"),
    "unrelated": ("向量库的容量应该怎么估算", "今天午饭吃什么好呢"),
}

RETRIEVAL = [
    ("GPU 显存不够时应该怎么办", [
        ("显存不足时，可以调小 KV cache 的 token 上限", True),
        ("如何用 rsync 同步大文件到另一台机器", False),
        ("Python asyncio 的事件循环是怎么调度的", False),
        ("红烧肉要先焯水还是直接下锅", False),
        ("MySQL 索引失效的常见原因", False),
    ]),
    ("给服务加健康检查应该检查什么", [
        ("健康检查要打到真实数据路径，不能只看端口通不通", True),
        ("Git 分支合并冲突怎么解决", False),
        ("怎么用 ffmpeg 把视频转成 H.265", False),
        ("婚礼请柬的措辞怎么写", False),
        ("SQLite 的 WAL 模式有什么好处", False),
    ]),
]


# ── 事实源读取 ────────────────────────────────────────────────


def _load_yaml(path):
    try:
        import yaml
    except ImportError:
        return None
    try:
        with open(path) as f:
            return yaml.safe_load(f)
    except Exception:
        return None


def embedding_profiles():
    """`kind: embedding` 的 profile —— 与 LiteLLM 路由生成器同源。"""
    out = []
    for yml in sorted(MODELS_DIR.glob("*.yaml")):
        data = _load_yaml(yml)
        if not isinstance(data, dict) or data.get("kind") != "embedding":
            continue
        model = data.get("model") or {}
        net = data.get("network") or {}
        if model.get("served_name") and net.get("port"):
            out.append({
                "id": data.get("id", yml.stem),
                "name": model["served_name"],
                "dim": model.get("embedding_dim"),
                "port": net["port"],
                # KV 池同时也是**单请求的硬上限**（超出 = 永远排队，不报 400）
                "pool": ((data.get("sglang") or {}).get("max_total_tokens")
                         or model.get("max_total_tokens")),
            })
    return out


def proxy_port():
    """端口事实源是 deploy-lib/litellm-register.sh（LITELLM_PORT=…）。"""
    try:
        m = re.search(r"^LITELLM_PORT=(\d+)", REGISTER_SH.read_text(), re.M)
        if m:
            return int(m.group(1))
    except OSError:
        pass
    return 15721


def proxy_key():
    """master_key 的事实源是生成出来的代理配置。"""
    cfg = _load_yaml(PROXY_CONFIG)
    if isinstance(cfg, dict):
        key = (cfg.get("general_settings") or {}).get("master_key")
        if key:
            return key
    return "sk-litellm-proxy"


# ── HTTP ─────────────────────────────────────────────────────


def http_json(url, payload=None, timeout=120, api_key=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        return e.code, {"error": body}
    except Exception as e:  # 连不上 / 超时
        return None, {"error": str(e)}


def cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def variance(vec):
    if not vec:
        return 0.0
    mu = sum(vec) / len(vec)
    return sum((x - mu) ** 2 for x in vec) / len(vec)


# ── 检查器 ───────────────────────────────────────────────────


class Checks:
    def __init__(self, verbose=True):
        self.results = []
        self.verbose = verbose

    def record(self, name, ok, detail="", fatal=True):
        self.results.append({"check": name, "ok": bool(ok),
                             "fatal": bool(fatal), "detail": detail})
        if self.verbose:
            mark = "✓" if ok else ("✗" if fatal else "⚠")
            print(f"    {mark} {name}" + (f"  —— {detail}" if detail else ""))
        return ok

    @property
    def failed(self):
        return any(not r["ok"] and r["fatal"] for r in self.results)


def embed(base_url, texts, expect_model=None, api_key=None, timeout=120):
    """一次嵌入调用，返回 (latency_s, payload)。"""
    t0 = time.time()
    status, body = http_json(f"{base_url}/v1/embeddings",
                             {"model": expect_model, "input": texts},
                             timeout=timeout, api_key=api_key)
    return time.time() - t0, status, body


def check_layer(label, base_url, model_name, dim, api_key=None,
                expect_alias=None, concurrency=4, timeout=120, verbose=True,
                pool=None, long_frac=0.8, probe_ceiling=False,
                ceiling_timeout=25):
    """一个层（9075 直连 / 15721 代理）的全部检查。返回 (checks, stats)。"""
    c = Checks(verbose=verbose)
    stats = {"layer": label, "base_url": base_url, "ok": False}

    if verbose:
        print(f"\n  ── {label}  ({base_url}) ──")

    # 1. 模型清单：代理这一层必须能看见别名（没有就是配置漂移）
    status, body = http_json(f"{base_url}/v1/models", timeout=15, api_key=api_key)
    if status is None:
        c.record("服务可达", False, f"{body.get('error')}")
        return c, stats
    ids = [m.get("id") for m in (body.get("data") or [])]
    c.record("服务可达", True, f"/v1/models → {len(ids)} 个模型")
    if expect_alias:
        c.record("别名在模型清单里", model_name in ids,
                 f"要找 {model_name}，实际 {ids}")

    # 2. 真在算：token 数 > 0，维度对，向量非常数
    anchor, compare = SEPARATION["synonym"]
    probe = f"{anchor} [{NONCE}]"
    dt, status, body = embed(base_url, [probe], expect_model=model_name,
                             api_key=api_key, timeout=timeout)
    if status != 200 or "data" not in body:
        c.record("嵌入请求成功", False, f"HTTP {status} {str(body)[:160]}")
        return c, stats

    item = body["data"][0]
    vec = item["embedding"]
    used = (body.get("usage") or {}).get("prompt_tokens")
    c.record("嵌入请求成功", True, f"{dt * 1000:.0f} ms")
    c.record("确实编码了 token", bool(used and used > 0),
             f"usage.prompt_tokens={used}")
    c.record("维度符合 profile", len(vec) == dim,
             f"实际 {len(vec)}，profile 声明 {dim}")
    c.record("向量非常数（没有退化成零/常数向量）", variance(vec) > 0,
             f"方差 {variance(vec):.3g}")
    if expect_alias:
        c.record("响应自报的 model 就是别名（路由判据）",
                 body.get("model") == expect_alias,
                 f"响应 model={body.get('model')!r}，请求 model={expect_alias!r}")
    else:
        if verbose:
            print(f"    · 响应自报 model={body.get('model')!r}（直连层不做路由断言）")
    stats["dim"] = len(vec)
    stats["ms_single"] = round(dt * 1000, 1)

    # 3. 语义：同义 > 相关 > 无关
    pairs = {}
    for kind, (a, b) in SEPARATION.items():
        _, status, body = embed(base_url, [f"{a} [{NONCE}]", f"{b} [{NONCE}]"],
                                expect_model=model_name, api_key=api_key,
                                timeout=timeout)
        if status != 200 or "data" not in body:
            c.record(f"语义检查-{kind}", False, f"HTTP {status}")
            return c, stats
        pairs[kind] = cosine(body["data"][0]["embedding"],
                             body["data"][1]["embedding"])
    stats["separation"] = {k: round(v, 4) for k, v in pairs.items()}
    if verbose:
        print("    · 余弦：同义 %.4f / 相关 %.4f / 无关 %.4f"
              % (pairs["synonym"], pairs["related"], pairs["unrelated"]))
    c.record("同义 > 相关", pairs["synonym"] > pairs["related"],
             f"{pairs['synonym']:.4f} vs {pairs['related']:.4f}")
    c.record("相关 > 无关", pairs["related"] > pairs["unrelated"],
             f"{pairs['related']:.4f} vs {pairs['unrelated']:.4f}")
    c.record("同义分数达标", pairs["synonym"] >= MIN_SYNONYM_COS,
             f"{pairs['synonym']:.4f} >= {MIN_SYNONYM_COS}")
    c.record("同义-无关 有区分度",
             pairs["synonym"] - pairs["unrelated"] >= MIN_SYN_MINUS_UNRELATED,
             f"差值 {pairs['synonym'] - pairs['unrelated']:.4f} "
             f">= {MIN_SYN_MINUS_UNRELATED}")

    # 4. 检索 top-1：这才是 RAG 真正要的东西
    hits = 0
    for query, docs in RETRIEVAL:
        texts = [f"{query} [{NONCE}]"] + [f"{d} [{NONCE}]" for d, _ in docs]
        _, status, body = embed(base_url, texts, expect_model=model_name,
                                api_key=api_key, timeout=timeout)
        if status != 200 or "data" not in body:
            c.record("检索 top-1", False, f"HTTP {status}")
            return c, stats
        emb = [d["embedding"] for d in body["data"]]
        sims = [cosine(emb[0], e) for e in emb[1:]]
        best = max(range(len(sims)), key=lambda i: sims[i])
        hits += 1 if docs[best][1] else 0
    c.record("检索 top-1 全部命中", hits == len(RETRIEVAL),
             f"{hits}/{len(RETRIEVAL)} 条 query 召回了对应文档")
    stats["retrieval_hits"] = hits

    # 5. 大块：RAG 真实形态是「1K token 级的块」，而 KV 池（max_total_tokens）
    #    同时就是**单请求的硬上限** —— 超过它请求会永远排队（不报 400），所以
    #    这里按池的大小发一块（默认 80%），证明「池确实是这个数」，而不是写死一个
    #    好通过的小文本。
    probe = "用于标定字符与 token 比例的探针文本。" * 5
    _, status, body = embed(base_url, [probe], expect_model=model_name,
                            api_key=api_key, timeout=timeout)
    chars_per_tok = None
    target_tok = None
    if status == 200 and body.get("usage", {}).get("prompt_tokens"):
        chars_per_tok = len(probe) / body["usage"]["prompt_tokens"]
    if pool and chars_per_tok:
        target_tok = int(pool * long_frac)
        n_units = max(1, int(target_tok * chars_per_tok / len(UNIT)))
        # 前面加一个「层标签」，让两层的大块在**第一个 token 就分叉** ——
        # 否则先跑的那层会把 UNIT*n 送进 radix 缓存，后跑的那层整段命中缓存，
        # 测出来的是缓存速度（实测：同样 7121 tok，直连 366 ms / 代理 29 ms）。
        long_text = f"（{label}）" + (UNIT * n_units) + f" [{NONCE}L]"
    else:
        long_text = f"（{label}）" + (UNIT * 40) + f" [{NONCE}L]"
    dt_long, status, body = embed(base_url, [long_text], expect_model=model_name,
                                  api_key=api_key, timeout=timeout)
    if status == 200 and "data" in body:
        tok = (body.get("usage") or {}).get("prompt_tokens") or 0
        c.record("大块单请求可算（RAG 的 1K+ token 块）", True,
                 f"{tok} tok → {dt_long * 1000:.0f} ms "
                 f"({tok / max(dt_long, 1e-6):.0f} tok/s)")
        if pool:
            c.record("大块没超过 KV 池（超池 = 永远排队，不是 400）", tok <= pool,
                     f"{tok} ≤ max_total_tokens={pool}")
        # 新鲜的 prefill 实测 19–22K tok/s；命中前缀缓存时能到 240K tok/s。
        # 「比理论还快」几乎总是唯一文本没做到 -> 数字不可信。10 倍余量足够。
        rate = tok / max(dt_long, 1e-9)
        if rate > CACHE_SUSPECT_TOK_S:
            c.record("大块速度不像命中前缀缓存", False,
                     f"{rate:.0f} tok/s > {CACHE_SUSPECT_TOK_S} —— 疑似缓存命中，"
                     f"换唯一文本重测（本轮数字不可信）", fatal=False)
        stats["long_ms"] = round(dt_long * 1000, 1)
        stats["long_tokens"] = tok
        stats["long_tok_s"] = round(rate, 1)
    else:
        c.record("大块单请求可算（RAG 的 1K+ token 块）", False,
                 f"HTTP {status} {str(body)[:120]}")

    if probe_ceiling and pool and chars_per_tok and target_tok:
        # 一次性演示「超池」的行为：不判失败，只把观察到的事实打出来 ——
        # 这条是给排障用的（用户以为服务挂了，其实只是请求永远排不上队）。
        # 附带的真判据：超池请求挂住后，小请求还能不能用（能 = 服务没死）。
        over = (UNIT * max(1, int(target_tok * 1.4 * chars_per_tok / len(UNIT)))) \
            + f" [{NONCE}O]"
        dt_over, status_over, body_over = embed(base_url, [over],
                                                expect_model=model_name,
                                                api_key=api_key,
                                                timeout=ceiling_timeout)
        if verbose:
            print(f"    · 超池探针（约 {int(target_tok * 1.4)} tok > 池 {pool}）："
              + (f"竟然返回 200（{dt_over:.1f}s）—— 池可能比声明的大"
                 if status_over == 200 else
                 f"{ceiling_timeout}s 内没返回（{str(body_over.get('error'))[:50]}）"
                 "—— 与预期一致：超池 = 永远排队，不是 400"))
        _, status_after, _ = embed(base_url, [f"超池请求之后的小请求 [{NONCE}O2]"],
                                   expect_model=model_name, api_key=api_key,
                                   timeout=timeout)
        c.record("超池请求挂住后小请求仍可用（服务没死）", status_after == 200,
                 f"HTTP {status_after}")

    if concurrency > 1:
        batch = []
        for i in range(concurrency):
            batch.append(("嵌入并发压测第 %d 路，内容必须唯一，否则会被前缀缓存命中 [%s-%d]"
                          % (i, NONCE, i)) * 3)
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=concurrency) as pool_exec:
            futs = [pool_exec.submit(embed, base_url, [t], model_name, api_key, timeout)
                    for t in batch]
            outs = [f.result() for f in futs]
        wall = time.time() - t0
        ok_n = sum(1 for _, s, b in outs if s == 200 and "data" in b)
        toks = sum(((b.get("usage") or {}).get("prompt_tokens") or 0)
                   for _, s, b in outs if s == 200)
        c.record(f"并发 {concurrency} 路全部成功", ok_n == concurrency,
                 f"{ok_n}/{concurrency}")
        if ok_n:
            if verbose:
                print(f"    · 并发 {concurrency}：{wall:.2f}s 墙钟 → "
                      f"{concurrency / wall:.1f} req/s，{toks / wall:.0f} tok/s")
            stats["concurrency"] = {"n": concurrency, "wall_s": round(wall, 2),
                                    "req_s": round(concurrency / wall, 2),
                                    "tok_s": round(toks / wall, 1)}

    stats["ok"] = not c.failed
    return c, stats


# ── main ─────────────────────────────────────────────────────


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="嵌入服务活体冒烟（直连 9075 + 过代理 15721）")
    ap.add_argument("--direct-url", default=None, help="默认 http://127.0.0.1:<profile port>")
    ap.add_argument("--proxy-url", default=None, help="默认 http://127.0.0.1:15721")
    ap.add_argument("--direct-only", action="store_true", help="只测直连层")
    ap.add_argument("--proxy-only", action="store_true", help="只测代理层")
    ap.add_argument("--model", default=None, help="覆盖 profile 的 served_name")
    ap.add_argument("--dim", type=int, default=None, help="覆盖 profile 的 embedding_dim")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--long-frac", type=float, default=0.8,
                    help="大块检查用掉 KV 池的比例（默认 0.8）")
    ap.add_argument("--probe-ceiling", action="store_true",
                    help="额外演示「超池」行为：请求会一直排队（不报 400），"
                         "顺带验证服务没死。会多花 --ceiling-timeout 秒")
    ap.add_argument("--ceiling-timeout", type=int, default=25,
                    help="超池探针等多久就判定「挂住」（默认 25 s）")
    ap.add_argument("--pool", type=int, default=None, help="覆盖 profile 的 max_total_tokens")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    profiles = embedding_profiles()
    if not profiles:
        print("没有找到 kind: embedding 的 profile（model-deploy/models/*.yaml）")
        return EXIT_NO_DATA
    prof = profiles[0]
    name = args.model or prof["name"]
    dim = args.dim or prof["dim"]
    pool = args.pool or prof.get("pool")
    if not dim:
        print(f"profile {prof['id']} 没声明 model.embedding_dim，且没给 --dim —— 无法判定维度")
        return EXIT_NO_DATA

    direct_url = args.direct_url or f"http://127.0.0.1:{prof['port']}"
    proxy_url = args.proxy_url or f"http://127.0.0.1:{proxy_port()}"
    key = proxy_key()

    if not args.as_json:
        print(f"嵌入冒烟：{name}（{dim} 维）")
        print(f"  直连 {direct_url}   代理 {proxy_url}")
        print(f"  文本随机后缀 {NONCE}（防前缀缓存：重复文本测出来的是缓存速度）")
        if pool:
            print(f"  KV 池上限 {pool} token —— 这也是**单请求硬上限**"
                  f"（超过它会一直排队，不报 400）")

    layers, nolayer = [], []
    direct_up = False
    if not args.proxy_only:
        status, _ = http_json(f"{direct_url}/v1/models", timeout=10)
        direct_up = status == 200
        (layers if direct_up else nolayer).append(
            ("直连 9075", direct_url, None, None))
    if not args.direct_only:
        status, body = http_json(f"{proxy_url}/v1/models", timeout=10, api_key=key)
        (layers if status == 200 else nolayer).append(
            ("代理 15721", proxy_url, key, name))

    for label, url, _key, _alias in nolayer:
        if not args.as_json:
            print(f"\n  ── {label}  ({url}) ──\n    · 没在跑（跳过）")

    # sidecar 是**独立单元**：没启动时 15721 那条路由必然连不上后端。
    # 那是「没启动」，不是「坏了」—— 所以默认按直连层当门槛，报 NO-DATA，
    # 绝不因为「代理还能连、只是后端不通」就判 FAIL。
    if not args.proxy_only and not direct_up:
        if args.as_json:
            print(json.dumps({"verdict": "NO-DATA",
                              "reason": "9075 没在跑（独立 sidecar 未启动）",
                              "checked": [], "skipped": [l for l, _, _, _ in nolayer]},
                             ensure_ascii=False))
        else:
            print("\nNO-DATA：嵌入 sidecar（:9075）没在跑 —— 不下结论。")
            print("  它是独立单元，主链起来也不会自动带它：qwen3_embed start")
            print("  （前提：主链 :9070 已在跑；不需要时 qwen3_embed stop 可释放约 19 GiB）")
        return EXIT_NO_DATA

    if not layers:
        if args.as_json:
            print(json.dumps({"verdict": "NO-DATA", "reason": "没有一层在跑",
                              "checked": [], "skipped": [l for l, _, _, _ in nolayer]},
                             ensure_ascii=False))
        else:
            print("\nNO-DATA：9075 和 15721 都没有响应 —— 不下结论。")
            print("  起主链：sglang_coder390_mixed start；再起嵌入：qwen3_embed start")
        return EXIT_NO_DATA

    all_checks, stats = [], []
    for label, url, api_key, alias in layers:
        c, st = check_layer(label, url, name, dim, api_key=api_key,
                            expect_alias=alias, concurrency=args.concurrency,
                            timeout=args.timeout, verbose=not args.as_json,
                            pool=pool, long_frac=args.long_frac,
                            probe_ceiling=args.probe_ceiling,
                            ceiling_timeout=args.ceiling_timeout)
        all_checks += [dict(layer=label, **r) for r in c.results]
        stats.append(st)

    ok = all(s["ok"] for s in stats)
    if args.as_json:
        print(json.dumps({"verdict": "PASS" if ok else "FAIL",
                          "model": name, "dim": dim, "layers": stats,
                          "checks": all_checks}, ensure_ascii=False, indent=2))
    else:
        print("\n" + "=" * 60)
        if ok:
            print(f"PASS —— {name} 在 {len(stats)} 个入口上都真在嵌入")
            for s in stats:
                bits = [f"{s.get('dim')} 维", f"单请求 {s.get('ms_single')} ms"]
                if s.get("separation"):
                    bits.append("同义/相关/无关 %.2f/%.2f/%.2f" % (
                        s["separation"]["synonym"], s["separation"]["related"],
                        s["separation"]["unrelated"]))
                if s.get("retrieval_hits") is not None:
                    bits.append(f"检索 top-1 {s['retrieval_hits']}/{len(RETRIEVAL)}")
                if s.get("tok_s"):
                    bits.append(f"{s['tok_s']} tok/s（并发）")
                print(f"  · {s['layer']}： " + "，".join(bits))
        else:
            print("FAIL：")
            for r in all_checks:
                if not r["ok"]:
                    print(f"  ✗ [{r['layer']}] {r['check']} —— {r['detail']}")
    return EXIT_PASS if ok else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
