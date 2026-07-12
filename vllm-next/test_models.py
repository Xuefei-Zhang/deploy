#!/usr/bin/env python3
"""
vLLM-Next 模型测试脚本 — 独立运行，不依赖 Agent

用法:
  # 进入 venv 后运行
  cd ~/deploy/vllm-next && source .venv/bin/activate
  python test_models.py

  # 测试指定模型
  python test_models.py Qwen3.6-27B-NVFP4 DeepSeek-R1-Distill-Qwen-32B

import json
import time
"""

import sys
import os
import json
import time
import signal
import warnings

warnings.filterwarnings("ignore")

# ─── 常量 ───────────────────────────────────────────────────
VLLM_SRC = "/home/xuefeiz2/3rd/llm_inference/vllm"
MODEL_BASE = "/home/xuefeiz2/models"

# 确保 vLLM 源码优先（如果不在路径中）
if VLLM_SRC not in sys.path:
    sys.path.insert(0, VLLM_SRC)

# ─── 模型配置 ───────────────────────────────────────────────
# 当前 GPU: ~26GB 可用 (vllm-prod 切换到 35B 后)
MODELS = {
    # 9B 系列 — 显存充裕
    "Qwen3.5-9B-DeepSeek-V4-Flash": {
        "gpu_memory_utilization": 0.25,
        "max_model_len": 4096,
        "max_num_seqs": 64,
        "dtype": "auto",
        "desc": "9B, 融合 DeepSeek-V4",
    },
    "Qwen3.5-9B": {
        "gpu_memory_utilization": 0.25,
        "max_model_len": 4096,
        "max_num_seqs": 64,
        "dtype": "auto",
        "desc": "9B 基础模型",
    },
    # NVFP4 系列 — 需要 ~25GB+ 显存
    "Qwen3.6-27B-NVFP4": {
        "gpu_memory_utilization": 0.30,
        "max_model_len": 4096,
        "max_num_seqs": 32,
        "dtype": "auto",
        "desc": "27B NVFP4 量化",
    },
    "Qwen3.6-35B-A3B-NVFP4": {
        "gpu_memory_utilization": 0.35,
        "max_model_len": 4096,
        "max_num_seqs": 32,
        "dtype": "auto",
        "desc": "35B MoE A3B NVFP4 量化",
    },
    # 大模型 — 需要更大显存
    "DeepSeek-R1-Distill-Qwen-32B": {
        "gpu_memory_utilization": 0.40,
        "max_model_len": 4096,
        "max_num_seqs": 32,
        "dtype": "auto",
        "desc": "32B DeepSeek 蒸馏",
    },
    "Qwen-AgentWorld-35B-A3B": {
        "gpu_memory_utilization": 0.55,
        "max_model_len": 4096,
        "max_num_seqs": 32,
        "dtype": "auto",
        "desc": "35B MoE A3B 原始精度",
    },
}

TEST_PROMPT = "Explain quantum computing in one sentence."


def flush():
    """强制刷新输出"""
    sys.stdout.flush()
    sys.stderr.flush()


def print_status(msg):
    """带时间戳的状态输出"""
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)
    flush()


def check_gpu_memory():
    """检查 GPU 显存"""
    import subprocess
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.free,memory.total",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=5
        )
        parts = r.stdout.strip().split(",")
        used, free, total = parts[0].strip(), parts[1].strip(), parts[2].strip()
        print_status(f"GPU 显存: {used} 已用 / {free} 可用 / {total} 总量")
        return free
    except Exception as e:
        print_status(f"⚠️  无法获取 GPU 显存: {e}")
        return None


def test_model(name, config):
    """测试单个模型，带超时保护"""
    from vllm import LLM

    model_path = os.path.join(MODEL_BASE, name)

    # 检查模型目录
    if not os.path.exists(model_path):
        print_status(f"⏭️  {name}: 模型目录不存在，跳过")
        return {"model": name, "status": "SKIP", "error": "模型目录不存在"}

    print_status(f"{'='*60}")
    print_status(f"📦 测试: {name}")
    print_status(f"   路径: {model_path}")
    print_status(f"   配置: gpu_mem={config['gpu_memory_utilization']}, "
                 f"max_len={config['max_model_len']}, max_seqs={config['max_num_seqs']}")
    print_status(f"   描述: {config.get('desc', 'N/A')}")
    print_status(f"{'='*60}")

    start = time.time()

    try:
        print_status("⏳ 正在加载模型...")
        flush()

        llm = LLM(
            model=model_path,
            tensor_parallel_size=1,
            dtype=config["dtype"],
            max_model_len=config["max_model_len"],
            gpu_memory_utilization=config["gpu_memory_utilization"],
            max_num_seqs=config["max_num_seqs"],
            trust_remote_code=True,
        )

        load_time = time.time() - start
        print_status(f"✅ 模型加载完成 ({load_time:.1f}s)")
        flush()

        # 生成文本
        print_status(f"⏳ 正在生成文本...")
        flush()

        gen_start = time.time()
        output = llm.generate(TEST_PROMPT)
        gen_time = time.time() - gen_start

        text = output[0].outputs[0].text[:200].strip()

        result = {
            "model": name,
            "status": "PASS",
            "load_time": round(load_time, 1),
            "gen_time": round(gen_time, 1),
            "total_time": round(load_time + gen_time, 1),
            "output": text,
        }
        print_status(f"✅ 生成完成 ({gen_time:.1f}s)")
        print_status(f"   输出: {text[:120]}...")
        flush()
        return result

    except Exception as e:
        elapsed = time.time() - start
        error_msg = str(e)
        # 截取关键错误信息
        if "OutOfMemory" in error_msg or "out of memory" in error_msg.lower():
            err_type = "OOM"
        elif "ValueError" in error_msg:
            err_type = "ValueError"
        elif "RuntimeError" in error_msg:
            err_type = "RuntimeError"
        else:
            err_type = type(e).__name__

        result = {
            "model": name,
            "status": "FAIL",
            "elapsed": round(elapsed, 1),
            "error_type": err_type,
            "error": error_msg[:500],
        }
        print_status(f"❌ 失败 ({elapsed:.1f}s): {err_type}")
        print_status(f"   错误: {error_msg[:200]}")
        flush()
        return result


def main():
    print_status("🚀 vLLM-Next 模型测试")
    print_status(f"   vLLM 源码: {VLLM_SRC}")
    print_status(f"   模型目录: {MODEL_BASE}")
    flush()

    # 导入 vLLM 检查版本
    try:
        import vllm
        print_status(f"   vLLM 版本: {vllm.__version__}")
    except Exception as e:
        print_status(f"⚠️  vLLM 导入失败: {e}")
        return

    # 检查 GPU 显存
    print_status("")
    check_gpu_memory()

    # 解析参数
    args = sys.argv[1:]
    if "--fits-current" in args:
        models_to_test = {n: c for n, c in MODELS.items()
                         if c.get("gpu_memory_utilization", 0.5) <= 0.30}
    elif args:
        models_to_test = {n: MODELS[n] for n in args if n in MODELS}
        for n in args:
            if n not in MODELS:
                print_status(f"⚠️  未知模型: {n}")
    else:
        models_to_test = dict(MODELS)

    print_status(f"\n📋 计划测试 {len(models_to_test)} 个模型:")
    for name, cfg in models_to_test.items():
        print_status(f"   - {name} ({cfg.get('desc', 'N/A')})")
    flush()

    # 运行测试
    results = []
    for i, (name, config) in enumerate(models_to_test.items(), 1):
        print_status(f"\n[{i}/{len(models_to_test)}] 开始测试...")
        flush()
        result = test_model(name, config)
        results.append(result)

    # 汇总报告
    print_status(f"\n{'='*60}")
    print_status("📊 测试报告")
    print_status(f"{'='*60}")

    passed = [r for r in results if r["status"] == "PASS"]
    failed = [r for r in results if r["status"] == "FAIL"]
    skipped = [r for r in results if r["status"] == "SKIP"]

    print_status(f"总计: {len(results)} | ✅ 通过: {len(passed)} | ❌ 失败: {len(failed)} | ⏭️  跳过: {len(skipped)}")

    for r in results:
        if r["status"] == "PASS":
            print_status(f"  ✅ {r['model']}: 加载 {r['load_time']}s, 生成 {r['gen_time']}s")
        elif r["status"] == "FAIL":
            print_status(f"  ❌ {r['model']}: {r.get('error_type', 'Error')} - {r.get('error', 'unknown')[:80]}")
        else:
            print_status(f"  ⏭️  {r['model']}: {r.get('error', 'skipped')}")

    # 保存结果
    report_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test-results.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    print_status(f"\n📄 详细报告: {report_path}")
    flush()


if __name__ == "__main__":
    main()
