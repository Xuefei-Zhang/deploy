"""perfcheck.bench_serve — L2c：社区标准 client（`vllm bench serve`）封装层.

定位（增补提案 §4/§5，2026-10-14；D1 已拍板：主标尺 = `vllm bench serve`）：
社区 client 只当「负载发生器 + 标准指标」，本框架四件套（环境门 / 记录层 /
裁决层 / GLOSSARY 口径）套在外面 —— **统一标准 = 社区负载 × 本地纪律**。

为什么必须包一层而不是裸调 CLI（每条都是 T0 实测踩出来的）：

  1. alias 不能当 tokenizer 用。`--model Qwen3.6-27B-FP8` 是 served alias，
     而 `vllm bench serve` 的 random/custom 数据集要拿它去拉 tokenizer
     （serve.py L1721：`tokenizer_id = args.tokenizer or model_id`）。alias
     既不是本地目录也不是 HF id，本机零外网 → 裸跑直接 OSError（T0 第一次
     冒烟即复现）。必须显式 `--tokenizer <checkpoint 路径>`，而 checkpoint
     路径在引擎身份（env_gate.engine_identity）里就有。
  2. 指标口径要显式转换才能进 records：bench JSON 用 output_throughput /
     mean_tpot_ms，本框架用 aggregate_tok_s / per_req_tok_s / itl_p50_ms
     （GLOSSARY §5.1 映射表）。转换是纯函数、有单测，不允许人肉对齐。
  3. 环境门前置：REFUSE-TO-MEASURE（ADR-0002）对 bench cell 同样生效 ——
     环境脏时本模块返回 REFUSED 格，不出任何速度数字。
  4. 长上下文红线（§5.3 / 上游 vllm#39963）：≥50K ctx 不许用默认社区 client
     并发跑，详见 run_cell 里的 LONG_CTX 守卫与 bench_env()。
  5. 记录层集成（§5.4）：baseline identity 六字段（checkpoint / 生效 cmdline /
     配置指纹 / 引擎+驱动版本 / warm-cold / 引擎 PID 与启动时间）由本模块
     自动补齐，不依赖人肉填写。

上游缺陷登记（本机 venv vLLM 0.21.0 已 grep 确认，勿删）：

  * vllm#39963（2026-04）：`vllm bench serve` 的 aiohttp session 默认
    read_bufsize=64KB（aiohttp 3.13.5 `ClientSession.__init__` 的
    `read_bufsize: int = 2**16`），50K+ ctx 高并发下客户端吞吐塌 ~10×、
    TTFT 飙到分钟级 —— **客户端伪影，服务端无辜**。修复 PR #40050 的
    read_bufsize 参数在本机 serve.py 中不存在（已 grep 验证），故 T4 用
    sitecustomize 注入补偿。
  * vllm#24684：`--dataset-path` 不再隐含 `--dataset-name sharegpt`，
    必须显式 `--dataset-name`，否则默认 `random` 口径漂移（实测输入 token
    差 14%）。所以 build_cmd 永远显式带 `--dataset-name`。
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time

from perfcheck import env_gate as EG
from perfcheck import records as RC

# ───────────────────────── 常量 ─────────────────────────

VLLM_BIN = os.path.expanduser("~/deploy/vllm-prod/.venv/bin/vllm")
DEFAULT_CHECKPOINT = os.path.expanduser("~/models/Qwen3.8-27B-FP8")
PORT = 9070

# §5.3 长上下文红线：ctx token ≥ 此值时，默认社区 client 只允许 c=1。
# 依据：上游 vllm#39963（read_bufsize 64KB → 50K+ ctx 并发下客户端伪影）。
LONG_CTX_TOKENS = 50_000

# 与 suite 对齐的热态 TTFT 门（suite.py 同值）。只对短上下文档生效：
# 长 ctx 的 TTFT 成本由 ctx 主导（170K 冷前缀实测 97.4s），不当失败条件。
TTFT_WARM_FAIL_S = 60.0

PERCENTILE_METRICS = "ttft,tpot,itl,e2el"
BACKEND = "openai-chat"
ENDPOINT = "/v1/chat/completions"

# 默认 result 落盘位置（进 git，随 records 一起被审计）
DEFAULT_RESULT_DIR = os.path.join(RC.BENCH_DIR, "bench-serve")

# T4 的 sitecustomize 垫片所在目录（见 longctx_shim_dir）
SHIM_DIRNAME = "sitecustomize-longctx"


# ───────────────────── 二进制 / tokenizer 解析 ─────────────────────

def bench_binary() -> str:
    """vllm bench serve 的入口。只认 vllm-prod 共享 venv —— 不装新包。"""
    if not os.path.isfile(VLLM_BIN):
        raise FileNotFoundError(
            f"vllm bench serve 二进制不存在：{VLLM_BIN}（D1：只用车内 venv，不装新包）")
    return VLLM_BIN


def resolve_tokenizer(engine: dict | None = None,
                      override: str | None = None) -> str:
    """解析 `--tokenizer` 要传的路径。

    优先显式 override；否则用引擎身份里的 checkpoint（engine_identity 的
    `checkpoint` 字段 = cmdline 的位置参数，就是本地路径）；都拿不到才退回
    DEFAULT_CHECKPOINT。绝不会把 served alias 传给 transformers —— 那是 T0
    第一次冒烟 OSError 的直接原因（零外网下 alias 无法解析）。
    """
    if override:
        return override
    ck = (engine or {}).get("checkpoint")
    if ck and os.path.isdir(ck):
        return ck
    return DEFAULT_CHECKPOINT


# ───────────────────── 命令构造（纯函数，可单测） ─────────────────────

def _est_ctx_tokens(spec: dict) -> int:
    """估算本格的输入 token 量（用于长上下文守卫）。

    random → input_len；prefix_repetition → prefix+suffix；custom → 由调用方
    通过 spec["input_len_est"] 显式给（导出集回读得到的真实 token 数）。
    """
    if spec.get("input_len_est"):
        return int(spec["input_len_est"])
    name = spec.get("dataset_name", "random")
    if name == "prefix_repetition":
        return (int(spec.get("prefix_repetition_prefix_len", 256))
                + int(spec.get("prefix_repetition_suffix_len", 256)))
    return int(spec.get("input_len", 0) or 0)


def build_cmd(spec: dict, *, model: str, tokenizer: str | None = None,
              result_dir: str | None = None,
              result_filename: str | None = None) -> list[str]:
    """spec → `vllm bench serve` argv。纯函数（不碰进程/网络），单测直接喂。

    spec 字段（缺省即社区默认）：
      cell                  格名（也用作 result 文件名）
      dataset_name          必须显式给（vllm#24684：永远不依赖默认值）
      input_len/output_len  random 数据集的 --random-input-len/-output-len
      prefix_repetition_*    prefix_repetition 数据集的三/四个参数
      dataset_path           custom/hf 数据集的 --dataset-path
      custom_output_len      custom 数据集的 --custom-output-len
      num_prompts            总请求数
      max_concurrency        并发上限（与 request_rate 二选一或并用）
      request_rate           请求速率（"inf" 或数字）
      seed                   数据集随机种子（prompt 轮换防缓存冒充，§5.2）
      ignore_eos             固定输出长度保证跨配置可比（默认 True）
      goodput                SLA 达标率字符串，如 "ttft:500,request_latency:5000"
    """
    name = spec.get("dataset_name")
    if not name:
        raise ValueError("spec.dataset_name 必须显式指定（上游 vllm#24684："
                         "--dataset-path 不再隐含 --dataset-name sharegpt）")
    cmd = [bench_binary(), "bench", "serve",
           "--backend", BACKEND,
           "--endpoint", ENDPOINT,
           "--base-url", f"http://localhost:{PORT}",
           "--model", model,
           "--tokenizer", tokenizer or resolve_tokenizer(),
           "--dataset-name", name]
    if name == "random":
        cmd += ["--random-input-len", str(int(spec.get("input_len", 2048))),
                "--random-output-len", str(int(spec.get("output_len", 128)))]
    elif name == "prefix_repetition":
        for flag, key, dflt in (("--prefix-repetition-prefix-len",
                                 "prefix_repetition_prefix_len", 512),
                                ("--prefix-repetition-suffix-len",
                                 "prefix_repetition_suffix_len", 128),
                                ("--prefix-repetition-num-prefixes",
                                 "prefix_repetition_num_prefixes", 4),
                                ("--prefix-repetition-output-len",
                                 "prefix_repetition_output_len", 128)):
            cmd += [flag, str(int(spec.get(key, dflt)))]
    if spec.get("dataset_path"):
        cmd += ["--dataset-path", str(spec["dataset_path"])]
    if spec.get("custom_output_len") is not None:
        cmd += ["--custom-output-len", str(int(spec["custom_output_len"]))]
    cmd += ["--num-prompts", str(int(spec.get("num_prompts", 8)))]
    if spec.get("request_rate") is not None:
        cmd += ["--request-rate", str(spec["request_rate"])]
    # 框架默认收紧到 c=1（受控工况）：不显式给并发也不是"不限并发"，
    # 那会把 controlled benchmark 变成饱和压测。request-rate 模式例外。
    if spec.get("max_concurrency") is not None:
        cmd += ["--max-concurrency", str(int(spec["max_concurrency"]))]
    elif spec.get("request_rate") is None:
        cmd += ["--max-concurrency", "1"]
    if spec.get("seed") is not None:
        cmd += ["--seed", str(int(spec["seed"]))]
    if spec.get("goodput"):
        # parse_goodput 对每个 argv 元素做 "KEY:VALUE".split(":")（serve.py
        # L1152），支持空格分隔多对；这里允许调用方写 "ttft:500,request_latency:5000"
        # 的紧凑形式，构造期拆成多个 argv 元素。
        pairs = [p for p in str(spec["goodput"]).replace(",", " ").split() if p]
        cmd += ["--goodput", *pairs]
    # 固定输出长度：ignore_eos + 数据集侧 output len，跨配置可比的前提
    if spec.get("ignore_eos", True):
        cmd += ["--ignore-eos"]
    cmd += ["--percentile-metrics", PERCENTILE_METRICS,
            "--save-result",
            "--result-dir", result_dir or DEFAULT_RESULT_DIR,
            "--result-filename", result_filename or f"{spec.get('cell', 'bench')}.json"]
    return cmd


# ───────────────────── 指标 → records 口径（§5.1 映射表） ─────────────────────

def parse_result(raw: dict) -> dict:
    """bench JSON → records cell 口径。

    映射依据 GLOSSARY §5.1（社区术语 → 本项目口径）：

      output_throughput        → aggregate_tok_s    容量口径（ADR-0003 必给）
      mean_tpot_ms             → per_req_tok_s      体感口径（decode 稳态；
                                  TPOT 定义即 excl. 1st token，等价于内部
                                  warm_tok_s 丢首 delta 的口径）
      median_ttft/p99_ttft     → ttft_p50/p99
      median_itl/mean_itl      → itl_p50/mean       跨配置唯一合法尺
      e2e latency              → e2el_*；另按文档
                                 "latency ÷ OSL 反推" 给 e2el_derived_tok_s
      spec_decode_acceptance_rate → alpha           投机解码唯一硬指标
                                  （上游给的是百分数 68.43，这里 /100 存
                                  小数 0.684，与 suite α 同量纲）

    注意 ITL 与 TPOT 的区别（T0 c=1 实测：TPOT 15.58ms vs ITL 25.86ms，
    MTP acceptance length 1.68 → 15.58×1.68≈26.2）：TPOT 按真实 token 归一，
    ITL 按 SSE delta 归一。两者都落记录，比较时必须分清是哪个。
    """
    out: dict = {"bench_raw": raw}
    tpot = raw.get("mean_tpot_ms")
    out["per_req_tok_s"] = round(1000.0 / tpot, 1) if tpot else None
    osl = None
    if raw.get("completed") and raw.get("total_output_tokens"):
        per = raw["total_output_tokens"] / raw["completed"]
        osl = per if per > 0 else None
    e2el = raw.get("mean_e2el_ms")
    out["e2el_derived_tok_s"] = (round(osl * 1000.0 / e2el, 1)
                                 if (osl and e2el) else None)
    out["aggregate_tok_s"] = (round(raw["output_throughput"], 1)
                              if raw.get("output_throughput") is not None else None)
    out["ttft_p50_ms"] = raw.get("median_ttft_ms")
    out["ttft_p99_ms"] = raw.get("p99_ttft_ms")
    out["itl_p50_ms"] = raw.get("median_itl_ms")
    out["itl_p99_ms"] = raw.get("p99_itl_ms")
    out["itl_mean_ms"] = raw.get("mean_itl_ms")
    out["e2el_p50_ms"] = raw.get("median_e2el_ms")
    out["e2el_mean_ms"] = e2el
    out["alpha"] = (round(raw["spec_decode_acceptance_rate"] / 100.0, 3)
                    if raw.get("spec_decode_acceptance_rate") is not None else None)
    out["n_completed"] = raw.get("completed")
    out["n_failed"] = raw.get("failed")
    out["wall_s"] = (round(raw["duration"], 2)
                     if raw.get("duration") is not None else None)
    out["total_input_tokens"] = raw.get("total_input_tokens")
    out["total_output_tokens"] = raw.get("total_output_tokens")
    out["request_throughput"] = raw.get("request_throughput")
    out["request_goodput"] = raw.get("request_goodput")
    out["max_concurrent_requests"] = raw.get("max_concurrent_requests")
    return out


# ───────────────────── 引擎身份六字段（§5.4） ─────────────────────

def engine_version(port: int = PORT) -> str | None:
    """Engine version from HTTP, with a read-only Basalt path fallback."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/version",
                                    timeout=10) as r:
            return json.loads(r.read().decode()).get("version")
    except Exception:
        pass
    # Basalt does not expose /version.  Its launcher path is part of the live
    # argv, for example ``.../basalt-0.10.0-693d9dd/bin/basalt``.
    try:
        from perfcheck.env_gate import engine_identity
        eng = engine_identity(port) or {}
        argv = eng.get("argv") or []
        for i, arg in enumerate(argv):
            if arg == "--engine-bin" and i + 1 < len(argv):
                parent = os.path.basename(os.path.dirname(os.path.dirname(argv[i + 1])))
                if parent.startswith("basalt-"):
                    return parent.removeprefix("basalt-")
    except Exception:
        pass
    return None


def driver_version() -> str | None:
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=15)
        return r.stdout.strip().splitlines()[0] if r.stdout.strip() else None
    except Exception:
        return None


def identity_fields(engine: dict | None) -> dict:
    """baseline identity 六字段（§5.4）。bench_serve 自己补齐，不依赖人肉。

      checkpoint          引擎 cmdline 位置参数（本地路径）
      engine_cmdline      生效 argv（全部影响速度的 flag 都在里面）
      config_fingerprint  argv 规范化后的哈希（env_gate 口径）
      engine_version      /version 端点；driver_version 一并落
      warm                引擎 uptime ≥ 预热门 = 热态，否则冷（§7.1 α 崩塌
                          教训：进程状态本身就是身份的一部分）
      engine_pid/started_at  进程身份 —— "他改好了 70 tok/s" 必须能定位到人
    """
    eng = engine or {}
    up = eng.get("uptime_s")
    return {
        "checkpoint": eng.get("checkpoint"),
        "engine_cmdline": eng.get("argv"),
        "config_fingerprint": eng.get("config_fingerprint"),
        "engine_version": engine_version(),
        "driver_version": driver_version(),
        "warm": (up is not None
                 and up >= EG.DEFAULT_POLICY["min_engine_uptime_s"]),
        "engine_pid": eng.get("pid"),
        "engine_started_at": eng.get("started_at"),
        "engine_uptime_s": up,
    }


# ───────────────────── T4：长上下文 sitecustomize 垫片 ─────────────────────

def shim_dir() -> str:
    """sitecustomize 垫片目录（scripts/perfcheck/sitecustomize-longctx/）。

    不动共享 venv（纪律第 2 条）：补偿代码放仓库里，靠 PYTHONPATH 注入。
    """
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        SHIM_DIRNAME)


def bench_env(long_ctx_shim: bool = False) -> dict:
    """跑 bench 子进程用的环境。

    long_ctx_shim=True 时把垫片目录插到 PYTHONPATH 最前 —— Python 启动时
    自动 import sitecustomize，把 aiohttp 的 read_bufsize 默认值调大，
    补偿上游 vllm#39963（详见 shim 文件内注释）。
    """
    env = dict(os.environ)
    if long_ctx_shim:
        pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = shim_dir() + (os.pathsep + pp if pp else "")
    return env


# ───────────────────── cell 执行（env_gate 前置） ─────────────────────

def run_cell(spec: dict, *, env_fp: dict | None = None,
             result_dir: str | None = None, log=print,
             timeout_s: float | None = 900.0) -> dict:
    """跑一个 bench cell，返回 records 兼容的 cell dict。

    env_gate 前置（ADR-0002）：环境 CONTAMINATED / NO-MODEL → REFUSED 格，
    不出任何速度数字。suite 已整体评估过环境时传 env_fp 复用（同一次运行
    内只采一次指纹）。
    """
    cell = {"cell": spec["cell"], "kind": "bench",
            "dataset_name": spec.get("dataset_name"),
            "client": "vllm-bench-serve",
            "engine": None}
    fp = env_fp if env_fp is not None else EG.collect()
    ev = EG.evaluate(fp)
    cell["env_verdict"] = ev["verdict"]
    if ev["verdict"] != "OK":
        cell["verdict"] = "REFUSED"
        cell["reason"] = ("REFUSE-TO-MEASURE：环境不达标，拒绝产出速度数字"
                          + (f"（{'; '.join(ev['reasons'])}）" if ev["reasons"] else ""))
        return cell

    engine = fp.get("engine") or {}
    model = engine.get("served_alias") or "Qwen3.6-27B-FP8"
    tokenizer = resolve_tokenizer(engine)

    # §5.3 长上下文守卫：≥50K ctx 的默认 client 并发跑 = 客户端伪影
    # （vllm#39963）。要么 c=1，要么显式开 shim（调用方负责 spec 里注明）。
    ctx_est = _est_ctx_tokens(spec)
    cell["ctx_est_tokens"] = ctx_est
    conc = spec.get("max_concurrency")
    use_shim = bool(spec.get("long_ctx_shim"))
    if ctx_est >= LONG_CTX_TOKENS and conc and int(conc) > 1 and not use_shim:
        cell["verdict"] = "REFUSED"
        cell["reason"] = (f"ctx≈{ctx_est} ≥ {LONG_CTX_TOKENS} 且 concurrency"
                          f"={conc}：默认社区客户端并发会产生伪影（上游 vllm#39963，"
                          f"read_bufsize 64KB 缺陷本版本未修）。用 c=1 或 "
                          f"long_ctx_shim=True（T4 sitecustomize 补偿）")
        return cell

    spec = dict(spec)
    cmd = build_cmd(spec, model=model, tokenizer=tokenizer,
                    result_dir=result_dir)
    cell["bench_cmd"] = shlex.join(cmd)
    cell["identity"] = identity_fields(engine)
    t0 = time.time()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           env=bench_env(use_shim),
                           timeout=timeout_s)
    except subprocess.TimeoutExpired:
        cell["verdict"] = "HARD-FAIL"
        cell["reason"] = f"bench 子进程 {timeout_s}s 超时（单请求 180s 无数据即硬失败的放大版）"
        cell["wall_s"] = round(time.time() - t0, 1)
        return cell
    cell["wall_s"] = round(time.time() - t0, 2)
    cell["bench_returncode"] = r.returncode
    if r.returncode != 0:
        cell["verdict"] = "HARD-FAIL"
        cell["reason"] = f"vllm bench serve exit {r.returncode}"
        cell["bench_stderr_tail"] = (r.stderr or "")[-2000:]
        return cell
    outdir = result_dir or DEFAULT_RESULT_DIR
    jf = os.path.join(outdir, f"{spec.get('cell', 'bench')}.json")
    if not os.path.isfile(jf):
        cell["verdict"] = "HARD-FAIL"
        cell["reason"] = f"bench 声称成功但 result JSON 不在预期位置：{jf}"
        cell["bench_stderr_tail"] = (r.stderr or "")[-2000:]
        return cell
    with open(jf) as f:
        raw = json.load(f)
    cell.update(parse_result(raw))
    cell["result_path"] = jf
    if cell.get("n_failed"):
        cell["verdict"] = "HARD-FAIL"
        cell["reason"] = f"{cell['n_failed']}/{spec.get('num_prompts')} 个请求失败"
        return cell
    cell["verdict"] = "OK"
    # 热态 TTFT 门：只对短上下文档（长 ctx 的 TTFT 由 ctx 主导，不当失败条件，
    # 与 suite.TTFT_WARM_FAIL_S 同语义）。num_prompts≥2 时 median 才是"热"的。
    ttft = cell.get("ttft_p50_ms")
    if (ttft is not None and ctx_est < LONG_CTX_TOKENS
            and int(spec.get("num_prompts", 1)) >= 2
            and ttft / 1000.0 > TTFT_WARM_FAIL_S):
        cell["verdict"] = "SLOW-TTFT"
        cell["reason"] = f"TTFT p50 {ttft / 1000.0:.1f}s > {TTFT_WARM_FAIL_S}s"
    return cell


if __name__ == "__main__":   # 可直接执行：轻量冒烟入口（CI 观测 / 手工排障）
    import sys

    spec = {"cell": "cli_random_c1", "dataset_name": "random",
            "input_len": 2048, "output_len": 128,
            "num_prompts": 8, "max_concurrency": 1}
    if len(sys.argv) > 1:
        spec["cell"] = sys.argv[1]
    if len(sys.argv) > 2:
        spec["max_concurrency"] = int(sys.argv[2])
    rec = run_cell(spec)
    print(json.dumps({k: v for k, v in rec.items() if k != "bench_raw"},
                     ensure_ascii=False, indent=1))
    sys.exit(0 if rec["verdict"] == "OK" else 1)
