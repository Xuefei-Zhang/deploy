#!/usr/bin/env python3
"""
model-deploy E2E Test Framework
================================

模型部署端到端测试的标准化框架。每个模型用一个 YAML 配置文件描述其硬件需求、
部署参数、测试用例和 offload 策略。框架自动执行三步流程：

  Step 1 — 硬件资源校验
  Step 2 — 模型启动 → E2E 测试 (OpenAI API)
  Step 3 — Offload 停止

用法:
  # 测试单个模型
  python3 e2e-test.py --profile vllm-prod

  # 测试所有模型 (串行，互斥端口自动处理)
  python3 e2e-test.py --all

  # 只做 Step 1 + Step 2 (不做 offload，方便调试)
  python3 e2e-test.py --profile vllm-prod --steps 1-2

  # 只做 Step 3 (offload)
  python3 e2e-test.py --profile vllm-prod --steps 3

  # 跳过硬件校验直接测试
  python3 e2e-test.py --profile vllm-prod --skip-hardware

  # 输出 JSON 报告
  python3 e2e-test.py --profile vllm-prod --json report.json
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import dataclasses
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional

# ─── 路径 ─────────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).parent.resolve()
CONFIG_DIR = SCRIPT_DIR / "e2e-test-config"
PROJECT_ROOT = Path.home() / "deploy"


# ═══════════════════════════════════════════════════════════════
#  数据模型
# ═══════════════════════════════════════════════════════════════

@dataclass
class TestExpectation:
    """测试期望值"""
    non_empty: bool = False
    contains: list[str] = field(default_factory=list)
    has_tool_calls: bool = False


@dataclass
class TestCase:
    """单个测试用例"""
    name: str
    description: str
    request: dict
    expect: TestExpectation


@dataclass
class HardwareCheck:
    """硬件校验需求"""
    min_gpu_memory_gb: float
    min_gpu_count: int
    required_ports: list[int]
    dependencies: list[dict]


@dataclass
class DeployConfig:
    """部署配置"""
    engine: str
    model_path: str
    port: int
    venv: Optional[str] = None
    served_model_name: Optional[str] = None
    chat_template: Optional[str] = None
    proxy: Optional[dict] = None
    args: dict = field(default_factory=dict)
    # 2026-10-19: profile 声明的环境变量（e2e 框架自拉起的进程读不到
    # systemd unit 里的 Environment=）。目前唯一用途:
    # SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN=1 —— context_length 高于
    # checkpoint 原生 max_position_embeddings 时必需的放行开关
    # （只放行长度，不提供 YaRN；YaRN 走 args.json-model-override-args）。
    env: dict = field(default_factory=dict)
    timeout_seconds: int = 180


@dataclass
class OffloadConfig:
    """Offload 配置"""
    stop_systemd_service: Optional[str] = None
    wait_seconds: int = 10
    verify_port_freed: bool = True
    force_kill_pattern: Optional[str] = None


@dataclass
class FailSafeConfig:
    """Fail-safe 配置: 测试前停生产，测试后恢复"""
    enabled: bool = False
    stop_systemd_service: Optional[str] = None
    stop_force_kill_pattern: Optional[str] = None
    restore_systemd_service: Optional[str] = None
    restore_wait_seconds: int = 300


@dataclass
class ProfileConfig:
    """完整的模型 profile 配置"""
    name: str
    description: str
    hardware: HardwareCheck
    deploy: DeployConfig
    tests: dict
    offload: OffloadConfig
    fail_safe: FailSafeConfig = field(default_factory=FailSafeConfig)


@dataclass
class TestResult:
    """单个测试结果"""
    name: str
    passed: bool
    error: Optional[str] = None
    duration: float = 0.0
    details: Optional[dict] = None


@dataclass
class StepResult:
    """单步执行结果"""
    step: int
    name: str
    passed: bool
    error: Optional[str] = None
    duration: float = 0.0
    details: Optional[dict] = None
    sub_results: list[TestResult] = field(default_factory=list)


@dataclass
class E2EResult:
    """完整 E2E 测试结果"""
    profile: str
    timestamp: str
    overall_passed: bool
    steps: list[StepResult]
    total_duration: float
    config_path: str


# ═══════════════════════════════════════════════════════════════
#  配置加载
# ═══════════════════════════════════════════════════════════════

def _resolve_path(path_str: str) -> str:
    """解析路径中的 ~ 和环境变量"""
    return os.path.expanduser(os.path.expandvars(path_str))


def _load_yaml():
    """动态导入 YAML (支持没有 pyyaml 时的 fallback)"""
    try:
        import yaml
        return yaml
    except ImportError:
        print("ERROR: PyYAML required. Install: pip install pyyaml", file=sys.stderr)
        sys.exit(1)


def load_profile_config(profile_name: str) -> ProfileConfig:
    """从 YAML 加载 profile 配置。

    搜索顺序:
    1. 集中目录: e2e-test-config/<name>.yaml
    2. 子目录:   <name>/e2e-test.yaml (分布式)
    """
    yaml = _load_yaml()

    # 搜索路径
    search_paths = [
        CONFIG_DIR / f"{profile_name}.yaml",
        CONFIG_DIR / f"{profile_name}.yml",
        PROJECT_ROOT / profile_name / "e2e-test.yaml",
        PROJECT_ROOT / profile_name / "e2e-test.yml",
    ]

    config_path = None
    for sp in search_paths:
        if sp.exists():
            config_path = sp
            break

    if config_path is None:
        print(f"ERROR: Config not found for profile '{profile_name}'", file=sys.stderr)
        print(f"  Searched:", file=sys.stderr)
        for sp in search_paths:
            print(f"    - {sp}", file=sys.stderr)
        print(f"  Available profiles: {list_available_profiles()}", file=sys.stderr)
        sys.exit(1)

    with open(config_path) as f:
        raw = yaml.safe_load(f)

    # 解析硬件配置
    hw = raw.get("hardware", {})
    hardware = HardwareCheck(
        min_gpu_memory_gb=hw.get("min_gpu_memory_gb", 0),
        min_gpu_count=hw.get("min_gpu_count", 1),
        required_ports=hw.get("required_ports", []),
        dependencies=hw.get("dependencies", []),
    )

    # 解析部署配置
    dep = raw.get("deploy", {})
    deploy = DeployConfig(
        engine=dep.get("engine", "vllm"),
        model_path=_resolve_path(dep.get("model_path", "")),
        port=dep.get("port", 9070),
        venv=_resolve_path(dep.get("venv")) if dep.get("venv") else None,
        served_model_name=dep.get("served_model_name"),
        chat_template=_resolve_path(dep.get("chat_template")) if dep.get("chat_template") else None,
        proxy=dep.get("proxy"),
        args=dep.get("args", {}),
        env={str(k): str(v) for k, v in (dep.get("env") or {}).items()},
        timeout_seconds=dep.get("timeout_seconds", 180),
    )

    # 解析测试用例
    tests = {}
    for api_type in ["openai_chat", "anthropic_messages"]:
        cases = []
        for tc in raw.get("tests", {}).get(api_type, []):
            expect = tc.get("expect", {})
            cases.append(TestCase(
                name=tc["name"],
                description=tc.get("description", ""),
                request=tc["request"],
                expect=TestExpectation(
                    non_empty=expect.get("non_empty", False),
                    contains=expect.get("contains", []),
                    has_tool_calls=expect.get("has_tool_calls", False),
                ),
            ))
        tests[api_type] = cases

    # 解析 offload 配置
    off = raw.get("offload", {})
    offload = OffloadConfig(
        stop_systemd_service=off.get("stop_systemd_service"),
        wait_seconds=off.get("wait_seconds", 10),
        verify_port_freed=off.get("verify_port_freed", True),
        force_kill_pattern=off.get("force_kill_pattern"),
    )

    # 解析 fail_safe 配置
    fs = raw.get("fail_safe", {})
    fail_safe = FailSafeConfig(
        enabled=fs.get("enabled", False),
        stop_systemd_service=fs.get("stop_systemd_service"),
        stop_force_kill_pattern=fs.get("stop_force_kill_pattern"),
        restore_systemd_service=fs.get("restore_systemd_service"),
        restore_wait_seconds=fs.get("restore_wait_seconds", 300),
    )

    return ProfileConfig(
        name=raw.get("name", profile_name),
        description=raw.get("description", ""),
        hardware=hardware,
        deploy=deploy,
        tests=tests,
        offload=offload,
        fail_safe=fail_safe,
    )


def list_available_profiles() -> list[str]:
    """列出所有可用 profile (从集中目录 + 子目录自动发现)"""
    profiles = set()

    # 集中目录
    if CONFIG_DIR.exists():
        for f in sorted(CONFIG_DIR.iterdir()):
            if f.suffix in (".yaml", ".yml"):
                profiles.add(f.stem)

    # 子目录发现: 每个 ~/deploy/xxx-prod 下如果有 e2e-test.yaml
    if PROJECT_ROOT.exists():
        for d in sorted(PROJECT_ROOT.iterdir()):
            if d.is_dir():
                for ext in (".yaml", ".yml"):
                    if (d / f"e2e-test{ext}").exists():
                        profiles.add(d.name)

    return sorted(profiles)


def discover_local_configs() -> dict[str, Path]:
    """发现各个模型子目录中的本地配置"""
    configs = {}
    if not PROJECT_ROOT.exists():
        return configs
    for d in sorted(PROJECT_ROOT.iterdir()):
        if d.is_dir() and d.name.endswith("-prod"):
            for ext in (".yaml", ".yml"):
                p = d / f"e2e-test{ext}"
                if p.exists():
                    configs[d.name] = p
    return configs


# ═══════════════════════════════════════════════════════════════
#  Step 1: 硬件资源校验
# ═══════════════════════════════════════════════════════════════

def _run_cmd(cmd: list[str], timeout: int = 10, env: Optional[dict] = None) -> subprocess.CompletedProcess:
    """运行命令并返回结果"""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, -1, "", f"Command not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, -1, "", f"Timeout after {timeout}s")


def check_gpu_memory(min_gb: float, min_count: int) -> tuple[bool, Optional[str], dict]:
    """检查 GPU 显存是否满足最低要求。返回 (ok, error, details)。"""
    result = _run_cmd([
        "nvidia-smi", "--query-gpu=index,name,memory.total,memory.free",
        "--format=csv,noheader,nounits"
    ])

    if result.returncode != 0:
        return False, f"nvidia-smi failed: {result.stderr[:200]}", {}

    lines = result.stdout.strip().split("\n")
    gpus = []
    for line in lines:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 4:
            try:
                gpus.append({
                    "index": int(parts[0]),
                    "name": parts[1],
                    "memory_total_mb": float(parts[2]),
                    "memory_free_mb": float(parts[3]),
                })
            except (ValueError, IndexError):
                continue

    if len(gpus) < min_count:
        return False, (
            f"Need {min_count} GPU(s), found {len(gpus)}"
        ), {"gpus": gpus}

    need_mb = min_gb * 1024
    available_mb = max(g["memory_free_mb"] for g in gpus) if gpus else 0

    if available_mb < need_mb:
        return False, (
            f"Insufficient GPU memory: need {min_gb:.1f} GB ({need_mb:.0f} MB), "
            f"best available GPU has {available_mb:.0f} MB free"
        ), {"gpus": gpus, "required_mb": need_mb, "available_mb": available_mb}

    return True, None, {
        "gpus": gpus,
        "required_mb": need_mb,
        "available_mb": available_mb,
    }


def check_port(port: int) -> tuple[bool, Optional[str]]:
    """检查端口是否可用。返回 (free, error)。"""
    # 使用 -H (no header) 避免表头被误判为端口占用
    result = _run_cmd(["ss", "-tlnpH", f"sport = :{port}"])
    if result.returncode != 0:
        # ss not available or old version without -H, filter header manually
        result = _run_cmd(["ss", "-tlnp", f"sport = :{port}"])
        lines = [l for l in result.stdout.split("\n") if "LISTEN" in l]
        if lines:
            return False, f"Port {port} is in use"
    else:
        # ss -H 成功，直接检查输出是否为空
        if result.stdout.strip():
            return False, f"Port {port} is in use"
    return True, None


def check_dependency(dep: dict, env: Optional[dict] = None) -> tuple[bool, Optional[str]]:
    """检查单个依赖是否可用。

    支持三种模式:
    1. command 是 PATH 中的命令 (shutil.which)
    2. command 是文件路径 (os.path.isfile)
    3. check 命令直接验证 (跳过 command 检查)

    如果提供了 env (来自 venv)，check 命令会使用该环境运行。
    """
    command = dep.get("command", "")
    hint = dep.get("hint", "")
    check_cmd = dep.get("check")

    # 模式 3: 如果有 check 命令，用它做主要验证
    if check_cmd:
        result = _run_cmd(check_cmd.split(), timeout=10, env=env)
        if result.returncode != 0:
            err = result.stderr[:100] if result.stderr else "exit code != 0"
            msg = f"Dependency check failed for '{command}': {err}"
            if hint:
                msg += f" — {hint}"
            return False, msg
        return True, None

    if not command:
        return True, None

    # 模式 1: PATH 查找 (如果有 env, 也检查 env 中的 PATH)
    if shutil.which(command):
        return True, None

    # 模式 2: 文件路径查找
    expanded = os.path.expanduser(command)
    if os.path.isfile(expanded):
        return True, None

    msg = f"Missing dependency: '{command}'"
    if hint:
        msg += f" — {hint}"
    return False, msg


def run_step1_hardware(config: ProfileConfig) -> StepResult:
    """Step 1: 硬件资源校验"""
    start = time.time()
    errors = []
    details = {}

    # 1.1 检查 GPU 显存
    gpu_ok, gpu_err, gpu_details = check_gpu_memory(
        config.hardware.min_gpu_memory_gb,
        config.hardware.min_gpu_count,
    )
    details["gpu"] = {"ok": gpu_ok, "details": gpu_details}
    if not gpu_ok:
        errors.append(gpu_err)

    # 1.2 检查端口
    ports_status = {}
    for port in config.hardware.required_ports:
        port_free, port_err = check_port(port)
        ports_status[str(port)] = {"free": port_free}
        if not port_free:
            errors.append(port_err)
    details["ports"] = ports_status
    # 1.3 检查依赖 (使用 venv 环境)
    deps_env = _source_venv(config.deploy.venv) if config.deploy.venv else None
    deps_status = {}
    for dep in config.hardware.dependencies:
        dep_ok, dep_err = check_dependency(dep, env=deps_env)
        deps_status[dep.get("command", "?")] = {"ok": dep_ok}
        if not dep_ok:
            errors.append(dep_err)
    details["dependencies"] = deps_status

    # 1.4 检查模型文件是否存在
    model_path = config.deploy.model_path
    model_exists = os.path.exists(_resolve_path(model_path))
    details["model_path"] = {"path": model_path, "exists": model_exists}
    if not model_exists:
        errors.append(f"Model path does not exist: {model_path}")

    duration = time.time() - start
    passed = len(errors) == 0
    return StepResult(
        step=1,
        name="hardware_check",
        passed=passed,
        error="; ".join(errors) if errors else None,
        duration=duration,
        details=details,
    )


# ═══════════════════════════════════════════════════════════════
#  Step 2: 模型启动 + E2E 测试
# ═══════════════════════════════════════════════════════════════

def build_vllm_command(config: DeployConfig) -> list[str]:
    """构建 vLLM serve 命令"""
    cmd = [
        "vllm", "serve", config.model_path,
        "--host", "0.0.0.0",
        "--port", str(config.port),
        "--trust-remote-code",
    ]

    # 处理 args dict 中的每个参数
    args = config.args
    for key, value in args.items():
        flag = f"--{key}"
        if isinstance(value, bool):
            if value:
                cmd.append(flag)
        elif isinstance(value, (int, float)):
            cmd.extend([flag, str(value)])
        elif isinstance(value, str):
            # 特殊处理 JSON 字符串参数 (如 rope-scaling)
            if value.startswith("{") or value.startswith("["):
                cmd.extend([flag, value])
            else:
                cmd.extend([flag, value])
        elif isinstance(value, dict):
            cmd.extend([flag, json.dumps(value)])

    if config.served_model_name:
        cmd.extend(["--served-model-name", config.served_model_name])
    if config.chat_template:
        cmd.extend(["--chat-template", config.chat_template])

    return cmd


def build_freetoken_command(config: DeployConfig) -> list[str]:
    """构建 FreeToken ft serve 命令"""
    cmd = [
        "ft", "serve", "--model-path", config.model_path,
        "--host", "0.0.0.0",
        "--port", str(config.port),
    ]

    # 处理 args dict 中的每个参数
    args = config.args
    for key, value in args.items():
        flag = f"--{key}"
        if isinstance(value, bool):
            if value:
                cmd.append(flag)
        elif isinstance(value, (int, float)):
            cmd.extend([flag, str(value)])
        elif isinstance(value, str):
            cmd.extend([flag, value])
        elif isinstance(value, dict):
            cmd.extend([flag, json.dumps(value)])

    if config.served_model_name:
        cmd.extend(["--served-model-name", config.served_model_name])

    return cmd


def build_sglang_command(config: DeployConfig) -> list[str]:
    """构建 SGLang sglang serve 命令"""
    cmd = [
        "sglang", "serve", "--model-path", config.model_path,
        "--host", "0.0.0.0",
        "--port", str(config.port),
    ]

    # 处理 args dict 中的每个参数
    args = config.args
    for key, value in args.items():
        flag = f"--{key}"
        if isinstance(value, bool):
            if value:
                cmd.append(flag)
        elif isinstance(value, (int, float)):
            cmd.extend([flag, str(value)])
        elif isinstance(value, str):
            cmd.extend([flag, value])
        elif isinstance(value, dict):
            cmd.extend([flag, json.dumps(value)])

    if config.served_model_name:
        cmd.extend(["--served-model-name", config.served_model_name])

    return cmd


def build_llama_command(config: DeployConfig) -> list[str]:
    """构建 llama-server 命令"""
    llama_server = shutil.which("llama-server")
    if not llama_server:
        llama_server = str(
            Path.home() / "3rd/llm_inference/llama.cpp/build_release/bin/llama-server"
        )

    cmd = [
        llama_server,
        "--model", config.model_path,
        "--host", "0.0.0.0",
        "--port", str(config.port),
    ]

    for key, value in config.args.items():
        flag = f"--{key}"
        if isinstance(value, bool):
            if value:
                cmd.append(flag)
        elif isinstance(value, (int, float)):
            cmd.extend([flag, str(value)])
        elif isinstance(value, str):
            cmd.extend([flag, value])

    return cmd


def build_deploy_command(config: DeployConfig) -> list[str]:
    """根据 engine 类型构建部署命令"""
    if config.engine == "basalt":
        return ["bash", config.args["start-script"]]
    if config.engine == "llama-server":
        return build_llama_command(config)
    elif config.engine == "vllm":
        return build_vllm_command(config)
    elif config.engine == "freetoken":
        return build_freetoken_command(config)
    elif config.engine == "sglang":
        return build_sglang_command(config)
    else:
        raise ValueError(f"Unknown engine: {config.engine}")


def _source_venv(venv_path: str) -> dict[str, str]:
    """获取虚拟环境的 env vars"""
    env = os.environ.copy()
    if venv_path:
        bin_dir = os.path.join(venv_path, "bin")
        if os.path.isdir(bin_dir):
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            env["VIRTUAL_ENV"] = venv_path
    return env


def start_model(config: DeployConfig) -> tuple[Optional[subprocess.Popen], Optional[str]]:
    """启动模型服务。返回 (process, error)。"""
    cmd = build_deploy_command(config)

    # 对于 vLLM，需要额外的环境变量
    env = _source_venv(config.venv) if config.venv else os.environ.copy()
    if config.engine == "vllm":
        env["VLLM_USE_PRECOMPILED_FUSED_MOE"] = "1"
    if config.engine == "freetoken" and config.venv:
        # CUDA JIT needs libnvrtc-builtins.so.13.0 from the venv
        env["LD_LIBRARY_PATH"] = os.path.join(
            os.path.expanduser(config.venv),
            "lib/python3.12/site-packages/nvidia/cu13/lib",
        ) + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    # profile 声明的 env（见 DeployConfig.env）：加在最后，profile 的意图
    # 覆盖上面的缺省值，但不覆盖调用者继承的环境（不存在同名冲突时无影响）。
    env.update(config.env)

    log_path = Path(f"/tmp/e2e-test-{config.engine}-{config.port}.log")
    try:
        log_fd = open(log_path, "w")
        process = subprocess.Popen(
            cmd,
            stdout=log_fd,
            stderr=subprocess.STDOUT,
            env=env,
            preexec_fn=os.setsid  # 创建进程组，方便后续 kill
        )
        return process, None
    except Exception as e:
        return None, str(e)


def start_proxy(config: DeployConfig) -> tuple[Optional[subprocess.Popen], Optional[str]]:
    """启动 proxy 层 (cc-switch)。返回 (process, error)。"""
    proxy_cfg = config.proxy or {}
    if not proxy_cfg.get("enabled", False):
        return None, None  # 没有 proxy 层

    proxy_type = proxy_cfg.get("type", "cc-switch")
    proxy_port = proxy_cfg.get("port", 15721)

    if proxy_type == "cc-switch":
        cc_switch_path = str(PROJECT_ROOT / "proxy-switch" / "cc-switch-proxy.py")
        if not os.path.exists(cc_switch_path):
            cc_switch_path = str(PROJECT_ROOT / "vllm-prod" / "cc-switch-proxy.py")

        cmd = [
            sys.executable, cc_switch_path,
            "--port", str(proxy_port),
            "--upstream", f"http://localhost:{config.port}",
        ]
        log_path = Path(f"/tmp/e2e-test-proxy-{proxy_port}.log")
        try:
            log_fd = open(log_path, "w")
            process = subprocess.Popen(
                cmd,
                stdout=log_fd,
                stderr=subprocess.STDOUT,
                preexec_fn=os.setsid
            )
            return process, None
        except Exception as e:
            return None, str(e)
    elif proxy_type == "litellm":
        proxy_port = proxy_cfg.get("port", 15721)
        start_script = str(PROJECT_ROOT / "proxy-switch" / "start-litellm.sh")
        if not os.path.exists(start_script):
            return None, f"LiteLLM start script not found: {start_script}"
        cmd = [
            "bash", start_script,
            "--port", str(proxy_port),
            "--force",
        ]
        log_path = Path(f"/tmp/e2e-test-litellm-{proxy_port}.log")
        try:
            log_fd = open(log_path, "w")
            process = subprocess.Popen(
                cmd,
                stdout=log_fd,
                stderr=subprocess.STDOUT,
                preexec_fn=os.setsid
            )
            return process, None
        except Exception as e:
            return None, str(e)
    else:
        return None, f"Unknown proxy type: {proxy_type}"


def wait_for_model(port: int, timeout: int, label: str = "model", engine: str = "") -> tuple[bool, str]:
    """等待模型服务就绪，通过轮询 /v1/models。"""
    import urllib.request
    start_ts = time.time()
    while (time.time() - start_ts) < timeout:
        try:
            req = urllib.request.Request(f"http://localhost:{port}/v1/models", method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                ready = resp.status == 200
                if ready and engine == "basalt":
                    ready = any(m.get("owned_by") == "basalt" and
                                (m.get("status") or {}).get("value") == "loaded"
                                for m in json.load(resp).get("data", []))
                if ready:
                    elapsed = int(time.time() - start_ts)
                    return True, f"{label} ready on :{port} in {elapsed}s"
        except Exception:
            pass
        time.sleep(2)
    return False, f"{label} timeout after {timeout}s on :{port}"


def wait_for_proxy(port: int, timeout: int = 30, api_key: str = "sk-litellm-proxy") -> tuple[bool, str]:
    """等待 proxy 层就绪。"""
    import urllib.request
    start_ts = time.time()
    while (time.time() - start_ts) < timeout:
        try:
            req = urllib.request.Request(f"http://localhost:{port}/v1/models", method="GET")
            req.add_header("Authorization", f"Bearer {api_key}")
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status == 200:
                    elapsed = int(time.time() - start_ts)
                    return True, f"Proxy ready on :{port} in {elapsed}s"
        except Exception:
            pass
        time.sleep(1)
    return False, f"Proxy timeout after {timeout}s on :{port}"


def run_single_test(tc: TestCase, api_base: str, api_key: str, model_name: str) -> TestResult:
    """运行单个 OpenAI API 测试用例。

    使用 openai Python SDK。如果 SDK 不可用，则回退到 httpx 请求。
    """
    start = time.time()
    try:
        # 优先使用 openai SDK
        try:
            from openai import OpenAI
            client = OpenAI(base_url=api_base, api_key=api_key)
            is_stream = tc.request.get("stream", False)

            # 构建请求参数
            kwargs = {
                "model": model_name,
                "messages": tc.request["messages"],
                "max_tokens": tc.request.get("max_tokens", 50),
                "stream": is_stream,
                "temperature": 0.1,  # 低 temperature 使输出稳定
            }

            # 添加 tools 参数 (如果测试用例中有)
            if "tools" in tc.request:
                kwargs["tools"] = tc.request["tools"]

            if is_stream:
                collected = ""
                has_tool_calls = False
                stream = client.chat.completions.create(**kwargs)
                for chunk in stream:
                    if chunk.choices:
                        delta = chunk.choices[0].delta
                        if delta.content:
                            collected += delta.content
                        reasoning = getattr(delta, 'reasoning', None)
                        if reasoning:
                            collected += reasoning
                        if delta.tool_calls:
                            has_tool_calls = True
                content = collected if collected else None
            else:
                response = client.chat.completions.create(**kwargs)
                choice = response.choices[0]
                content = choice.message.content
                has_tool_calls = bool(choice.message.tool_calls)

        except ImportError:
            # openai SDK 不可用，回退到 httpx
            import httpx
            is_stream = tc.request.get("stream", False)
            payload = {
                "model": model_name,
                "messages": tc.request["messages"],
                "max_tokens": tc.request.get("max_tokens", 50),
                "stream": is_stream,
                "temperature": 0.1,
            }
            if "tools" in tc.request:
                payload["tools"] = tc.request["tools"]

            with httpx.Client(base_url=api_base, timeout=60) as client:
                if is_stream:
                    collected = ""
                    has_tool_calls = False
                    with client.stream("POST", "/chat/completions",
                                       json=payload,
                                       headers={"Authorization": f"Bearer {api_key}"}) as resp:
                        for line in resp.iter_lines():
                            if line.startswith("data: ") and line != "data: [DONE]":
                                try:
                                    chunk = json.loads(line[6:])
                                    if chunk["choices"][0]["delta"].get("content"):
                                        collected += chunk["choices"][0]["delta"]["content"]
                                    reasoning = chunk["choices"][0]["delta"].get("reasoning")
                                    if reasoning:
                                        collected += reasoning
                                    if chunk["choices"][0]["delta"].get("tool_calls"):
                                        has_tool_calls = True
                                except (json.JSONDecodeError, KeyError, IndexError):
                                    pass
                    content = collected if collected else None
                else:
                    resp = client.post(
                        "/chat/completions",
                        json=payload,
                        headers={"Authorization": f"Bearer {api_key}"}
                    )
                    data = resp.json()
                    choice = data["choices"][0]
                    content = choice["message"].get("content")
                    has_tool_calls = bool(choice["message"].get("tool_calls"))

        # 验证结果
        errors = []
        if tc.expect.non_empty and not content and not has_tool_calls:
            errors.append("Response was empty")

        if tc.expect.contains:
            if content:
                found = [kw for kw in tc.expect.contains if kw in content]
                if not found and not has_tool_calls:
                    errors.append(f"Expected keywords {tc.expect.contains} not found in response")
            else:
                errors.append(f"No content to check for keywords {tc.expect.contains}")

        if tc.expect.has_tool_calls and not has_tool_calls:
            errors.append("Expected tool calls but none were made")

        duration = time.time() - start
        return TestResult(
            name=tc.name,
            passed=len(errors) == 0,
            error="; ".join(errors) if errors else None,
            duration=duration,
            details={
                "response_preview": (content[:200] if content else None),
                "has_tool_calls": has_tool_calls,
            },
        )

    except Exception as e:
        duration = time.time() - start
        return TestResult(
            name=tc.name,
            passed=False,
            error=str(e),
            duration=duration,
        )


def run_anthropic_test(tc: TestCase, api_base: str, api_key: str) -> TestResult:
    """运行单个 Anthropic API 测试用例 (通过 proxy 层的 /v1/messages)。"""
    start = time.time()
    try:
        import httpx
        payload = {
            "model": tc.request["model"],
            "messages": tc.request["messages"],
            "max_tokens": tc.request.get("max_tokens", 50),
        }

        with httpx.Client(base_url=api_base, timeout=60) as client:
            resp = client.post(
                "/v1/messages",
                json=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                }
            )
            data = resp.json()
            data = resp.json()
            content = None
            for block in data.get("content", []):
                if block.get("type") == "text":
                    content = block.get("text")
                    break

            errors = []
            if tc.expect.non_empty and not content:
                errors.append("Anthropic response was empty")

            if tc.expect.contains and content:
                found = [kw for kw in tc.expect.contains if kw in content]
                if not found:
                    errors.append(f"Expected keywords {tc.expect.contains} not found")

            duration = time.time() - start
            return TestResult(
                name=tc.name,
                passed=len(errors) == 0,
                error="; ".join(errors) if errors else None,
                duration=duration,
                details={"response_preview": content[:200] if content else None},
            )

    except Exception as e:
        duration = time.time() - start
        return TestResult(
            name=tc.name,
            passed=False,
            error=str(e),
            duration=duration,
        )


def run_step2_e2e(config: ProfileConfig, no_deploy: bool = False) -> StepResult:
    """Step 2: E2E 测试

    If no_deploy=True, skip model startup and test already-running services
    on the configured ports (live deployment test).
    """
    start = time.time()
    sub_results = []
    errors = []
    model_process = None
    proxy_process = None

    try:
        if no_deploy:
            # ── Live deployment test mode ──
            # Just verify services are up on the configured ports, then run tests

            # 2.1 Verify model is already running
            model_port = config.deploy.port
            model_ready, model_msg = wait_for_model(model_port, 30, label="model", engine=config.deploy.engine)
            if not model_ready:
                return StepResult(step=2, name="e2e_test", passed=False,
                                  error=f"Model not responding on port {model_port}: {model_msg}",
                                  duration=time.time() - start)
            elapsed = time.time() - start
            sub_results.append(TestResult(name="model-already-running", passed=True,
                                          details={"message": model_msg}, duration=elapsed))

            # 2.2 Proxy: readiness-only (--no-deploy never starts or kills the proxy)
            proxy_cfg = config.deploy.proxy or {}
            if proxy_cfg.get("enabled", False):
                proxy_port = proxy_cfg.get("port", 15721)
                proxy_start = time.time()
                proxy_ready, proxy_msg = wait_for_proxy(proxy_port, timeout=15)
                proxy_elapsed = time.time() - proxy_start
                if proxy_ready:
                    sub_results.append(TestResult(name="proxy-already-running", passed=True,
                                                  details={"message": proxy_msg}, duration=proxy_elapsed))
                else:
                    errors.append(f"Proxy not responding on :{proxy_port} (start it before --no-deploy run): {proxy_msg}")
        else:
            # ── Deploy mode: start fresh ──

            # 2.1 Check port availability
            for port in config.hardware.required_ports:
                port_free, port_err = check_port(port)
                if not port_free:
                    errors.append(f"Port {port} occupied before start: {port_err}")
            if errors:
                return StepResult(step=2, name="e2e_test", passed=False,
                                  error="; ".join(errors), duration=time.time() - start)

            # 2.2 Start model
            model_process, err = start_model(config.deploy)
            if err:
                return StepResult(step=2, name="e2e_test", passed=False,
                                  error=f"Failed to start model: {err}", duration=time.time() - start)

            # 2.3 Wait for model ready (track duration)
            startup_start = time.time()
            ready, msg = wait_for_model(config.deploy.port, config.deploy.timeout_seconds, engine=config.deploy.engine)
            if not ready:
                cleanup_process(model_process)
                return StepResult(step=2, name="e2e_test", passed=False,
                                  error=msg, duration=time.time() - start)
            startup_elapsed = time.time() - startup_start
            sub_results.append(TestResult(name="model-startup", passed=True,
                                          details={"message": msg}, duration=startup_elapsed))
            # 2.4 Start proxy (managed lifecycle)
            proxy_cfg = config.deploy.proxy or {}
            if proxy_cfg.get("enabled", False):
                proxy_process, proxy_err = start_proxy(config.deploy)
                if proxy_err:
                    errors.append(f"Failed to start proxy: {proxy_err}")
                else:
                    proxy_port = proxy_cfg.get("port", 15721)
                    proxy_start = time.time()
                    proxy_ready, proxy_msg = wait_for_proxy(proxy_port, timeout=30)
                    if proxy_ready:
                        proxy_elapsed = time.time() - proxy_start
                        sub_results.append(TestResult(name="proxy-health-check", passed=True,
                                                      details={"message": f"proxy started: {proxy_msg}"}, duration=proxy_elapsed))
                    else:
                        errors.append(f"Proxy not responding: {proxy_msg}")

        # ── 2.5 Run OpenAI API tests (shared) ──
        api_base = f"http://localhost:{config.deploy.port}/v1"
        api_key = "sk-vllm-local"
        model_name = config.deploy.served_model_name or os.path.basename(config.deploy.model_path)

        for tc in config.tests.get("openai_chat", []):
            result = run_single_test(tc, api_base, api_key, model_name)
            sub_results.append(result)
            if not result.passed:
                errors.append(f"[openai/{tc.name}] {result.error}")

        # ── 2.5b Also test via proxy (OpenAI API) ──
        proxy_cfg = config.deploy.proxy or {}
        if proxy_cfg.get("enabled", False):
            proxy_port = proxy_cfg.get("port", 15721)
            proxy_ready, _ = wait_for_proxy(proxy_port, timeout=10)
            if proxy_ready:
                proxy_api_base = f"http://localhost:{proxy_port}/v1"
                proxy_api_key = "sk-litellm-proxy"
                for tc in config.tests.get("openai_chat", []):
                    tc_name = f"proxy-{tc.name}"
                    result = run_single_test(tc, proxy_api_base, proxy_api_key, model_name)
                    result.name = tc_name
                    sub_results.append(result)
                    if not result.passed:
                        errors.append(f"[proxy/{tc.name}] {result.error}")
            else:
                errors.append("Proxy not ready, skipping proxy API tests")

        # ── 2.6 Run Anthropic API tests (via proxy) ──
        if proxy_cfg.get("enabled", False) and config.tests.get("anthropic_messages"):
            proxy_port = proxy_cfg.get("port", 15721)
            proxy_ready, _ = wait_for_proxy(proxy_port, timeout=10)
            if proxy_ready:
                anthro_base = f"http://localhost:{proxy_port}"
                anthro_api_key = "sk-litellm-proxy"
                for tc in config.tests.get("anthropic_messages", []):
                    result = run_anthropic_test(tc, anthro_base, anthro_api_key)
                    sub_results.append(result)
                    if not result.passed:
                        errors.append(f"[anthropic/{tc.name}] {result.error}")
            else:
                errors.append("Proxy not ready, skipping Anthropic API tests")

        duration = time.time() - start
        return StepResult(
            step=2,
            name="e2e_test",
            passed=len(errors) == 0,
            error="; ".join(errors) if errors else None,
            duration=duration,
            sub_results=sub_results,
        )

    except Exception as e:
        duration = time.time() - start
        return StepResult(
            step=2, name="e2e_test", passed=False,
            error=str(e), duration=duration, sub_results=sub_results,
        )
    finally:
        if not no_deploy and hasattr(run_step2_e2e, '_should_cleanup') and run_step2_e2e._should_cleanup:
            cleanup_process(model_process)


# ═══════════════════════════════════════════════════════════════
#  Step 3: Offload
# ═══════════════════════════════════════════════════════════════

def cleanup_process(proc: Optional[subprocess.Popen]) -> None:
    """安全地终止一个进程及其子进程。"""
    if proc is None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(pgid, signal.SIGKILL)
            proc.wait(timeout=5)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def stop_systemd_service(service_name: str) -> bool:
    """通过 systemd 停止服务。"""
    result = _run_cmd(["systemctl", "--user", "stop", service_name], timeout=30)
    return result.returncode == 0


def force_kill_processes(pattern: str) -> int:
    """通过 pkill 强制终止匹配进程。返回 killed 进程数。"""
    result = _run_cmd(["pkill", "-f", pattern], timeout=10)
    if result.returncode == 0:
        return 1  # 至少一个
    return 0


def wait_port_freed(port: int, timeout: int = 30) -> bool:
    """等待端口被释放。"""
    start_ts = time.time()
    while (time.time() - start_ts) < timeout:
        port_free, _ = check_port(port)
        if port_free:
            return True
        time.sleep(2)
    return False


def stop_production(config: ProfileConfig) -> Optional[str]:
    """停止生产模型服务, 为测试让出资源。返回 error 或 None。"""
    fs = config.fail_safe
    if not fs.enabled:
        return None

    print(f"[FAIL-SAFE] 停止生产服务: {fs.stop_systemd_service}")

    # 1. 尝试 systemd stop
    if fs.stop_systemd_service:
        _run_cmd(["systemctl", "--user", "stop", fs.stop_systemd_service], timeout=30)
        time.sleep(2)

    # 2. Force kill (如果有)
    if fs.stop_force_kill_pattern:
        killed = force_kill_processes(fs.stop_force_kill_pattern)
        if killed > 0:
            time.sleep(2)

    # 3. 等待端口释放 (使用 deploy 中的端口)
    port = config.deploy.port
    freed = wait_port_freed(port, timeout=60)
    if not freed:
        return f"Production port {port} not freed after stop"

    print(f"[FAIL-SAFE] 生产服务已停止, 端口 {port} 可用")
    return None


def restore_production(config: ProfileConfig) -> Optional[str]:
    """恢复生产模型服务。返回 error 或 None。"""
    fs = config.fail_safe
    if not fs.enabled:
        return None

    if not fs.restore_systemd_service:
        print("[FAIL-SAFE] 无恢复服务配置, 跳过")
        return None

    print(f"[FAIL-SAFE] 恢复生产服务: {fs.restore_systemd_service}")

    # 1. 确保测试模型已被停止
    _kill_patterns = {
        "vllm": f"vllm serve.*{config.deploy.model_path}",
        "freetoken": f"ft serve.*{config.deploy.model_path}",
        "sglang": f"sglang serve.*{config.deploy.model_path}",
    }
    force_kill_patterns = _kill_patterns.get(
        config.deploy.engine, config.deploy.model_path
    )
    force_kill_processes(force_kill_patterns)
    time.sleep(1)

    # 2. 等待端口释放
    port = config.deploy.port
    freed = wait_port_freed(port, timeout=30)
    if not freed:
        return f"Port {port} not freed before restore"

    # 3. 启动生产服务
    result = _run_cmd(["systemctl", "--user", "start", fs.restore_systemd_service], timeout=10)
    if result.returncode != 0:
        return f"Failed to start {fs.restore_systemd_service}: {result.stderr[:200]}"

    # 4. 等待生产服务就绪
    ready, msg = wait_for_model(port, timeout=fs.restore_wait_seconds, label="production")
    if not ready:
        return msg

    print(f"[FAIL-SAFE] 生产服务已恢复: {msg}")
    return None


def run_step3_offload(config: ProfileConfig, step2_result: Optional[StepResult] = None) -> StepResult:
    """Step 3: Offload 停止"""
    start = time.time()
    errors = []

    # 3.1 通过 systemd 停止 (首选)
    if config.offload.stop_systemd_service:
        if stop_systemd_service(config.offload.stop_systemd_service):
            pass  # systemd 停止成功
        else:
            errors.append(f"systemd stop failed for {config.offload.stop_systemd_service}")

    # 3.2 等待进程终止
    time.sleep(config.offload.wait_seconds)

    # 3.3 Force kill (如果还有残留进程)
    if config.offload.force_kill_pattern:
        killed = force_kill_processes(config.offload.force_kill_pattern)
        if killed > 0:
            time.sleep(2)

    # 3.4 验证端口释放
    if config.offload.verify_port_freed:
        freed = wait_port_freed(config.deploy.port, timeout=15)
        if not freed:
            errors.append(f"Port {config.deploy.port} still in use after offload")

    # 3.5 清理 proxy 层 (cc-switch / litellm)
    proxy_cfg = config.deploy.proxy or {}
    if proxy_cfg.get("enabled", False):
        proxy_type = proxy_cfg.get("type", "cc-switch")
        proxy_port = proxy_cfg.get("port", 15721)
        if proxy_type == "cc-switch":
            force_kill_processes("cc-switch-proxy.py")
        elif proxy_type == "litellm":
            # Stop LiteLLM proxy via PID file or force-kill
            pid_file = Path(f"/tmp/litellm-advanced.pid")
            if pid_file.exists():
                try:
                    pid = int(pid_file.read_text().strip())
                    os.kill(pid, signal.SIGTERM)
                    time.sleep(1)
                    # Verify killed or force-kill
                    try:
                        os.kill(pid, 0)  # Check if still alive
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                except (ValueError, ProcessLookupError, OSError):
                    pass
                pid_file.unlink(missing_ok=True)
            else:
                force_kill_processes("litellm")

    duration = time.time() - start
    return StepResult(
        step=3,
        name="offload",
        passed=len(errors) == 0,
        error="; ".join(errors) if errors else None,
        duration=duration,
        details={
            "stop_systemd_service": config.offload.stop_systemd_service,
            "force_kill_pattern": config.offload.force_kill_pattern,
            "port_freed": not errors,
        },
    )


# ═══════════════════════════════════════════════════════════════
#  报告
# ═══════════════════════════════════════════════════════════════

def _strip_nested_dataclasses(obj):
    """将嵌套的 dataclass 转换为 dict，以便 JSON 序列化"""
    if isinstance(obj, dict):
        return {k: _strip_nested_dataclasses(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_strip_nested_dataclasses(v) for v in obj]
    elif dataclasses.is_dataclass(obj):
        return _strip_nested_dataclasses(asdict(obj))
    return obj


def _sanitize_for_json(obj):
    """确保所有值都是 JSON 可序列化的"""
    if isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_sanitize_for_json(v) for v in obj]
    elif isinstance(obj, (str, int, float, bool, type(None))):
        return obj
    elif isinstance(obj, float):
        if obj != obj:  # NaN
            return "NaN"
        if obj == float('inf'):
            return "Infinity"
        if obj == float('-inf'):
            return "-Infinity"
        return obj
    return str(obj)


def format_report(result: E2EResult, verbose: bool = False) -> str:
    """格式化输出测试报告。"""
    lines = []
    lines.append("")
    lines.append("═" * 60)
    lines.append(f"  E2E Test Report — {result.profile}")
    lines.append(f"  {result.timestamp}")
    lines.append("═" * 60)
    lines.append(f"  Overall: {'✅ PASS' if result.overall_passed else '❌ FAIL'}")
    lines.append(f"  Duration: {result.total_duration:.1f}s")
    lines.append(f"  Config: {result.config_path}")
    lines.append("")

    for step in result.steps:
        status = "✅" if step.passed else "❌"
        lines.append(f"  Step {step.step}: {step.name}  {status}  ({step.duration:.1f}s)")
        if step.error:
            lines.append(f"    Error: {step.error}")
        if step.details and verbose:
            for key, val in step.details.items():
                lines.append(f"    {key}: {val}")
        for sr in step.sub_results:
            s = "✅" if sr.passed else "❌"
            lines.append(f"    {s}  {sr.name}  ({sr.duration:.1f}s)")
            if sr.error:
                lines.append(f"       Error: {sr.error}")

    lines.append("")
    lines.append("─" * 60)

    # 汇总
    total = sum(len(s.sub_results) for s in result.steps)
    passed = sum(
        1 for s in result.steps for r in s.sub_results if r.passed
    )
    lines.append(f"  Tests: {passed}/{total} passed")
    lines.append("═" * 60)
    lines.append("")

    return "\n".join(lines)


def write_json_report(result: E2EResult, path: str) -> None:
    """将报告写入 JSON 文件。"""
    data = _strip_nested_dataclasses(result)
    data = _sanitize_for_json(data)
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def write_markdown_report(result: E2EResult, path: str) -> None:
    """将报告写入 Markdown 文件。"""
    lines = []
    lines.append(f"# E2E Test Report — {result.profile}")
    lines.append("")
    lines.append(f"- **Timestamp**: {result.timestamp}")
    lines.append(f"- **Overall**: {'✅ PASS' if result.overall_passed else '❌ FAIL'}")
    lines.append(f"- **Duration**: {result.total_duration:.1f}s")
    lines.append(f"- **Config**: {result.config_path}")
    lines.append("")
    lines.append("## Steps")
    lines.append("")

    for step in result.steps:
        status = "PASS" if step.passed else "FAIL"
        lines.append(f"### Step {step.step}: {step.name} ({status})")
        lines.append("")
        lines.append(f"- **Duration**: {step.duration:.1f}s")
        if step.error:
            lines.append(f"- **Error**: {step.error}")
        lines.append("")

        if step.sub_results:
            lines.append("| Test | Status | Duration |")
            lines.append("|------|--------|----------|")
            for sr in step.sub_results:
                s = "PASS" if sr.passed else "FAIL"
                lines.append(f"| {sr.name} | {s} | {sr.duration:.1f}s |")
            lines.append("")

    # Summary
    total = sum(len(s.sub_results) for s in result.steps)
    passed = sum(1 for s in result.steps for r in s.sub_results if r.passed)
    lines.append("## Summary")
    lines.append("")
    lines.append(f"- **Tests**: {passed}/{total} passed")
    lines.append("")

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"Markdown report written to {path}")


# ═══════════════════════════════════════════════════════════════
#  入口
# ═══════════════════════════════════════════════════════════════

def parse_steps(steps_str: str) -> set[int]:
    """解析 --steps 参数，如 '1-2', '1,3', '1-3'"""
    steps = set()
    for part in steps_str.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            steps.update(range(int(a), int(b) + 1))
        else:
            steps.add(int(part))
    return steps


def run_e2e(profile_name: str, steps: set[int] = {1, 2, 3},
            skip_hardware: bool = False,
            skip_offload: bool = False,
            no_deploy: bool = False) -> E2EResult:
    """运行完整的 E2E 测试流程。

    如果配置了 fail_safe, 会先停止生产服务, 测试完成后恢复。
    """
    total_start = time.time()

    # 加载配置
    config = load_profile_config(profile_name)
    # ─── Fail-safe: 停止生产服务 (仅在非 live test 模式下执行) ───
    production_stopped = False
    if config.fail_safe.enabled and not no_deploy:
        err = stop_production(config)
        if err:
            print(f"[FAIL-SAFE] ERROR: 无法停止生产服务: {err}")
            total_duration = time.time() - total_start
            return E2EResult(
                profile=profile_name,
                timestamp=datetime.now().isoformat(),
                overall_passed=False,
                steps=[StepResult(step=0, name="fail_safe_stop", passed=False,
                                  error=err, duration=total_duration)],
                total_duration=total_duration,
                config_path=str(CONFIG_DIR / f"{profile_name}.yaml"),
            )
        production_stopped = True
    try:
        return _run_e2e_inner(profile_name, config, steps, skip_hardware, skip_offload, no_deploy, total_start)
    finally:
        # ─── Fail-safe: 恢复生产服务 ───
        if production_stopped:
            print()
            print(f"{'='*60}")
            print("  Fail-safe: 恢复生产服务")
            print(f"{'='*60}")
            err = restore_production(config)
            if err:
                print(f"  [FAIL-SAFE] ERROR: 恢复生产失败: {err}")
                print(f"  请手动恢复: systemctl --user start {config.fail_safe.restore_systemd_service}")
            else:
                print("  [FAIL-SAFE] 生产服务已恢复")
            print()


def _run_e2e_inner(profile_name: str, config: ProfileConfig,
                   steps: set[int], skip_hardware: bool, skip_offload: bool,
                   no_deploy: bool,
                   total_start: float) -> E2EResult:
    """E2E 测试核心流程 (不带 fail-safe wrapper)。"""
    # 确定运行哪些步骤
    active_steps = steps
    if skip_hardware or no_deploy:
        # no_deploy (live test): the model under test already occupies the
        # GPU + port it is supposed to need, so the "resources free" check
        # is self-contradictory. Skip it (symmetric with Step 3 below).
        active_steps.discard(1)
    if skip_offload or no_deploy:
        active_steps.discard(3)

    # 通知 run_step2_e2e: 如果 Step 3 不会运行，则需要在 finally 中清理进程
    run_step2_e2e._should_cleanup = 3 not in active_steps

    step_results = []
    step2_result = None

    # Step 1: 硬件校验
    if 1 in active_steps:
        print(f"\n{'='*60}")
        print(f"  Step 1/3: 硬件资源校验")
        print(f"{'='*60}")
        step1 = run_step1_hardware(config)
        step_results.append(step1)
        print(f"  Result: {'✅ PASS' if step1.passed else '❌ FAIL'} ({step1.duration:.1f}s)")
        if step1.details:
            gpu_info = step1.details.get("gpu", {}).get("details", {})
            if gpu_info:
                gpus = gpu_info.get("gpus", [])
                if gpus:
                    for g in gpus:
                        print(f"    GPU {g['index']}: {g['name']}  "
                              f"{g['memory_free_mb']:.0f}/{g['memory_total_mb']:.0f} MB free")
            ports_info = step1.details.get("ports", {})
            for port, status in ports_info.items():
                print(f"    Port {port}: {'✅ free' if status.get('free') else '❌ in use'}")
        if step1.error:
            print(f"    Error: {step1.error}")
        print()

        if not step1.passed:
            # 硬件校验不通过，不继续
            total_duration = time.time() - total_start
            return E2EResult(
                profile=profile_name,
                timestamp=datetime.now().isoformat(),
                overall_passed=False,
                steps=step_results,
                total_duration=total_duration,
                config_path=str(CONFIG_DIR / f"{profile_name}.yaml"),
            )

    # Step 2: E2E 测试
    if 2 in active_steps:
        print(f"{'='*60}")
        print(f"  Step 2/3: E2E 测试")
        print(f"{'='*60}")
        step2_result = run_step2_e2e(config, no_deploy=no_deploy)
        step_results.append(step2_result)
        print(f"  Result: {'✅ PASS' if step2_result.passed else '❌ FAIL'} ({step2_result.duration:.1f}s)")
        if step2_result.error:
            print(f"    Error: {step2_result.error}")
        for sr in step2_result.sub_results:
            s = "✅" if sr.passed else "❌"
            print(f"    {s}  {sr.name}  ({sr.duration:.1f}s)")
            if sr.error:
                print(f"       {sr.error}")
        print()

    # Step 3: Offload
    if 3 in active_steps:
        print(f"{'='*60}")
        print(f"  Step 3/3: Offload")
        print(f"{'='*60}")
        step3 = run_step3_offload(config, step2_result)
        step_results.append(step3)
        print(f"  Result: {'✅ PASS' if step3.passed else '❌ FAIL'} ({step3.duration:.1f}s)")
        if step3.error:
            print(f"    Error: {step3.error}")
        print()

    total_duration = time.time() - total_start
    overall = all(s.passed for s in step_results) if step_results else False

    return E2EResult(
        profile=profile_name,
        timestamp=datetime.now().isoformat(),
        overall_passed=overall,
        steps=step_results,
        total_duration=total_duration,
        config_path=str(CONFIG_DIR / f"{profile_name}.yaml"),
    )


def run_all_models(steps: set[int] = {1, 2, 3},
                   skip_hardware: bool = False,
                   no_deploy: bool = False) -> list[E2EResult]:
    """串行测试所有模型 (端口互斥的自动跳过)。"""
    profiles = list_available_profiles()
    results = []

    print(f"\n{'='*60}")
    print(f"  E2E Test — All Models ({len(profiles)} total)")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*60}")

    occupied_ports = set()

    for i, profile in enumerate(profiles, 1):
        print(f"\n{'─'*60}")
        print(f"  [{i}/{len(profiles)}] Testing: {profile}")
        print(f"{'─'*60}")

        try:
            config = load_profile_config(profile)
        except SystemExit:
            print(f"  ⚠ Could not load config, skipping")
            continue

        # 检查端口是否被之前测试的模型占用
        ports = config.hardware.required_ports
        if any(p in occupied_ports for p in ports):
            print(f"  ⚠ Ports {ports} already used by previous model, skipping")
            continue
        result = run_e2e(profile, steps, skip_hardware, no_deploy=no_deploy)
        results.append(result)

        # 记录占用的端口
        occupied_ports.update(ports)

        print(f"\n  → {profile}: {'✅ PASS' if result.overall_passed else '❌ FAIL'}")

    # 总体汇总
    passed_count = sum(1 for r in results if r.overall_passed)
    print(f"\n{'='*60}")
    print(f"  All Models Summary:")
    print(f"  Passed: {passed_count}/{len(results)}")
    print(f"  Failed:")
    for r in results:
        if not r.overall_passed:
            first_error = ""
            for s in r.steps:
                if s.error:
                    first_error = s.error
                    break
            print(f"    ❌ {r.profile}: {first_error}")
    print(f"{'='*60}\n")

    return results


def main():
    parser = argparse.ArgumentParser(
        description="model-deploy E2E Test Framework",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # 测试特定模型
  python3 e2e-test.py --profile vllm-prod

  # 测试所有模型
  python3 e2e-test.py --all

  # 只做硬件校验 + E2E 测试 (不做 offload)
  python3 e2e-test.py --profile vllm-prod --steps 1-2

  # 只做 offload
  python3 e2e-test.py --profile vllm-prod --steps 3

  # 跳过硬件校验
  python3 e2e-test.py --profile vllm-prod --skip-hardware

  # 输出 JSON 报告
  python3 e2e-test.py --profile vllm-prod --json report.json

  # 列出可用 profile
  python3 e2e-test.py --list
        """,
    )

    parser.add_argument("--profile", "-p", help="Profile name to test")
    parser.add_argument("--all", "-a", action="store_true", help="Test all available models")
    parser.add_argument("--list", "-l", action="store_true", help="List available profiles")
    parser.add_argument("--steps", default="1-3", help="Steps to run. Default: 1-3. Examples: '1-2', '1,3'")
    parser.add_argument("--skip-hardware", action="store_true", help="Skip hardware check (Step 1)")
    parser.add_argument("--skip-offload", action="store_true", help="Skip offload (Step 3)")
    parser.add_argument("--json", help="Path to write JSON report")
    parser.add_argument("--markdown", help="Path to write Markdown report")
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    parser.add_argument("--no-deploy", action="store_true",
                        help="Skip model startup — test already running services on the configured ports (live deployment test)")

    args = parser.parse_args()

    # List mode
    if args.list:
        print("Available profiles:")
        for p in list_available_profiles():
            print(f"  {p}")
        print()
        print("Local configs (in model subdirectories):")
        local_cfgs = discover_local_configs()
        for name, path in local_cfgs.items():
            print(f"  {name} -> {path}")
        return

    # Validate: need --profile or --all
    if not args.profile and not args.all:
        parser.print_help()
        print("\nERROR: Specify --profile <name> or --all")
        sys.exit(1)

    steps = parse_steps(args.steps)

    if args.all:
        # run_all_models 串行测试: 每个模型独立完成 Step 1-3 后再测下一个
        results = run_all_models(steps, args.skip_hardware, args.no_deploy)
        if args.json:
            # Write all results
            data = [_strip_nested_dataclasses(r) for r in results]
            data = _sanitize_for_json(data)
            with open(args.json, "w") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            print(f"Report written to {args.json}")
        sys.exit(0 if all(r.overall_passed for r in results) else 1)
    else:
        result = run_e2e(args.profile, steps, args.skip_hardware, args.skip_offload, args.no_deploy)
        print(format_report(result, verbose=args.verbose))

        if args.json:
            write_json_report(result, args.json)
        if args.markdown:
            write_markdown_report(result, args.markdown)

        sys.exit(0 if result.overall_passed else 1)


if __name__ == "__main__":
    main()
