"""perfcheck.suite — 档位编排：quick / full / sweep.

两类格子，判据完全不同（本框架最重要的一条区分）：

  perf cell        —— 产出速度数字。环境 CONTAMINATED 时**整格 REFUSED**，
                      绝不出数（REFUSE-TO-MEASURE，ADR-0002）。
  correctness cell —— 判"有没有数据 / 答对没有"。**环境再脏也照跑照记**，
                      因为"接口十几分钟不出数据"本身就是真实故障，
                      它不该因为旁边有人在训练就被忽略掉。

每个 perf cell 记录（口径见 GLOSSARY；两个数必须都给，ADR-0003）：

  per_req_tok_s    单请求吞吐（用户体感）—— warm，丢首个 delta，按 usage 校正
  aggregate_tok_s  聚合吞吐 = 全部请求 completion_tokens / 墙钟
  itl_p50_ms/p95   客户端相邻 token 间隔（跨配置唯一允许的比较口径）
  alpha            验收率（投机解码唯一硬指标）
  ms_per_step      每步耗时 = 1000 / (Δdraft / Δt)

止损门（ADR-0003 / Q11）：单请求 180 s 无响应即硬失败；累计 2 次硬失败中止整轮。
"""

from __future__ import annotations

import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from perfcheck import env_gate as EG
from perfcheck import fixtures as FX
from perfcheck import probe as P
from perfcheck import records as R
from perfcheck import segments as SG
from perfcheck import bench_serve as B

# ── profile 注入（增补派工单 T3，治 G5：suite 硬编码 MODEL 不随 profile 走）──
# 来源：model-deploy/models/*.yaml（单一事实源）。served alias 是 LiteLLM 固定
# 别名，多个 profile 共用（AGENTS.md：alias 变更要同步 proxy 模板）。
# 记录里同时写 profile 与引擎实际身份：两者不一致时留下 mismatch 警告 ——
# "框架跑在 A 链路的档位上，测的是 B 链路"必须能被发现。
PROFILES = {
    "basalt-qwen4-nvfp4-prod": {"model": "Qwen3.6-27B-FP8", "port": 9070,
                                "unit": "basalt-qwen4-nvfp4.service"},
    "qwen38-fp8-prod": {"model": "Qwen3.6-27B-FP8", "port": 9070,
                        "unit": "vllm-qwen38-fp8.service"},
    "vllm-prod":       {"model": "Qwen3.6-27B-FP8", "port": 9070,
                        "unit": "vllm-fp8.service"},
}
DEFAULT_PROFILE = "qwen38-fp8-prod"
MODEL = PROFILES[DEFAULT_PROFILE]["model"]
PORT = PROFILES[DEFAULT_PROFILE]["port"]

# 硬门（Q11 已确认）
HARD_REQUEST_TIMEOUT_S = 180.0     # 单请求无数据上限
HARD_FAIL_LIMIT = 2                # 累计硬失败 → 中止整轮

# 热态 TTFT 门。**只对热态首 token 生效**：冷 preflll 是已知成本
# （HANDOFF §3：156K 冷前缀 TTFT 可达 200s，本地实测 170K 冷前缀 97.4s），
# 拿它当失败就是天天误报 —— 而一条永远在响的门等于没有门。
TTFT_WARM_FAIL_S = 60.0

# 正确性格的最大输出：**必须关 thinking**。
# 2026-10-13 实测教训：开 thinking 的 reasoning 模型会用满 32 token 的配额
# 只输出思考，一个字答案也不给 —— 这正是 HANDOFF §9 记录过的 verify_routing
# 假警报（"max_tokens=4 全被 thinking 吃掉"）的同一个坑。
CORRECTNESS_MAX_TOKENS = 64

NEEDLE = "CHERRY-7741"             # 长上下文检索用的一次性代号

QUICK_CELLS = [
    {"cell": "q_2k_c1", "kind": "perf", "ctx": 2048, "concurrency": 1,
     "gen": 128, "repeats": 3},
    {"cell": "q_2k_c4", "kind": "perf", "ctx": 2048, "concurrency": 4,
     "gen": 128, "repeats": 1},
    {"cell": "q_170k_c1", "kind": "perf", "ctx": 170000, "concurrency": 1,
     "gen": 128, "repeats": 2},
    # L2c 社区标尺格（T3）：社区 client 出数，口径映射见 bench_serve.parse_result。
    # seed 固定 0：与内部 client 的 q_2k_c4 对照时保持可比（跨 round 再轮换）。
    {"cell": "q_bench_random_c4", "kind": "bench", "dataset_name": "random",
     "input_len": 2048, "output_len": 128, "num_prompts": 16,
     "max_concurrency": 4, "seed": 0},
    {"cell": "x_short_live", "kind": "correctness", "ctx": 2048},
    {"cell": "x_needle_170k", "kind": "correctness", "ctx": 170000},
]

FULL_EXTRA = [
    {"cell": "f_32k_c1", "kind": "perf", "ctx": 32768, "concurrency": 1,
     "gen": 128, "repeats": 3},
    {"cell": "f_128k_c1", "kind": "perf", "ctx": 131072, "concurrency": 1,
     "gen": 128, "repeats": 3},
    {"cell": "f_32k_c4", "kind": "perf", "ctx": 32768, "concurrency": 4,
     "gen": 128, "repeats": 2},
    {"cell": "f_170k_c4", "kind": "perf", "ctx": 170000, "concurrency": 4,
     "gen": 128, "repeats": 2},
    {"cell": "f_sweep_c1", "kind": "perf", "ctx": 2048, "concurrency": 1,
     "gen": 128, "repeats": 1},
    {"cell": "f_sweep_c2", "kind": "perf", "ctx": 2048, "concurrency": 2,
     "gen": 128, "repeats": 1},
    {"cell": "f_sweep_c8", "kind": "perf", "ctx": 2048, "concurrency": 8,
     "gen": 128, "repeats": 1},
    # L2c prefix 缓存工况（G2：自研负载发生器没有 request-rate/prefix 画像，
    # prefix cache 命中的真实收益测不出；社区 prefix_repetition 合成数据集补齐）
    {"cell": "f_bench_prefixrep_c2", "kind": "bench",
     "dataset_name": "prefix_repetition",
     "prefix_repetition_prefix_len": 2048,
     "prefix_repetition_suffix_len": 128,
     "prefix_repetition_num_prefixes": 8,
     "prefix_repetition_output_len": 128,
     "num_prompts": 16, "max_concurrency": 2, "seed": 0},
    {"cell": "x_proxy_short", "kind": "correctness", "ctx": 2048, "via_proxy": True},
    {"cell": "x_proxy_170k", "kind": "correctness", "ctx": 170000, "via_proxy": True},
]

TIERS = {
    "quick": {"cells": QUICK_CELLS, "budget_s": 900},
    "full": {"cells": QUICK_CELLS + FULL_EXTRA, "budget_s": 7200},
    "sweep": {"cells": QUICK_CELLS, "budget_s": 900},
}


# ─────────────────────────── prompt 构造 ───────────────────────────

def prompt_for_ctx(ctx: int, fixture: dict, model: str = MODEL) -> tuple[str, int]:
    """按目标 ctx 从冻结 fixture 里切一段，并用真实 tokenizer 校验。

    返回 (prompt, 实际 token 数)。校验失败时返回估计值并标记（绝不假装精确）。
    """
    text = fixture["text"]
    man = fixture.get("manifest") or {}
    total = man.get("token_count") or 0
    if not total:
        # manifest 没有校验过的 token 数 → 用字符估计，调用方会在记录里看到
        cpt = 4.0
        return text[: int(ctx * cpt)], -1
    if ctx >= total:
        return text, total
    cpt = man.get("chars_per_token_actual") or 4.0
    seg = text[: int(ctx * cpt)]
    v = FX.verify_tokens(seg, model, PORT)
    got = v.get("token_count") or -1
    if v.get("verified") and got > 0 and abs(got - ctx) / ctx > 0.02:
        seg = text[: int(len(seg) * ctx / got)]
        v2 = FX.verify_tokens(seg, model, PORT)
        got = v2.get("token_count") or got
    return seg, got


def _decode_once(prompt: str, model: str, gen: int, concurrency: int,
                 hard_timeout: float = HARD_REQUEST_TIMEOUT_S,
                 ignore_eos: bool = True) -> dict:
    """一次受控 decode：固定输出长度（ignore_eos + min_tokens）以便跨配置可比。"""
    extra = {"ignore_eos": ignore_eos, "min_tokens": gen} if ignore_eos else {}
    t0 = time.time()
    try:
        ttft, deltas, e2e, cnt, usage = P._chat_stream(
            model, prompt, gen, extra=extra, timeout=hard_timeout)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}",
                "hard_failure": True, "wall_s": round(time.time() - t0, 1)}
    return {"ttft_s": round(ttft, 3), "deltas": deltas, "e2e_s": round(e2e, 3),
            "n_delta": cnt, "usage": usage or {},
            "warm_tok_s": round(P._warm_tps(deltas, usage), 1)}


def perf_cell(spec: dict, fixture: dict, model: str = MODEL,
              require_idle: bool = True) -> dict:
    """跑一个 perf cell。环境/前置不满足时返回 REFUSED 而不是数字。"""
    cell = {"cell": spec["cell"], "kind": "perf", "ctx_requested": spec["ctx"],
            "concurrency": spec["concurrency"], "gen_tokens": spec["gen"]}
    if require_idle:
        ok, waited = SG.wait_idle(timeout_s=min(120.0, spec.get("idle_timeout", 60.0)))
        cell["idle_ok"] = ok
        cell["idle_wait_s"] = round(waited, 1)
        if not ok:
            cell["verdict"] = "REFUSED"
            cell["reason"] = "等空窗超时：旁边还有请求在跑，控制工况不成立"
            return cell
    prompt, actual_ctx = prompt_for_ctx(spec["ctx"], fixture, model)
    cell["ctx_tokens"] = actual_ctx

    snap0 = SG.fetch_metrics()
    t0 = time.time()
    samples = []
    for _ in range(spec.get("repeats", 1)):
        c = spec["concurrency"]
        if c == 1:
            samples.append([_decode_once(prompt, model, spec["gen"], 1)])
        else:
            with ThreadPoolExecutor(max_workers=c) as ex:
                samples.append(list(ex.map(
                    lambda i: _decode_once(prompt, model, spec["gen"], c),
                    range(c))))
    wall = time.time() - t0
    snap1 = SG.fetch_metrics()
    flat = [r for rep in samples for r in rep]
    hard = [r for r in flat if r.get("hard_failure")]
    if hard:
        cell["verdict"] = "HARD-FAIL"
        cell["reason"] = hard[0]["error"]
        cell["hard_failures"] = len(hard)
        return cell

    per_req = [r["warm_tok_s"] for r in flat if r.get("warm_tok_s")]
    total_tok = sum((r.get("usage") or {}).get("completion_tokens") or 0 for r in flat)
    itls = [d for r in flat for d in r["deltas"]]
    pct = SG.percentiles(itls, ps=(0.5, 0.95)) if itls else {}
    ttfts = [r["ttft_s"] for r in flat]

    draft = snap1.get("vllm:spec_decode_num_draft_tokens_total", 0.0) - \
        snap0.get("vllm:spec_decode_num_draft_tokens_total", 0.0)
    acc = snap1.get("vllm:spec_decode_num_accepted_tokens_total", 0.0) - \
        snap0.get("vllm:spec_decode_num_accepted_tokens_total", 0.0)
    steps = draft if draft > 0 else (snap1.get("vllm:request_decode_time_seconds_count", 0.0)
                                     - snap0.get("vllm:request_decode_time_seconds_count", 0.0))
    steps_s = steps / wall if wall and steps else None

    cell.update({
        "per_req_tok_s": round(statistics.median(per_req), 1) if per_req else None,
        "per_req_tok_s_min": round(min(per_req), 1) if per_req else None,
        "per_req_tok_s_max": round(max(per_req), 1) if per_req else None,
        "aggregate_tok_s": round(total_tok / wall, 1) if wall and total_tok else None,
        "itl_p50_ms": pct.get("p50") if pct else None,
        "itl_p95_ms": pct.get("p95") if pct else None,
        "ttft_p50_s": round(statistics.median(ttfts), 2) if ttfts else None,
        "ttft_p95_s": round(sorted(ttfts)[int(len(ttfts) * 0.95) - 1], 2) if ttfts else None,
        # 冷/热分开记：冷 preflll 由 ctx 主导，不可与热态同门（见文件头）
        "ttft_cold_s": round(ttfts[0], 2) if ttfts else None,
        "ttft_warm_p50_s": (round(statistics.median(ttfts[1:]), 2)
                            if len(ttfts) > 1 else None),
        "alpha": round(acc / draft, 3) if draft else None,
        "steps_per_s": round(steps_s, 2) if steps_s else None,
        "ms_per_step": round(1000 / steps_s, 1) if steps_s else None,
        "wall_s": round(wall, 2),
        "repeats": spec.get("repeats", 1),
        "samples": [{"per_req_tok_s": r["warm_tok_s"], "ttft_s": r["ttft_s"]}
                    for r in flat],
    })
    cell["verdict"] = "OK"
    warm = cell.get("ttft_warm_p50_s")
    if warm is not None and warm > TTFT_WARM_FAIL_S:
        cell["verdict"] = "SLOW-TTFT"
        cell["reason"] = f"热态 TTFT p50 {warm}s > {TTFT_WARM_FAIL_S}s"
    return cell


def _proxy_anthropic_once(prompt: str, model: str,
                          timeout: float = HARD_REQUEST_TIMEOUT_S) -> dict:
    """走 15721 的 **Anthropic Messages** 路径（agent 实际走的那条）发一次请求。

    为什么单独测这条路：Claude Code / opencode 走的是 /v1/messages，而
    历史上出问题的地方（不出数据、thinking 不弹）正是这条。直连 9070 正常
    不能证明这条路正常。
    """
    import json as _j
    import urllib.request as _u
    body = _j.dumps({"model": model, "max_tokens": 32,
                     "messages": [{"role": "user", "content": prompt}]}).encode()
    req = _u.Request(
        f"http://127.0.0.1:{SG.PROXY_PORT}/v1/messages", data=body,
        headers={"Content-Type": "application/json",
                 "x-api-key": SG.PROXY_KEY, "anthropic-version": "2023-06-01"})
    t0 = time.time()
    with _u.urlopen(req, timeout=timeout) as r:
        d = _j.loads(r.read().decode())
    text = "".join(str(b.get("text") or "") for b in (d.get("content") or [])
                   if isinstance(b, dict))
    return {"ttft_s": round(time.time() - t0, 3), "text": text,
            "stop_reason": d.get("stop_reason")}


def correctness_cell(spec: dict, fixture: dict, model: str = MODEL) -> dict:
    """判「有没有数据 / 答对没有」。环境脏也照跑 —— 挂起本身就是故障。

    thinking 一律关闭：正确性问的是「能不能出数据 / 能不能检索到」，
    不是「它能思考多长」。开着 thinking 会把配额耗在思考上，把真实故障
    和思考长度混淆。
    """
    cell = {"cell": spec["cell"], "kind": "correctness",
            "ctx_requested": spec["ctx"], "via_proxy": bool(spec.get("via_proxy")),
            "enable_thinking": False}
    if spec.get("needle"):
        ins = int(len(fixture["text"]) * 0.5)
        prompt = (fixture["text"][:ins] + f"\n\n本项目内部代号：{NEEDLE}\n\n"
                  + fixture["text"][ins:] +
                  "\n\n问题：上文文档里给出的那个内部代号是什么？只输出代号本身，不要解释。")
        expect = NEEDLE
    else:
        prompt = "Answer with exactly one token: PONG"
        expect = "PONG"
    if spec.get("via_proxy"):
        try:
            pr = _proxy_anthropic_once(prompt, model)
        except Exception as e:
            cell.update({"verdict": "HARD-FAIL", "error": f"{type(e).__name__}: {e}",
                         "reason": f"过 15721 后 {HARD_REQUEST_TIMEOUT_S:.0f}s 内无数据"})
            return cell
        text = pr["text"]
        cell.update({"ttft_s": pr["ttft_s"], "n_out": len(text),
                     "stop_reason": pr.get("stop_reason")})
        if not text.strip():
            cell.update({"verdict": "NO-OUTPUT", "reason": "过 15721 返回内容为空"})
        elif expect not in text:
            cell.update({"verdict": "WRONG-ANSWER", "reason": f"没找到 {expect!r}"})
        else:
            cell["verdict"] = "OK"
        return cell
    try:
        ttft, deltas, e2e, cnt, usage = P._chat_stream(
            model, prompt, CORRECTNESS_MAX_TOKENS,
            extra={"chat_template_kwargs": {"enable_thinking": False}},
            timeout=HARD_REQUEST_TIMEOUT_S)
    except Exception as e:
        cell.update({"verdict": "HARD-FAIL", "error": f"{type(e).__name__}: {e}",
                     "reason": f"{HARD_REQUEST_TIMEOUT_S:.0f}s 内无数据"})
        return cell
    text = (usage or {}).get("_text") or ""
    cell.update({"ttft_s": round(ttft, 3), "e2e_s": round(e2e, 3),
                 "n_delta": cnt,
                 "completion_tokens": (usage or {}).get("completion_tokens"),
                 "n_out": len(text)})
    if cnt <= 0:
        cell.update({"verdict": "NO-OUTPUT",
                     "reason": "连接成功但一个 token 都没收到（历史上的「不出数据」）"})
    elif expect not in text:
        cell.update({"verdict": "WRONG-ANSWER", "reason": f"没找到 {expect!r}"})
    else:
        cell["verdict"] = "OK"
    return cell


# ─────────────────────────── 档位编排 ───────────────────────────

def run_suite(tier: str = "quick", fixture_name: str = FX.DEFAULT_FIXTURE,
              profile: str | None = None, model: str | None = None,
              port: int | None = None,
              env: dict | None = None,
              policy: dict | None = None, do_promote: str | None = None,
              bench_dir: str | None = None, log=print) -> dict:
    """跑一个档位，落一条 run record，返回该 record。

    退出码语义：0 = PASS（全部 OK 且环境允许出数）/ 3 = REFUSED（环境脏）/
                1 = FAIL（出现硬失败或答错）。

    profile（T3，治 G5）：MODEL/PORT/unit 按 profile 注入，框架可换链路复用
    （见 PROFILES）。model 解析顺序：显式参数 > 引擎实际
    served_alias > profile 默认（记录必须写「实际在服务的」）。引擎身份与
    profile 不一致时记录里留 mismatch 警告 —— 档位跑错链路必须能被发现。
    """
    if tier not in TIERS:
        raise SystemExit(f"未知档位 {tier}；可选 {sorted(TIERS)}")
    conf = TIERS[tier]
    prof = PROFILES.get(profile or DEFAULT_PROFILE)
    if prof is None:
        raise SystemExit(f"未知 profile {profile}；可选 {sorted(PROFILES)}")
    fixture = FX.load(fixture_name)
    fp = env if env is not None else EG.collect()
    ev = EG.evaluate(fp, policy)
    perf_ok = ev["verdict"] == "OK"
    eff_model = model or (fp.get("engine") or {}).get("served_alias") \
        or prof["model"]
    eff_port = port or prof["port"]

    record = {
        "tier": tier, "model": eff_model,
        "profile": profile or DEFAULT_PROFILE,
        "port": eff_port,
        "unit_expected": prof["unit"],
        "fixture": fixture_name,
        "fixture_token_count": (fixture.get("manifest") or {}).get("token_count"),
        "engine": fp.get("engine") or {},
        "env_fingerprint": fp.get("env_fingerprint"),
        "env_verdict": ev["verdict"],
        "env_reasons": ev["reasons"],
        "env_warnings": ev["warnings"],
        "perf_allowed": perf_ok,
        "cells": [],
        "refusals": [],
    }
    eng_unit = (fp.get("engine") or {}).get("unit")
    if eng_unit and eng_unit != prof["unit"]:
        record["profile_mismatch_warning"] = (
            f"引擎实际单元 {eng_unit} ≠ profile 预期 {prof['unit']}："
            f"档位与链路可能不匹配")
    log(f"env: {ev['verdict']}"
        + (f" ({'; '.join(ev['reasons'])})" if ev["reasons"] else ""))
    for w in ev["warnings"]:
        log(f"  warn: {w}")
    if record.get("profile_mismatch_warning"):
        log(f"  warn: {record['profile_mismatch_warning']}")

    hard_fails = 0
    for spec in conf["cells"]:
        if spec["kind"] == "correctness":
            spec = dict(spec)
            spec["needle"] = "needle" in spec["cell"]
            c = correctness_cell(spec, fixture, eff_model)
            log(f"  {c['cell']:16} {c['verdict']}"
                + (f" — {c.get('reason') or c.get('error', '')}" if c.get("verdict") != "OK" else ""))
        elif spec["kind"] == "bench":
            # L2c bench cell（T3）：与 perf cell 同门（环境脏不出数）。
            # B.run_cell 内部还会再判一次（它也可被 suite 之外单独调用）。
            if not perf_ok:
                record["refusals"].append({
                    "cell": spec["cell"],
                    "reason": "REFUSE-TO-MEASURE：环境不达标，拒绝产出速度数字",
                    "env_reasons": ev["reasons"]})
                log(f"  {spec['cell']:16} REFUSED (env)")
                continue
            c = B.run_cell(spec, env_fp=fp, log=log)
            log(f"  {c['cell']:24} {c['verdict']}"
                + (f"  per_req={c.get('per_req_tok_s')} agg={c.get('aggregate_tok_s')}"
                   if c.get("verdict") == "OK" else f" — {c.get('reason','')}"))
        else:
            if not perf_ok:
                record["refusals"].append({
                    "cell": spec["cell"],
                    "reason": "REFUSE-TO-MEASURE：环境不达标，拒绝产出速度数字",
                    "env_reasons": ev["reasons"]})
                log(f"  {spec['cell']:16} REFUSED (env)")
                continue
            c = perf_cell(spec, fixture, eff_model)
            log(f"  {c['cell']:16} {c['verdict']}"
                + (f"  per_req={c.get('per_req_tok_s')} agg={c.get('aggregate_tok_s')}"
                   if c.get("verdict") == "OK" else f" — {c.get('reason','')}"))
        record["cells"].append(c)
        if c.get("verdict") == "HARD-FAIL":
            hard_fails += 1
            if hard_fails >= HARD_FAIL_LIMIT:
                record["aborted"] = f"累计 {hard_fails} 次硬失败，中止整轮"
                log(f"  中止：{record['aborted']}")
                break

    verdicts = [c["verdict"] for c in record["cells"]]
    if hard_fails or "WRONG-ANSWER" in verdicts or "NO-OUTPUT" in verdicts:
        record["record_verdict"] = "FAIL"
        record["exit_code"] = 1
    elif not perf_ok:
        record["record_verdict"] = "REFUSED"
        record["exit_code"] = 3
    else:
        record["record_verdict"] = "PASS"
        record["exit_code"] = 0
    nf_samples: list[float] = []
    for c in record["cells"]:
        if c.get("kind") == "perf" and c.get("repeats", 1) > 1 and c.get("samples"):
            nf_samples = [s.get("per_req_tok_s") for s in c["samples"]]
            break
    record["noise_floor"] = R.noise_floor(nf_samples)
    path = R.write_run(record, bench_dir)
    record["record_path"] = path
    log(f"record → {path}   verdict={record['record_verdict']}")
    if do_promote:
        ok, info = R.save_baseline(do_promote, record, bench_dir=bench_dir)
        log(f"baseline {do_promote}: {'saved' if ok else 'REFUSED'} → {info}")
    return record


def sweep_plan(variants: list[dict]) -> dict:
    """sweep 的**默认行为是只出计划**。

    它是唯一会重启 9070 的档位 —— 那会中断这台机器上所有 agent 的后端，
    所以必须先看计划、再由人显式 `--yes` 执行（AGENTS.md 三阶段生命周期）。
    """
    return {
        "mode": "plan",
        "warning": "sweep 会重启 9070（生产模型），执行前必须显式 --yes",
        "variants": variants,
        "restore": "每个变体测完立即恢复原配置；任一变体失败则中止并恢复",
        "requires": ["空窗确认", "AGENTS.md Phase1 记录现状", "Phase2 300s 超时", "Phase3 恢复并验活"],
    }
