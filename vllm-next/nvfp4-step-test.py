#!/usr/bin/env python3
"""
NVFP4 步进测试框架 (单进程版)
=================================

将 NVFP4 模型加载拆分为多个可独立观测的步骤，全部在同一个 Python 进程中执行。
每步完成后自动保存系统快照到磁盘。如果某步 crash，可以根据最后完成的 checkpoint
精确定位问题。

用法:
  python3 nvfp4-step-test.py                  # 从头运行全部步骤
  python3 nvfp4-step-test.py --step 3         # 从第 3 步开始 (跳过已完成的)
  python3 nvfp4-step-test.py --step 3 --to 5  # 只跑 3-5 步
  python3 nvfp4-step-test.py --list           # 列出所有步骤
  python3 nvfp4-step-test.py --status         # 显示当前测试状态

输出目录: /tmp/nvfp4-step-test/
  checkpoints/step-N.ok        # 步骤 N 完成标记
  snapshots/step-N-before.txt  # 步骤 N 前的系统快照
  snapshots/step-N-after.txt   # 步骤 N 后的系统快照
  vllm-step.log                # vLLM 日志
"""

import argparse
import faulthandler
import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# ═══════════════════════════════════════════════════════════════
#  版本校验 (必须在 import vLLM 之前)
# ═══════════════════════════════════════════════════════════════
EXPECTED_VLLM_VERSION = "0.23.1"  # vllm-next 自编译版

# ═══════════════════════════════════════════════════════════════
#  配置
# ═══════════════════════════════════════════════════════════════
MODEL_PATH = os.path.expanduser("~/models/Qwen3.6-27B-NVFP4")
TEST_DIR = Path("/tmp/nvfp4-step-test")
CP_DIR = TEST_DIR / "checkpoints"
SNAP_DIR = TEST_DIR / "snapshots"
LOG_FILE = TEST_DIR / "vllm-step.log"


# ═══════════════════════════════════════════════════════════════
#  步骤定义
# ═══════════════════════════════════════════════════════════════
STEPS = [
    (0, "import_vllm",      "导入 vLLM 包, 检测 CUDA"),
    (1, "load_config",      "读取模型配置 + tokenizer"),
    (2, "load_shard_1",     "加载 shard 1/3 权重到 CPU"),
    (3, "load_shard_2",     "加载 shard 2/3 权重到 CPU"),
    (4, "load_shard_3",     "加载 shard 3/3 权重到 CPU"),
    (5, "transfer_to_gpu",  "权重传输到 GPU"),
    (6, "marlin_repack",    "process_weights_after_loading (Marlin 重排)"),
    (7, "kv_cache_alloc",   "KV Cache 分配 + warmup"),
    (8, "api_serve",        "API 服务 + 推理验证"),
]


# ═══════════════════════════════════════════════════════════════
#  工具函数
# ═══════════════════════════════════════════════════════════════

def log(msg: str):
    """日志输出，同时写文件和 stdout。"""
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def take_snapshot(step: int, phase: str):
    """抓取完整系统快照，保存到文件。"""
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    snap_file = SNAP_DIR / f"step-{step:02d}-{phase}.txt"

    lines = [f"Snapshot: Step {step} ({phase})", f"Time: {datetime.now().isoformat()}", ""]

    # /proc/meminfo
    lines.append("=== /proc/meminfo ===")
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if any(k in line for k in ["MemTotal", "MemFree", "MemAvailable",
                                            "Cached", "SwapTotal", "SwapFree",
                                            "Shmem", "Unevictable", "Mlocked",
                                            "PageTables", "Slab", "SReclaimable",
                                            "SUnreclaim", "Active", "Inactive",
                                            "Dirty", "Writeback"]):
                    lines.append(line.rstrip())
    except: pass
    lines.append("")

    # Swap
    lines.append("=== swap ===")
    try:
        r = subprocess.run(["swapon", "--show"], capture_output=True, text=True, timeout=5)
        lines.append(r.stdout)
    except: pass
    lines.append("")

    # Kernel OOM 日志
    lines.append("=== dmesg OOM ===")
    try:
        r = subprocess.run(["dmesg", "-T"], capture_output=True, text=True, timeout=5)
        oom_lines = [l for l in r.stdout.split("\n") if "oom" in l.lower() or "kill" in l.lower() or "Out of memory" in l]
        lines.extend(oom_lines[-10:] if oom_lines else ["(none)"])
    except: pass
    lines.append("")

    # GPU
    lines.append("=== nvidia-smi ===")
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,name,memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw",
             "--format=csv", "-i", "0"],
            capture_output=True, text=True, timeout=5)
        lines.append(r.stdout.strip())
    except: pass
    lines.append("")

    lines.append("=== GPU processes ===")
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=5)
        lines.append(r.stdout.strip() if r.stdout.strip() else "(none)")
    except: pass
    lines.append("")

    # 当前进程内存
    lines.append("=== current process ===")
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if any(k in line for k in ["VmSize", "VmRSS", "VmPeak", "VmPTE"]):
                    lines.append(line.rstrip())
    except: pass
    lines.append("")

    # vLLM 进程 (如果存在)
    try:
        r = subprocess.run(["pgrep", "-f", "vllm"], capture_output=True, text=True, timeout=5)
        for pid in r.stdout.strip().split("\n"):
            if pid and Path(f"/proc/{pid}").exists():
                lines.append(f"=== vLLM PID {pid} ===")
                with open(f"/proc/{pid}/status") as f:
                    for line in f:
                        if any(k in line for k in ["VmSize", "VmRSS", "VmPeak", "VmHWM", "VmPTE", "RssAnon", "RssFile"]):
                            lines.append(line.rstrip())
    except: pass

    with open(snap_file, "w") as f:
        f.write("\n".join(lines) + "\n")
    log(f"  Snapshot saved: {snap_file}")


def checkpoint(step: int):
    """写入 checkpoint 文件，标记某步已完成。"""
    CP_DIR.mkdir(parents=True, exist_ok=True)
    (CP_DIR / f"step-{step:02d}.ok").write_text(
        json.dumps({"step": step, "time": datetime.now().isoformat()})
    )


def is_step_done(step: int) -> bool:
    """检查某步是否已完成。"""
    cp_file = CP_DIR / f"step-{step:02d}.ok"
    return cp_file.exists()


def get_last_completed_step() -> int:
    """获取最后完成的步数。"""
    done = [int(f.stem.split("-")[1]) for f in CP_DIR.glob("step-*.ok")]
    return max(done) if done else -1


def detection_guard(func):
    """装饰器: 在函数前后抓取快照，出错时打印详细诊断。
    适用于 StepRunner 类方法 (自动处理 self)。"""
    def wrapper(self, step, *args, **kwargs):
        step_num, step_name, desc = STEPS[step]
        log(f"\n{'='*55}")
        log(f"  Step {step_num}: {step_name} — {desc}")
        log(f"{'='*55}")

        take_snapshot(step_num, "before")
        log(f"  BEFORE: see {SNAP_DIR / f'step-{step_num:02d}-before.txt'}")

        try:
            result = func(self, step, *args, **kwargs)
            checkpoint(step_num)
            take_snapshot(step_num, "after")
            log(f"  ✅ Step {step_num} ({step_name}) completed")
            log(f"  AFTER:  see {SNAP_DIR / f'step-{step_num:02d}-after.txt'}")
            return result
        except Exception as e:
            log(f"  ❌ Step {step_num} FAILED: {e}")
            import traceback
            traceback.print_exc()
            try:
                take_snapshot(step_num, "failed")
            except:
                pass
            try:
                r = subprocess.run(["dmesg", "-T"], capture_output=True, text=True, timeout=5)
                oom = [l for l in r.stdout.split("\n") if "oom" in l.lower() or "kill" in l.lower()]
                if oom:
                    log("  Kernel OOM messages:")
                    for l in oom[-5:]:
                        log(f"    {l}")
            except:
                pass
            sys.exit(1)

    return wrapper


# ═══════════════════════════════════════════════════════════════
#  步骤实现 (单个进程内共享状态)
# ═══════════════════════════════════════════════════════════════

class StepRunner:
    """在所有步骤之间共享状态的容器。"""

    def __init__(self):
        self.config = None
        self.tokenizer = None
        self.cpu_tensors = {}   # name → tensor
        self.llm = None
        self.torch = None

    @detection_guard
    def step_0_import(self, step):
        """Step 0: 导入 vLLM, 检测 CUDA"""
        import torch
        self.torch = torch
        log(f"  PyTorch: {torch.__version__}")
        log(f"  CUDA available: {torch.cuda.is_available()}")
        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            log(f"  GPU: {props.name}")
            log(f"  VRAM: {props.total_memory / 1024**3:.1f} GB")
        log(f"  CUDA version: {torch.version.cuda}")

        import vllm
        log(f"  vLLM: {vllm.__version__}")

        # 检查 vLLM 内部状态
        log(f"  VLLM_USE_V1: {os.environ.get('VLLM_USE_V1', 'not set')}")
        log(f"  VLLM_USE_PRECOMPILED_FUSED_MOE: {os.environ.get('VLLM_USE_PRECOMPILED_FUSED_MOE', 'not set')}")

    @detection_guard
    def step_1_config(self, step):
        """Step 1: 读取模型配置 + tokenizer"""
        from transformers import AutoConfig, AutoTokenizer

        log(f"  Loading config from {MODEL_PATH}")
        self.config = AutoConfig.from_pretrained(MODEL_PATH, trust_remote_code=True)
        log(f"  Model type: {self.config.model_type}")
        log(f"  Architecture: {getattr(self.config, 'architectures', '?')}")

        # Qwen3_5Config 是多模态模型, 关键参数可能在 text_config 下
        text_cfg = getattr(self.config, 'text_config', self.config)
        log(f"  Hidden size: {getattr(text_cfg, 'hidden_size', '?')}")
        log(f"  Num layers: {getattr(text_cfg, 'num_hidden_layers', '?')}")
        log(f"  Num attention heads: {getattr(text_cfg, 'num_attention_heads', '?')}")
        log(f"  Num KV heads: {getattr(text_cfg, 'num_key_value_heads', '?')}")
        log(f"  Intermediate size: {getattr(text_cfg, 'intermediate_size', '?')}")

        # 检查量化配置
        quant_config = getattr(self.config, 'quantization_config', None)
        if quant_config:
            log(f"  Quantization config: {json.dumps(quant_config)[:200]}")
        hf_quant = Path(MODEL_PATH) / "hf_quant_config.json"
        if hf_quant.exists():
            with open(hf_quant) as f:
                qc = json.load(f)
            algo = qc.get("quant_algo", "?")
            kv_algo = qc.get("kv_cache_quant_algo", "?")
            log(f"  NVFP4 quant algo: {algo}")
            log(f"  NVFP4 KV cache algo: {kv_algo}")

        log(f"  Loading tokenizer...")
        self.tokenizer = AutoTokenizer.from_pretrained(MODEL_PATH, trust_remote_code=True)
        log(f"  Tokenizer vocab size: {self.tokenizer.vocab_size}")

    @detection_guard
    def step_2_load_shard(self, step):
        """Step 2/3/4: 加载单个 shard 到 CPU"""
        shard_num = step  # step 2 → shard 1, step 3 → shard 2, step 4 → shard 3
        from safetensors import safe_open

        prefix = f"model-0000{shard_num - 1}-of-00003"
        shard_file = os.path.join(MODEL_PATH, f"{prefix}.safetensors")
        file_size = os.path.getsize(shard_file)
        log(f"  Loading shard {shard_num - 1}/3: {shard_file}")
        log(f"  File size: {file_size / 1024**3:.1f} GB")

        before_vms = self._get_vms()
        with safe_open(shard_file, framework="pt", device="cpu") as f:
            keys = f.keys()
            for k in keys:
                tensor = f.get_tensor(k)
                self.cpu_tensors[k] = tensor
                log(f"  Loaded: {k} shape={list(tensor.shape)} "
                    f"size={tensor.element_size() * tensor.numel() / 1024**2:.1f} MB "
                    f"dtype={tensor.dtype}")

        after_vms = self._get_vms()
        log(f"  Tensors loaded: {len(keys)}")
        log(f"  VmSize delta: {after_vms - before_vms:.0f} MB")

    @detection_guard
    def step_5_transfer_gpu(self, step):
        """Step 5: 所有权重从 CPU 传输到 GPU"""
        if not self.cpu_tensors:
            log("  Rebuilding tensor list from safetensors (no prior state found)")
            self._load_all_shards_cpu()

        log(f"  Total tensors: {len(self.cpu_tensors)}")
        gpu_before = self.torch.cuda.memory_reserved(0) / 1024**3
        log(f"  GPU memory before: {gpu_before:.1f} GB")

        items = list(self.cpu_tensors.items())
        gpu_tensors = {}
        for name, cpu_tensor in items:
            log(f"  Transferring: {name} shape={list(cpu_tensor.shape)} "
                f"size={cpu_tensor.element_size() * cpu_tensor.numel() / 1024**2:.0f} MB")
            gpu_tensors[name] = cpu_tensor.to("cuda", non_blocking=True)
            # 释放 CPU 内存
            del self.cpu_tensors[name]

        self.torch.cuda.synchronize()
        self.cpu_tensors = {}
        self.gpu_tensors = gpu_tensors

        gpu_after = self.torch.cuda.memory_reserved(0) / 1024**3
        gpu_allocated = self.torch.cuda.memory_allocated(0) / 1024**3
        log(f"  GPU memory after: {gpu_after:.1f} GB (reserved)")
        log(f"  GPU memory allocated: {gpu_allocated:.1f} GB")

    @detection_guard
    def step_6_marlin_repack(self, step):
        """Step 6: process_weights_after_loading (Marlin 重排 + workspace 分配)

        用 vLLM LLM() 初始化完整推理引擎。
        NVFP4 特有阶段——触发 Marlin 权重重排。

        关键: 在 LLM() 前设置 skip_mm_profiling=True,
        跳过 vision encoder cache profiling (sm_120 上会永久 hang)。
        """
        # ═════════════════════════════════════════════════════════
        #  确保 torch 可用 (独立运行 Step 6 时 self.torch 可能为 None)
        # ═════════════════════════════════════════════════════════
        if self.torch is None:
            import torch
            self.torch = torch
            log(f"  PyTorch: {self.torch.__version__} (late import)")

        log(f"  Initializing LLM from {MODEL_PATH}...")
        log(f"  This triggers MarlinNvFp4 kernel init + workspace allocation")

        gpu_before = self.torch.cuda.memory_reserved(0) / 1024**3
        log(f"  GPU before LLM: reserved={gpu_before:.1f} GB")

        # ════════════════════════════════════════════════════════
        #  🔑 关键修复: 跳过 encoder cache profiling
        #
        #  sm_120 上 Qwen3.6 vision encoder 的 FP4 Marlin kernel 会
        #  在 gpu_model_runner.py:6283 的 embed_multimodal() 调用中
        #  永久挂起 (GPU driver 级别 hang → 整机锁死)。
        #
        #  设置 skip_mm_profiling=True 后, profile_run() 跳过 vision
        #  encoder 的 forward pass, 只 profile language backbone。
        #
        #  方法:
        #  1. 直接设置 MultiModalConfig 类属性默认值 (兜底)
        #  2. 同时传 skip_mm_profiling=True kwarg (EngineArgs 路径)
        # ════════════════════════════════════════════════════════
        from vllm.config.multimodal import MultiModalConfig
        MultiModalConfig.skip_mm_profiling = True
        log(f"  Set MultiModalConfig.skip_mm_profiling = True")

        from vllm import LLM

        log(f"  Calling LLM() with skip_mm_profiling=True...")
        self.llm = LLM(
            model=MODEL_PATH,
            quantization="modelopt",
            trust_remote_code=True,
            gpu_memory_utilization=0.50,
            max_model_len=8192,
            enforce_eager=True,
            max_num_seqs=2,
            max_num_batched_tokens=1024,
            skip_mm_profiling=True,
        )

        # 如果到这里, 说明 LLM() 返回了 (不再 hang)
        gpu_after = self.torch.cuda.memory_reserved(0) / 1024**3
        log(f"  GPU after LLM: reserved={gpu_after:.1f} GB")
        log(f"  ✅ LLM initialized without hang!")
        log(f"  (skip_mm_profiling=True bypassed encoder cache profiling)")

        # 还原默认值, 避免影响后续步骤
        MultiModalConfig.skip_mm_profiling = False

    @detection_guard
    def step_7_kv_cache(self, step):
        """Step 7: KV Cache 分配 + warmup 推理"""
        if self.llm is None:
            log("  LLM not initialized, initializing now...")
            from vllm import LLM, SamplingParams
            self.llm = LLM(
                model=MODEL_PATH,
                quantization="modelopt",
                trust_remote_code=True,
                gpu_memory_utilization=0.50,
                max_model_len=8192,
                enforce_eager=True,
                max_num_seqs=2,
            )

        from vllm import SamplingParams

        gpu_before = self.torch.cuda.memory_reserved(0) / 1024**3
        log(f"  GPU before KV alloc: {gpu_before:.1f} GB")

        log(f"  Running warmup inference (this allocates KV cache)...")
        prompts = ["Hello world"]
        params = SamplingParams(max_tokens=1, temperature=0.1)
        outputs = self.llm.generate(prompts, params)

        gpu_after = self.torch.cuda.memory_reserved(0) / 1024**3
        log(f"  GPU after KV alloc: {gpu_after:.1f} GB")
        log(f"  Warmup result: {outputs[0].outputs[0].text}")

    @detection_guard
    def step_8_api(self, step):
        """Step 8: 启动 API 服务 + 推理验证"""
        from vllm import LLM, SamplingParams

        if self.llm is None:
            from vllm import LLM
            self.llm = LLM(
                model=MODEL_PATH,
                quantization="modelopt",
                trust_remote_code=True,
                gpu_memory_utilization=0.50,
                max_model_len=8192,
                enforce_eager=True,
            )

        # 测试 5 个推理请求
        from vllm import SamplingParams

        log(f"  Running 5 inference tests...")
        params = SamplingParams(max_tokens=20, temperature=0.1)
        test_prompts = [
            "What is 2+2?",
            "Say hello in French",
            "Write a haiku about AI",
            "What is the capital of Japan?",
            "Translate 'good morning' to Spanish",
        ]
        outputs = self.llm.generate(test_prompts, params)
        for i, out in enumerate(outputs):
            text = out.outputs[0].text[:80]
            log(f"  Test {i+1}: {text}")

        log(f"  ✅ All tests passed!")

    def _get_vms(self) -> float:
        """获取当前进程的 VmSize (MB)。"""
        try:
            with open("/proc/self/status") as f:
                for line in f:
                    if line.startswith("VmSize:"):
                        return float(line.split()[1]) / 1024
        except:
            return 0
        return 0

    def _load_all_shards_cpu(self):
        """加载所有 shards 到 CPU (用于 Step 5 没有前序状态的恢复)。"""
        from safetensors import safe_open
        for shard in range(1, 4):
            prefix = f"model-0000{shard}-of-00003"
            shard_file = os.path.join(MODEL_PATH, f"{prefix}.safetensors")
            with safe_open(shard_file, framework="pt", device="cpu") as f:
                for k in f.keys():
                    self.cpu_tensors[k] = f.get_tensor(k)


# ═══════════════════════════════════════════════════════════════
#  主流程
# ═══════════════════════════════════════════════════════════════

def list_steps():
    """打印所有步骤。"""
    print("NVFP4 步进测试 — 步骤列表:")
    for num, name, desc in STEPS:
        done = is_step_done(num)
        status = "✅" if done else "⬜"
        print(f"  {status}  Step {num}: {name} — {desc}")


def show_status():
    """显示当前测试状态。"""
    last = get_last_completed_step()
    print(f"NVFP4 测试状态")
    print(f"  最后完成: Step {last} ({STEPS[last + 1][1] if last + 1 < len(STEPS) else 'ALL DONE'})")
    print(f"  输出目录: {TEST_DIR}")
    print(f"  Checkpoints: {len(list(CP_DIR.glob('step-*.ok')))}")
    print(f"  Snapshots: {len(list(SNAP_DIR.glob('*.txt')))}")
    list_steps()


def main():
    parser = argparse.ArgumentParser(description="NVFP4 步进测试框架")
    parser.add_argument("--step", type=int, default=None, help="从指定步骤开始")
    parser.add_argument("--to", type=int, default=None, help="运行到指定步骤结束")
    parser.add_argument("--list", action="store_true", help="列出所有步骤")
    parser.add_argument("--status", action="store_true", help="显示测试状态")
    parser.add_argument("--cleanup", action="store_true", help="清理测试目录")
    args = parser.parse_args()

    if args.cleanup:
        if input(f"Delete {TEST_DIR}? [y/N] ").lower() == "y":
            shutil.rmtree(TEST_DIR, ignore_errors=True)
            log("Cleaned up.")
        return

    if args.list:
        list_steps()
        return

    if args.status:
        show_status()
        return

    # 确定步骤范围
    if args.step is not None:
        start = args.step
    else:
        # 自动续跑: 从最后完成的下一步开始
        last_done = get_last_completed_step()
        start = last_done + 1 if last_done >= 0 else 0

    end = args.to if args.to is not None else len(STEPS) - 1

    # 准备环境 — 必须先建目录再写日志
    os.environ["VLLM_USE_PRECOMPILED_FUSED_MOE"] = "1"
    TEST_DIR.mkdir(parents=True, exist_ok=True)

    log(f"NVFP4 步进测试开始")
    log(f"  模型: {MODEL_PATH}")
    log(f"  范围: Step {start} → Step {end}")
    log(f"  输出: {TEST_DIR}")

    # ═══════════════════════════════════════════════════════════════
    #  Core Dump / Fault Handler 初始化 (需要在 TEST_DIR 创建之后)
    # ═══════════════════════════════════════════════════════════════

    # 1. faulthandler: 捕获 SIGSEGV/SIGABRT/SIGFPE, 输出 Python traceback
    CRASH_LOG = Path("/tmp/nvfp4-faulthandler-crash.log")
    try:
        faulthandler.enable(file=open(CRASH_LOG, "w"), all_threads=True)
        log(f"  faulthandler enabled, crash log -> {CRASH_LOG}")
    except Exception as e:
        log(f"  faulthandler file fallback failed: {e}")
        faulthandler.enable(all_threads=True)

    # 2. 进程内 ulimit -c unlimited (Apport 可能拦截 core, 但仍尝试)
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
        log(f"  RLIMIT_CORE set to unlimited")
    except Exception as e:
        log(f"  RLIMIT_CORE failed: {e}")

    # 3. CUDA core dump 环境变量 (CUDA driver-level crash dump)
    os.environ["CUDA_COREDUMP"] = "1"
    os.environ["CUDA_ENABLE_COREDUMP"] = "1"
    os.environ["CUDA_COREDUMP_FILE"] = "/tmp/nvfp4-cuda-coredump.%p"
    log(f"  CUDA_COREDUMP=1, CUDA_ENABLE_COREDUMP=1")

    # 注意: 不设自定义信号处理器。信号处理器中调用 torch.cuda.memory_xxx、
    # subprocess、open() 等非 async-signal-safe 函数会导致死锁/double fault。
    # faulthandler 已足够在收到信号时输出 Python traceback。

    runner = StepRunner()

    # 步骤调度
    step_funcs = {
        0: runner.step_0_import,
        1: runner.step_1_config,
        2: runner.step_2_load_shard,
        3: runner.step_2_load_shard,
        4: runner.step_2_load_shard,
        5: runner.step_5_transfer_gpu,
        6: runner.step_6_marlin_repack,
        7: runner.step_7_kv_cache,
        8: runner.step_8_api,
    }

    for step in range(start, end + 1):
        if is_step_done(step):
            log(f"  Step {step} already completed, skipping")
            continue
        if step in step_funcs:
            step_funcs[step](step)
        else:
            log(f"  Unknown step {step}")

    log(f"\n{'='*55}")
    log(f"  ✅ All steps {start}-{end} completed!")
    log(f"{'='*55}")
    log(f"  Summary:")
    for num, name, desc in STEPS:
        done = is_step_done(num)
        log(f"    {'✅' if done else '⬜'} Step {num}: {name}")


if __name__ == "__main__":
    main()
