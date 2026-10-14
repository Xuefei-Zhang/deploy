#!/usr/bin/env python3
"""perfcheck CLI — 性能校验框架入口.

用法（默认针对生产 Qwen3.8-27B-FP8 @ 9070）：

  python3 -m perfcheck assets           # L0 扫描硬件+模型事实
  python3 -m perfcheck theory           # L1 roofline 理论上限
  python3 -m perfcheck probe            # L2 微基准（solo/冷prefill/并发）
  python3 -m perfcheck segments         # L2b 断点分段：queue/prefill/decode 逐段速度+效率
  python3 -m perfcheck segments --via-proxy   # 追加：直连 vs 过 LiteLLM(15721) 开销分解
  python3 -m perfcheck segments --sweep 1,2,4,8 # 分段随并发的移动
  python3 -m perfcheck segments --csv 2026-10-12 # 历史 CSV 分段构成
  python3 -m perfcheck gemm             # L2 GPU FP8 GEMM 实测标定（需 ~1.5GB 空显存）
  python3 -m perfcheck spec             # L1b 投机解码经济学：MTP/EAGLE/ngram 净收益表
  python3 -m perfcheck methods          # 加速手段目录：谁需要下载、谁零下载
  python3 -m perfcheck alpha --window 60 # 实测验收率 α（投机解码是否值得留的唯一硬指标）
  python3 -m perfcheck telemetry        # L3 当前生产遥测快照
  python3 -m perfcheck day 2026-10-11   # L3 指定日期负载画像
  python3 -m perfcheck report           # 全层 → reports/perfcheck/<ts>.md
  python3 -m perfcheck ab-baseline      # 存 A/B 基线（改动前跑）
  python3 -m perfcheck ab-compare       # 与基线对比裁决（改动后跑）

标准档位（V0，推荐日常只用这三条）：

  python3 -m perfcheck env              # 环境指纹 + REFUSE-TO-MEASURE 门（exit 3 = 拒不出数）
  python3 -m perfcheck bench-serve --preset random_c1   # L2c 社区标尺（vllm bench serve）
  python3 -m perfcheck export-dataset                  # T2: fixture → custom JSONL
  python3 -m perfcheck suite quick      # ~10 min：2K solo/4并发 + 170K 长上下文 + 正确性
  python3 -m perfcheck suite full       # 1-2 h：全矩阵 + 并发扫描 + 过 proxy 的 agent 路径
  python3 -m perfcheck suite sweep      # 换配置扫描（默认只出计划；执行需 --yes，会重启 9070）
  python3 -m perfcheck baseline --promote <name>   # 把最近一次运行提升为不可变基线
  python3 -m perfcheck baseline --list             # 列出已有基线
  python3 -m perfcheck compare                     # 最近一次运行 vs 基线（含 STALE-BASELINE 判定）

只读安全：除 gemm 会在 GPU 上跑一个小矩阵乘（不碰 vLLM 进程），
所有命令都是"发小请求/读计数器/读文件"，不需要停模型。
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from perfcheck import assets as A
from perfcheck import theory as T
from perfcheck import probe as P
from perfcheck import telemetry as TL
from perfcheck import verdict as V
from perfcheck import segments as SG
from perfcheck import spec as SP
from perfcheck import env_gate as EG
from perfcheck import records as RC
from perfcheck import suite as SU
from perfcheck import fixtures as FX
from perfcheck import bench_serve as BS
from perfcheck import export_datasets as EX

MODEL_PATH = os.path.expanduser("~/models/Qwen3.8-27B-FP8")
MODEL_NAME = "Qwen3.6-27B-FP8"
REPORTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                       "reports", "perfcheck")
AB_STATE = os.path.join(REPORTS, "ab-baseline.json")
GEMM_CALIB = os.path.join(REPORTS, "gemm-calib.json")

# 部署参数（与 model-deploy/models/vllm-prod.yaml 对齐；报告里会标注来源）
KV_DTYPE = "fp8"          # --kv-cache-dtype fp8
ACTIVE_WEIGHT_GIB = 27.44  # language-only FP8（visual 0.86 GiB 不参与文本 decode）


def _load_compute() -> tuple[float, str]:
    """有效算力：GEMM 实测校准 > 型号标称 > 0（0 = 不给 prefill 算力上限）."""
    if os.path.exists(GEMM_CALIB):
        c = json.load(open(GEMM_CALIB))
        if c.get("best_bf16_tflops"):
            return c["best_bf16_tflops"] * 2, f"measured-bf16({c['best_bf16_tflops']}×2, {c.get('ts','?')})"
    return 0.0, "none"


def build_inputs() -> tuple[A.Hardware, A.ModelAsset, T.RooflineInputs, dict]:
    hw = A.scan_hardware()
    mo = A.scan_model(MODEL_PATH, served_name=MODEL_NAME)
    mo.kv_dtype = KV_DTYPE
    # 按 kv_dtype 重算 KV 字节（scan_model 里 default auto）
    import json as _j
    tc = _j.load(open(os.path.join(MODEL_PATH, "config.json"))).get("text_config", {})
    mo.kv_bytes_per_token_per_full_layer = A._kv_bytes_per_token_per_full_layer(tc, KV_DTYPE)
    # 逐层参数量（实测）→ 精确 FLOPs
    lp = A.scan_layer_params(MODEL_PATH)
    arch = T.Arch(
        n_layers=mo.layers,
        n_full_attn=mo.layer_types.get("full_attention", 0),
        mlp_params=lp["mlp"],
        full_attn_params=lp["full_attn"],
        lin_attn_params=lp["lin_attn"],
    )
    compute_tflops, compute_src = _load_compute()
    if not compute_tflops:
        compute_tflops = hw.fp8_tflops
        compute_src = hw.fp8_tflops_source
    hw.fp8_tflops, hw.fp8_tflops_source = compute_tflops, compute_src
    inp = T.RooflineInputs(
        mem_bw_gbs=hw.memory_bandwidth_gbs,
        weight_gib=ACTIVE_WEIGHT_GIB,
        kv_bytes_per_token=mo.kv_bytes_per_token(),
        flops_per_token=T.flops_per_token_arch(arch),
        compute_tflops=compute_tflops,
    )
    return hw, mo, inp, lp


def cmd_assets(_):
    hw, mo, inp, lp = build_inputs()
    d = A.dump(hw, mo)
    d["layer_params"] = lp
    print(json.dumps(d, ensure_ascii=False, indent=1))


def cmd_theory(_):
    hw, mo, inp, lp = build_inputs()
    out = {
        "inputs": {
            "bandwidth_gbs": inp.mem_bw_gbs,
            "active_weight_gib": inp.weight_gib,
            "kv_bytes_per_token": round(inp.kv_bytes_per_token, 1),
            "kv_dtype": KV_DTYPE,
            "full_attn_layers": mo.layer_types.get("full_attention"),
            "linear_attn_layers": mo.layer_types.get("linear_attention"),
            "flops_per_token": round(inp.flops_per_token / 1e9, 2),  # GFLOP
            "flops_note": "实测逐层参数量 ×2（2×P 规则），linear 层按 GDN 投影计",
            "compute_tflops": round(inp.compute_tflops, 0),
            "compute_source": hw.fp8_tflops_source,
            "note": "linear 层 SSM 状态固定大小，不计入逐 token KV 读取",
        },
        "decode_solo": {},
        "decode_batch4": {},
    }
    for ctx in (2048, 8192, 32768, 131072):
        out["decode_solo"][f"ctx{ctx}"] = {
            "bytes_per_token_gib": round(T.decode_bytes_per_token(inp.weight_gib, ctx, inp.kv_bytes_per_token) / 2**30, 3),
            "tok_s": round(T.decode_solo_toks(inp, ctx), 1),
        }
    for ctx in (2048, 8192):
        out["decode_batch4"][f"ctx{ctx}"] = {
            "aggregate_toks": round(T.decode_batch_agg_toks(inp, 4, ctx), 1),
            "per_req_toks": round(T.decode_per_req_at_batch(inp, 4, ctx), 1),
        }
    out["prefill"] = {
        "compute_ceiling_toks": round(T.prefill_toks(inp), 0),
        "caveats": [
            "上限 = 实测 GEMM 算力 ÷ 2×参数 FLOPs；不含 attention 的 O(ctx) 项"
            "（8K ctx 下约 +20% FLOPs，上限应再打折）",
            "实测锚（2026-10-13，segments 冷 prefill 探针）：solo 空窗 10 300 "
            "tok/s = 上限的 159% → 算力锚（2×BF16=320TFLOPS）偏保守，"
            "实际 FP8 算力 ≥500 TFLOPS；并发下 3 900-4 200 tok/s（59-64%）"
            "才是有效锚。<40% 才提示 kernel 级问题；batch 越大比值越高",
        ],
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))


def cmd_probe(args):
    res = P.run_all(MODEL_NAME, do_concurrent=not args.no_concurrent)
    print(json.dumps(res, ensure_ascii=False, indent=1))


def cmd_gemm(_):
    """GPU 空显存上跑 GEMM 微基准 → 实测有效 TFLOPS（不碰 vLLM 进程）.

    用 BF16 GEMM：torch 原生 float8 matmul 在 CUDA 上未实现（vLLM 内部走
    cutlass 才有 FP8 GEMM，外部脚本拿不到）。Blackwell 上 FP8 TC 峰值 ≈
    2× BF16，所以报告里同时给 BF16 实测与 FP8 推算（标注 2× 假设）。
    用途：作为 prefill（compute-bound）理论上限的"实测锚"，替代纸面标称。
    """
    code = r'''
import torch, time
torch.cuda.init()
free, _ = torch.cuda.mem_get_info()
assert free > 3 * 2**30, f"only {free/2**30:.1f} GiB free; need ~3 GiB"
def bench(dtype, n, iters=20):
    a = torch.randn(n, n, device="cuda", dtype=dtype)
    b = torch.randn(n, n, device="cuda", dtype=dtype)
    torch.matmul(a, b); torch.cuda.synchronize()
    t0 = time.time()
    for _ in range(iters):
        torch.matmul(a, b)
    torch.cuda.synchronize()
    dt = (time.time() - t0) / iters
    return 2 * n**3 / dt / 1e12
print("bf16:")
for n in (1024, 2048, 4096, 8192):
    print(n, round(bench(torch.bfloat16, n), 1))
'''
    import subprocess
    for py in (os.path.expanduser("~/deploy/vllm-prod/.venv/bin/python"), "python3"):
        r = subprocess.run([py, "-c", code], capture_output=True, text=True, timeout=300)
        if r.returncode == 0:
            print("GEMM 实测 TFLOPS (bf16, size → tflops):")
            print(r.stdout.strip())
            rows = [line.split() for line in r.stdout.strip().splitlines()
                    if line.split() and line.split()[0].isdigit()]
            if rows:
                best = max(float(x[1]) for x in rows)
                print(f"\nbest_bf16_tflops={best:.0f}")
                print(f"fp8_peak_infer(2×bf16)={best*2:.0f}  ← prefill 理论上限输入（标注 2× 假设）")
                os.makedirs(REPORTS, exist_ok=True)
                json.dump({"best_bf16_tflops": best, "ts": time.strftime("%Y-%m-%d %H:%M:%S")},
                          open(GEMM_CALIB, "w"))
                print(f"calibration saved → {GEMM_CALIB}（theory 现在会自动用它）")
            return
        if "mem_get_info" in r.stderr or "free" in r.stderr:
            print("GPU 空显存不足 3 GiB，跳过 GEMM 标定（vLLM 占着显存时正常）。")
            return
    print("GEMM 标定失败：", r.stderr[-500:])


def _roofline_dict(inp) -> dict:
    """segments 需要的 roofline 上界集合（来自 L1 theory 同一套输入）."""
    return {
        "decode_solo_tok_s": T.decode_solo_toks(inp, 2048),
        "decode_solo_long_ctx_tok_s": T.decode_solo_toks(inp, 8192),
        "prefill_tok_s": T.prefill_toks(inp),
        "decode_batch1_agg_tok_s": T.decode_batch_agg_toks(inp, 1, 2048),
        "decode_batch2_agg_tok_s": T.decode_batch_agg_toks(inp, 2, 2048),
        "decode_batch4_agg_tok_s": T.decode_batch_agg_toks(inp, 4, 2048),
        "decode_batch8_agg_tok_s": T.decode_batch_agg_toks(inp, 8, 2048),
    }


def cmd_segments(args):
    """L2b：queue/prefill/decode 逐段速度 + 效率（两个互补探针全景）.

    prefill 探针用随机 token id（精确冷前缀）；decode 探针用唯一自然文本
    （正常生成 + ITL 分位数）。--via-proxy 追加直连 vs 过 LiteLLM(15721)；
    --sweep K,... 并发扫描；--csv <date> 历史 CSV 分段构成。
    """
    hw, mo, inp, lp = build_inputs()
    roofline = _roofline_dict(inp)
    out = {"model": MODEL_NAME,
           "roofline": {k: round(v, 1) for k, v in roofline.items()}}

    if args.csv:
        out["csv_history"] = SG.csv_history(args.csv)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return

    out["segmented_prefill"] = SG.probe_prefill(
        MODEL_NAME, prompt_tokens=args.prompt_tokens,
        idle_wait=not args.no_idle_wait, roofline=roofline)
    out["segmented_decode"] = SG.probe_decode(
        MODEL_NAME, gen_tokens=args.gen_tokens,
        idle_wait=not args.no_idle_wait, roofline=roofline)

    if args.via_proxy:
        out["proxy_overhead"] = SG.proxy_overhead(
            MODEL_NAME, gen_tokens=args.gen_tokens, repeat=3, roofline=roofline)

    if args.sweep:
        ks = [int(x) for x in args.sweep.split(",") if x.strip()]
        out["sweep"] = [SG.concurrent_segmented(MODEL_NAME, k,
                                                gen_tokens=args.gen_tokens,
                                                roofline=roofline) for k in ks]
    print(json.dumps(out, ensure_ascii=False, indent=1))


def _measured_t0_ms(idle_timeout: float = 45.0, repeat: int = 3) -> tuple[float, str]:
    """solo decode 实测步长：等空窗 × repeat 次取中位.

    本机 solo 速度随时间在 ~40-51 tok/s 间波动（调度间隙/时钟），单次采样
    不可信；中位数 + 样本分布更诚实。拿不到就退回存档基线。
    """
    samples = []
    try:
        ok, _ = SG.wait_idle(idle_timeout)
        for _ in range(repeat):
            r = P.probe_solo(MODEL_NAME, n=100)
            if r.get("warm_tok_s"):
                samples.append(r["warm_tok_s"])
    except Exception:
        pass
    if samples:
        med = statistics.median(samples)
        return 1000.0 / med, (f"probe solo x{len(samples)} median {med} tok/s"
                              f" (spread {min(samples)}-{max(samples)}, idle_window={ok})")
    return 19.6, "fallback 19.6ms (51 tok/s, 2026-10-13 空窗实测存档)"


def cmd_spec(args):
    """L1b：投机解码经济学（MTP/EAGLE/ngram 净收益表 + MTP 诊断）."""
    hw, mo, inp, lp = build_inputs()
    t0_ms, t0_src = _measured_t0_ms()
    alpha = None
    if args.alpha is not None:
        alpha = args.alpha
    else:
        try:
            a = SP.measure_alpha(window_s=args.window)
            if a.get("alpha") is not None:
                alpha = a["alpha"]
        except Exception:
            pass
    table = SP.method_table(t0_ms, hw.memory_bandwidth_gbs, alpha,
                            mo.mtp_head_bytes_gib or 0.44)
    out = {
        "t0_ms": round(t0_ms, 2), "t0_source": t0_src,
        "bandwidth_gbs": hw.memory_bandwidth_gbs,
        "alpha_measured": alpha,
        "methods": table,
        "mtp_diagnosis": SP.mtp_diagnosis(t0_ms, mo.mtp_head_bytes_gib or 0.44,
                                          hw.memory_bandwidth_gbs, alpha),
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))


def cmd_methods(_):
    """加速手段目录：谁需要下载模型、谁零下载（源码事实）."""
    print(json.dumps(SP.METHODS, ensure_ascii=False, indent=1))


def cmd_alpha(args):
    """窗口差分 /metrics → 实测验收率 α（投机解码唯一硬指标）."""
    print(json.dumps(SP.measure_alpha(window_s=args.window), ensure_ascii=False, indent=1))


def cmd_telemetry(_):
    print(json.dumps(TL.snapshot(), ensure_ascii=False, indent=1))


def cmd_day(args):
    print(json.dumps(TL.day_summary(args.date), ensure_ascii=False, indent=1))


def cmd_ab_baseline(_):
    os.makedirs(REPORTS, exist_ok=True)
    snap = TL.snapshot()
    probes = P.run_all(MODEL_NAME, do_concurrent=True)
    state = {"saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "model": MODEL_NAME, "telemetry": snap, "probes": probes}
    json.dump(state, open(AB_STATE, "w"), ensure_ascii=False, indent=1)
    print(f"baseline saved → {AB_STATE}")
    print(json.dumps(probes, ensure_ascii=False, indent=1))


def cmd_ab_compare(_):
    if not os.path.exists(AB_STATE):
        print("no baseline; run `ab-baseline` first (before the change)")
        sys.exit(1)
    base = json.load(open(AB_STATE))
    now = P.run_all(MODEL_NAME, do_concurrent=True)
    cmps = {
        "solo_decode": V.ab_compare([{"warm_tok_s": base["probes"][0]["warm_tok_s"]}],
                                    [{"warm_tok_s": now[0]["warm_tok_s"]}], "warm_tok_s"),
        "solo_decode_long_ctx": V.ab_compare([{"warm_tok_s": base["probes"][1]["warm_tok_s"]}],
                                             [{"warm_tok_s": now[1]["warm_tok_s"]}], "warm_tok_s"),
        "cold_prefill": V.ab_compare([{"prefill_tok_s": base["probes"][2]["prefill_tok_s"]}],
                                     [{"prefill_tok_s": now[2]["prefill_tok_s"]}], "prefill_tok_s"),
        "concurrent_agg": V.ab_compare([{"aggregate_tok_s": base["probes"][3]["aggregate_tok_s"]}],
                                       [{"aggregate_tok_s": now[3]["aggregate_tok_s"]}], "aggregate_tok_s"),
        "telemetry": {"baseline_avg_ttft_s": base["telemetry"]["avg_ttft_s"],
                      "current_avg_ttft_s": TL.snapshot()["avg_ttft_s"],
                      "NOTE": "累计均值含历史流量，A/B 期间应看 probe 差分"},
    }
    out = {"baseline_at": base["saved_at"], "compare_at": time.strftime("%Y-%m-%dT%H:%M:%S"), **cmps}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    # 存档
    p = os.path.join(REPORTS, f"ab-{time.strftime('%Y%m%d-%H%M%S')}.json")
    json.dump(out, open(p, "w"), ensure_ascii=False, indent=1)
    print(f"saved → {p}")


def cmd_env(args):
    """环境指纹 + REFUSE-TO-MEASURE 门。exit 3 = 环境不达标，拒绝出数。"""
    fp = EG.collect(sample_s=args.sample)
    ev = EG.evaluate(fp)
    out = {"env": fp, "gate": ev}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    sys.exit(ev["exit_code"])


# ── L2c 社区标准 client 预设（增补提案 §5.2 数据集策略）──
BENCH_PRESETS = {
    # quick 冒烟：合成 random，2K in / 128 out
    "random_c1": {"dataset_name": "random", "input_len": 2048,
                  "output_len": 128, "num_prompts": 8, "max_concurrency": 1},
    "random_c4": {"dataset_name": "random", "input_len": 2048,
                  "output_len": 128, "num_prompts": 16, "max_concurrency": 4},
    # full 档正式：合成 prefix 缓存工况（G2：prefix 命中的真实收益）
    "prefixrep_c2": {"dataset_name": "prefix_repetition",
                     "prefix_repetition_prefix_len": 2048,
                     "prefix_repetition_suffix_len": 128,
                     "prefix_repetition_num_prefixes": 8,
                     "prefix_repetition_output_len": 128,
                     "num_prompts": 16, "max_concurrency": 2},
}


def cmd_bench_serve(args):
    """L2c：跑社区标准 client（`vllm bench serve`）并把指标转成本框架口径。

    主标尺 = 社区负载发生器 + GLOSSARY §5.1 指标映射；记录层 / 环境门前置
    与 suite 同一套（bench_serve.py 模块内部完成）。示例：

      python3 -m perfcheck bench-serve --preset random_c1
      python3 -m perfcheck bench-serve --dataset-name random \\
          --input-len 2048 --output-len 128 --num-prompts 16 --max-concurrency 4
    """
    spec = dict(BENCH_PRESETS[args.preset]) if args.preset else {}
    if args.dataset_name:
        spec["dataset_name"] = args.dataset_name
    if "dataset_name" not in spec:
        spec["dataset_name"] = "random"
    spec["cell"] = args.cell or f"cli_{spec['dataset_name']}_c{args.max_concurrency or 1}"
    if args.input_len:
        spec["input_len"] = args.input_len
    if args.output_len:
        spec["output_len"] = args.output_len
    if args.num_prompts:
        spec["num_prompts"] = args.num_prompts
    if args.max_concurrency is not None:
        spec["max_concurrency"] = args.max_concurrency
    if args.request_rate is not None:
        spec["request_rate"] = args.request_rate
    if args.seed is not None:
        spec["seed"] = args.seed
    cell = BS.run_cell(spec)
    print(json.dumps({k: v for k, v in cell.items() if k != "bench_raw"},
                     ensure_ascii=False, indent=1))
    sys.exit(0 if cell.get("verdict") == "OK" else 1)


def cmd_export_dataset(args):
    """T2：冻结 fixture → 社区 custom JSONL（--dataset-name custom 的输入）。"""
    man = EX.export_fixture(args.fixture, copies=args.copies,
                            output_tokens=args.output_tokens,
                            flatten_newlines=args.flatten_newlines)
    print(json.dumps(man, ensure_ascii=False, indent=1))
    acc = man.get("accounting") or {}
    if acc.get("WARNING"):
        print(f"\n⚠️ {acc['WARNING']}")


def cmd_suite(args):
    """标准档位：quick / full / sweep。"""
    if args.tier == "sweep":
        plan = SU.sweep_plan([])
        print(json.dumps(plan, ensure_ascii=False, indent=1))
        if not args.yes:
            print("\n（计划模式：未触及 9070。要真跑必须显式加 --yes，"
                  "并且先确认没有别人在用生产模型。）")
            sys.exit(0)
        print("ERROR: sweep 的执行路径尚未启用 —— V0 只交付计划与校验。"
              "换配置扫描需要按 AGENTS.md 三阶段生命周期单独授权后再实现。")
        sys.exit(2)
    rec = SU.run_suite(tier=args.tier, fixture_name=args.fixture,
                       profile=args.profile,
                       do_promote=args.promote)
    sys.exit(rec["exit_code"])


def cmd_baseline(args):
    """基线管理：--list 列表；--promote NAME 把最近一次运行提升为不可变基线。"""
    if args.list:
        names = RC.list_baselines()
        print(json.dumps({"baselines": names,
                          "dir": os.path.join(RC.BENCH_DIR, "baselines")},
                         ensure_ascii=False, indent=1))
        return
    if not args.promote:
        print("用法：<cmd> baseline --promote <name>  |  <cmd> baseline --list")
        sys.exit(2)
    runs = RC.load_runs(limit=1)
    if not runs:
        print("还没有任何 run record；先跑 suite quick")
        sys.exit(1)
    ok, info = RC.save_baseline(args.promote, runs[-1], force=args.force)
    print(f"{'saved' if ok else 'REFUSED'}: {info}")
    sys.exit(0 if ok else 1)


def cmd_compare(args):
    """最近一次运行 vs 基线：先比身份指纹，不一致判 STALE-BASELINE。"""
    # 错误路径也输出 JSON：这条命令是要被管线和 CI 消费的，不能只在成功时才可解析。
    runs = RC.load_runs(limit=1)
    if not runs:
        print(json.dumps({"verdict": "NO-DATA",
                          "error": "还没有任何 run record；先跑 suite quick"},
                         ensure_ascii=False, indent=1))
        sys.exit(1)
    base = RC.load_baseline(args.baseline)
    if not base:
        print(json.dumps({"verdict": "NO-BASELINE", "error": f"基线 '{args.baseline}' 不存在",
                          "available": RC.list_baselines(),
                          "hint": f"baseline --promote {args.baseline}"},
                         ensure_ascii=False, indent=1))
        sys.exit(1)
    out = RC.compare(runs[-1], base)
    out["baseline"] = args.baseline
    out["run_id"] = runs[-1].get("run_id")
    print(json.dumps(out, ensure_ascii=False, indent=1))
    # 只有 NEUTRAL / GAIN 才是"有依据的通过"。拿不到数据的门不许 exit 0。
    sys.exit(0 if out["verdict"] in ("NEUTRAL", "GAIN") else 1)


def cmd_report(_):
    os.makedirs(REPORTS, exist_ok=True)
    hw, mo, inp, lp = build_inputs()
    assets_out = A.dump(hw, mo)
    theory_out = json.loads(_theory_str())
    probes = P.run_all(MODEL_NAME, do_concurrent=True)
    tel = TL.snapshot()
    today = time.strftime("%Y-%m-%d")
    day = TL.day_summary(today)
    # 效率对照：短 ctx probe ↔ ctx2048 理论；长 ctx probe(≈16K) 用 ctx8192 理论
    # 作保守上界（ctx 越长理论越低，若对 8K 理论效率仍高则对 16K 更高）
    eff = V.efficiency_report(
        {"decode_solo_short_ctx(2K)": T.decode_solo_toks(inp, 2048),
         "decode_solo_long_ctx(16K, 对 8K 上界)": T.decode_solo_toks(inp, 8192)},
        {"decode_solo_short_ctx(2K)": probes[0]["warm_tok_s"],
         "decode_solo_long_ctx(16K, 对 8K 上界)": probes[1]["warm_tok_s"]})
    # L2b 断点分段（prefill 段 + decode 段两个互补探针）
    roofline = _roofline_dict(inp)
    try:
        seg = SG.probe_prefill(MODEL_NAME, prompt_tokens=1024,
                               idle_wait=True, roofline=roofline)
        seg_d = SG.probe_decode(MODEL_NAME, gen_tokens=120,
                                idle_wait=True, roofline=roofline)
        seg = {"prefill": seg, "decode": seg_d}
    except Exception as e:
        seg = {"error": str(e)}
    t0_ms, t0_src = _measured_t0_ms()
    try:
        methods = SP.method_table(t0_ms, hw.memory_bandwidth_gbs, None,
                                  mo.mtp_head_bytes_gib or 0.44)
    except Exception as e:
        methods = [{"error": str(e)}]
    md = V.render_markdown(
        f"perfcheck report — {mo.served_name} @ {hw.name}",
        [("L1 theory (roofline)", theory_out),
         ("L2 probe (measured)", probes),
         ("L2b segments (per-request breakpoint)", seg),
         ("L1b speculative economics (methods x download x alpha)", methods),
         ("L4 efficiency (measured/theory)", eff),
         ("L3 telemetry (process-lifetime avg)", tel),
         (f"L3 day profile {today}", day)],
        assets=assets_out)
    p = os.path.join(REPORTS, f"report-{time.strftime('%Y%m%d-%H%M%S')}.md")
    open(p, "w").write(md)
    print(md)
    print(f"\n→ {p}")


def _theory_str() -> str:
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cmd_theory(None)
    return buf.getvalue()


def main():
    ap = argparse.ArgumentParser(prog="perfcheck", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("assets").set_defaults(fn=cmd_assets)
    sub.add_parser("theory").set_defaults(fn=cmd_theory)
    sp = sub.add_parser("probe"); sp.add_argument("--no-concurrent", action="store_true")
    sp.set_defaults(fn=cmd_probe)
    # ── L2b 断点分段 ──
    ss = sub.add_parser("segments", help="请求级断点分段 queue/prefill/decode")
    ss.add_argument("--prompt-tokens", type=int, default=1024)
    ss.add_argument("--gen-tokens", type=int, default=120)
    ss.add_argument("--via-proxy", action="store_true", help="追加直连 vs LiteLLM(15721) 对比")
    ss.add_argument("--sweep", type=str, default="", help="并发扫描，如 1,2,4,8")
    ss.add_argument("--csv", type=str, default="", help="历史 CSV 日期，如 2026-10-12")
    ss.add_argument("--no-idle-wait", action="store_true")
    ss.set_defaults(fn=cmd_segments)
    # ── L1b 投机解码经济学 ──
    sp2 = sub.add_parser("spec", help="投机解码净收益模型 + MTP 诊断")
    sp2.add_argument("--alpha", type=float, default=None,
                     help="验收率；不给则窗口实测（--window）")
    sp2.add_argument("--window", type=float, default=20.0,
                     help="实测 α 的采样窗口秒数（默认 20）")
    sp2.set_defaults(fn=cmd_spec)
    sub.add_parser("methods").set_defaults(fn=cmd_methods)
    sa = sub.add_parser("alpha", help="窗口差分实测验收率 α")
    sa.add_argument("--window", type=float, default=30.0)
    sa.set_defaults(fn=cmd_alpha)
    sub.add_parser("gemm").set_defaults(fn=cmd_gemm)
    sub.add_parser("telemetry").set_defaults(fn=cmd_telemetry)
    sd = sub.add_parser("day"); sd.add_argument("date")
    sd.set_defaults(fn=cmd_day)
    sub.add_parser("ab-baseline").set_defaults(fn=cmd_ab_baseline)
    sub.add_parser("ab-compare").set_defaults(fn=cmd_ab_compare)
    sub.add_parser("report").set_defaults(fn=cmd_report)
    # ── V0 标准档位 ──
    se = sub.add_parser("env", help="环境指纹 + REFUSE-TO-MEASURE 门")
    se.add_argument("--sample", type=float, default=2.0, help="采样窗口秒数")
    se.set_defaults(fn=cmd_env)
    # ── L2c 社区标准 client（增补提案 D1）──
    sb2 = sub.add_parser("bench-serve",
                         help="L2c：vllm bench serve 社区 client（口径映射进 records）")
    sb2.add_argument("--preset", choices=sorted(BENCH_PRESETS),
                     help="预设格（random_c1 / random_c4 / prefixrep_c2）")
    sb2.add_argument("--cell", default=None, help="格名（默认 CLI_自动生成）")
    sb2.add_argument("--dataset-name", default=None,
                     help="random / prefix_repetition / custom / ...（必须显式）")
    sb2.add_argument("--input-len", type=int, default=None)
    sb2.add_argument("--output-len", type=int, default=None)
    sb2.add_argument("--num-prompts", type=int, default=None)
    sb2.add_argument("--max-concurrency", type=int, default=None)
    sb2.add_argument("--request-rate", default=None, help='"inf" 或数字')
    sb2.add_argument("--seed", type=int, default=None,
                     help="数据集种子（轮换 prompt 防 prefix cache 冒充）")
    sb2.set_defaults(fn=cmd_bench_serve)
    # ── T2 fixture → 社区 custom 数据集导出 ──
    se2 = sub.add_parser("export-dataset",
                         help="冻结 fixture → custom JSONL（bench-serve --dataset-name custom）")
    se2.add_argument("--fixture", default=FX.DEFAULT_FIXTURE)
    se2.add_argument("--copies", type=int, default=1)
    se2.add_argument("--output-tokens", type=int, default=None)
    se2.add_argument("--flatten-newlines", action="store_true",
                     help="换行折叠成空格（会改 token 数，manifest 会记录 delta；默认关）")
    se2.set_defaults(fn=cmd_export_dataset)
    su = sub.add_parser("suite", help="标准档位 quick/full/sweep")
    su.add_argument("tier", choices=["quick", "full", "sweep"])
    su.add_argument("--fixture", default=FX.DEFAULT_FIXTURE)
    su.add_argument("--profile", default=None,
                    help="链路 profile（qwen38-fp8-prod / vllm-prod，T3 治 G5）")
    su.add_argument("--promote", default=None, help="跑完顺便提升为该名字的基线")
    su.add_argument("--yes", action="store_true", help="sweep 执行授权（默认只出计划）")
    su.set_defaults(fn=cmd_suite)
    sb = sub.add_parser("baseline", help="基线管理（不可变）")
    sb.add_argument("--promote", default=None)
    sb.add_argument("--list", action="store_true")
    sb.add_argument("--force", action="store_true")
    sb.set_defaults(fn=cmd_baseline)
    sc = sub.add_parser("compare", help="最近一次运行 vs 基线")
    sc.add_argument("--baseline", default="default")
    sc.set_defaults(fn=cmd_compare)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
