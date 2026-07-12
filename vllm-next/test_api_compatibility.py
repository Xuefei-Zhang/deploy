#!/usr/bin/env python3
"""
vLLM-Next API Compatibility Test Suite — 两阶段 NVFP4 测试

测试链路:  Agent → LiteLLM (15721) → vLLM (9070)

两阶段测试流程 (针对 NVFP4 crash 诊断):

  阶段 0 (仅加载, 不推理):
    python test_api_compatibility.py Qwen3.6-27B-NVFP4 --stage 0
    → 启动 vLLM, 加载模型, 拍摄 GPU/dmesg 快照
    → 不发送任何 prompt, Server 保持运行让用户分析

  阶段 1 (受监控的首次推理):
    python test_api_compatibility.py Qwen3.6-27B-NVFP4 --stage 1
    → 连接已有 server, 启动实时 dmesg 监控
    → 推理前/后快照对比, 崩溃自动取证

  全自动运行:
    python test_api_compatibility.py Qwen3.6-27B-NVFP4

状态文件: nvfp4-test-status.md (可续跑，跨 session 保持)
"""

import sys
import os
import json
import time
import subprocess
import signal
import socket
import re
import traceback
import asyncio
import threading
from datetime import datetime
from pathlib import Path
from collections import deque
from typing import Optional

# 尝试导入 SDK (可选)
try:
    from openai import OpenAI
    HAS_OPENAI = True
except ImportError:
    HAS_OPENAI = False

try:
    import anthropic
    HAS_ANTHROPIC = True
except ImportError:
    HAS_ANTHROPIC = False

# ─── DmesgMonitor — 实时内核消息监控 ──────────────────────

class DmesgEvent:
    """单个 dmesg 事件的封装"""
    def __init__(self, line: str, severity: str = "INFO", category: str = "other"):
        self.timestamp = datetime.now()
        self.line = line.strip()
        self.severity = severity   # INFO, WARN, CRITICAL
        self.category = category   # xid, nvrm, oom, panic, pcie, other

    def __str__(self):
        return f"[{self.timestamp.strftime('%H:%M:%S.%f')[:12]}] [{self.severity:8s}] [{self.category:6s}] {self.line[:200]}"


class DmesgMonitor:
    """实时 dmesg 监控线程

    轮询 `dmesg -T` 检测新出现的内核消息，自动识别:
    - Xid 错误 (GPU 硬件故障)
    - NVRM 错误 (NVIDIA 驱动故障)
    - OOM Kill (内存溢出)
    - Kernel Panic (内核崩溃)
    - PCIe 总线错误

    用法:
        monitor = DmesgMonitor()
        monitor.start()
        # ... 执行敏感操作 ...
        monitor.stop()
        print(monitor.summary())
    """

    # 严重错误模式 — 一旦匹配即触发 critical 事件
    CRITICAL_PATTERNS = [
        ("xid", re.compile(r"Xid\s*\(\s*PCI:\s*(\S+)\s*\):\s*(\d+)")),
        ("nvrm", re.compile(r"NVRM.*(?:failed|error|fatal|fault|Xid|timeout|reset|fallen)")),
        ("oom", re.compile(r"(?:Out of memory|Kill process)")),
        ("panic", re.compile(r"Kernel panic")),
        ("nv_error", re.compile(r"nvidia.*(?:error|fault|reset)", re.IGNORECASE)),
    ]

    # 警告模式
    WARN_PATTERNS = [
        ("pcie", re.compile(r"(?:PCIe Bus Error|AER|non-fatal|malfunct)")),
        ("nvrm_warn", re.compile(r"NVRM.*warn")),
        ("temperature", re.compile(r"temperature.*(?:critical|high|throttle)", re.IGNORECASE)),
    ]

    def __init__(self, poll_interval: float = 1.0):
        self._poll_interval = poll_interval
        self._known_lines: set = set()
        self._events: list[DmesgEvent] = []
        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        # 初始化时读取当前 dmesg 作为基线
        self._capture_baseline()

    def _capture_baseline(self):
        """捕获启动时的 dmesg 基线，避免误报"""
        try:
            r = subprocess.run(
                ["dmesg", "-T"],
                capture_output=True, text=True, timeout=5
            )
            for line in r.stdout.strip().split("\n"):
                self._known_lines.add(line.strip())
        except Exception:
            pass

    def _poll(self):
        """单次轮询 dmesg"""
        try:
            r = subprocess.run(
                ["dmesg", "-T"],
                capture_output=True, text=True, timeout=5
            )
            now_lines = r.stdout.strip().split("\n")
        except Exception as e:
            with self._lock:
                self._events.append(DmesgEvent(
                    f"dmesg poll failed: {e}", "CRITICAL", "other"
                ))
            return

        seen_this_poll = set()
        for line in now_lines:
            stripped = line.strip()
            seen_this_poll.add(stripped)
            if not stripped:
                continue
            if stripped in self._known_lines:
                continue
            # 这是一条新消息
            self._known_lines.add(stripped)

            # 检查严重模式
            matched = False
            for category, pattern in self.CRITICAL_PATTERNS:
                if pattern.search(stripped):
                    with self._lock:
                        self._events.append(DmesgEvent(stripped, "CRITICAL", category))
                    matched = True
                    break
            if matched:
                continue

            for category, pattern in self.WARN_PATTERNS:
                if pattern.search(stripped):
                    with self._lock:
                        self._events.append(DmesgEvent(stripped, "WARN", category))
                    matched = True
                    break

    def _run_loop(self):
        """监控主循环"""
        while self._running:
            self._poll()
            time.sleep(self._poll_interval)

    def start(self):
        """启动监控线程"""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        log("🛡️  DmesgMonitor started (poll every {:.1f}s)".format(self._poll_interval))

    def stop(self):
        """停止监控"""
        self._running = False
        if self._thread:
            self._thread.join(timeout=3)
        log("🛡️  DmesgMonitor stopped")

    @property
    def events(self) -> list[DmesgEvent]:
        """获取所有事件"""
        with self._lock:
            return list(self._events)

    @property
    def has_critical(self) -> bool:
        """是否有严重事件"""
        with self._lock:
            return any(e.severity == "CRITICAL" for e in self._events)

    @property
    def has_warning(self) -> bool:
        with self._lock:
            return any(e.severity in ("CRITICAL", "WARN") for e in self._events)

    def summary(self) -> str:
        """生成事件摘要"""
        events = self.events
        if not events:
            return "✅ 未检测到任何异常 dmesg 事件"
        criticals = [e for e in events if e.severity == "CRITICAL"]
        warns = [e for e in events if e.severity == "WARN"]
        lines = []
        if criticals:
            lines.append(f"⚠️  CRITICAL: {len(criticals)} 个严重事件")
            for e in criticals:
                lines.append(f"  🔴 {e}")
        if warns:
            lines.append(f"⚡ WARN: {len(warns)} 个警告事件")
            for e in warns:
                lines.append(f"  🟡 {e}")
        infos = [e for e in events if e.severity == "INFO"]
        if infos:
            lines.append(f"ℹ️  INFO: {len(infos)} 个信息事件")
            for e in infos[:5]:
                lines.append(f"  {e}")
            if len(infos) > 5:
                lines.append(f"  ... 还有 {len(infos)-5} 条")
        return "\n".join(lines)


# ─── 崩溃状态快照 ──────────────────────────────────────────

class CrashSnapshot:
    """在关键操作前后拍摄系统状态快照

    灵感来自 guardian.py 的 CAPTURES 列表。
    """

    CAPTURES = [
        ("dmesg",            ["dmesg", "-T"]),
        ("nvidia-smi",       ["nvidia-smi"], 8),
        ("nvidia-smi-q",     ["nvidia-smi", "-q"], 8),
        ("nvidia-version",   "cat /proc/driver/nvidia/version 2>/dev/null || echo 'N/A'"),
        ("free",             ["free", "-h"]),
        ("ps-vllm",          "ps aux | grep -E 'vllm|python' | grep -v grep || true"),
        ("journal-kern",     "journalctl --no-pager -n 200 -k 2>/dev/null || echo 'N/A'"),
        ("syslog-tail",      "tail -100 /var/log/syslog 2>/dev/null || echo 'N/A'"),
        ("vllm-metrics",     "curl -sf --max-time 3 http://localhost:9070/metrics 2>/dev/null || echo 'unreachable'"),
    ]

    def __init__(self, label: str = ""):
        self.label = label
        self.timestamp = datetime.now()
        self.data: dict[str, str] = {}

    def capture(self):
        """执行快照"""
        for name, cmd, *rest in self.CAPTURES:
            timeout = rest[0] if rest else 10
            try:
                if isinstance(cmd, str):
                    r = subprocess.run(
                        cmd, shell=True, capture_output=True, text=True, timeout=timeout
                    )
                else:
                    r = subprocess.run(
                        cmd, capture_output=True, text=True, timeout=timeout
                    )
                self.data[name] = (r.stdout or "")[:4000]  # 截断保持可读
                if r.stderr:
                    self.data[f"{name}_err"] = r.stderr[:2000]
            except Exception as e:
                self.data[name] = f"[CAPTURE FAILED: {e}]"

    def save_to(self, directory: Path):
        """保存到指定目录"""
        directory.mkdir(parents=True, exist_ok=True)
        # Manifiest
        (directory / "snapshot-manifest.json").write_text(
            json.dumps({
                "label": self.label,
                "timestamp": self.timestamp.isoformat(),
                "captures": list(self.data.keys()),
            }, indent=2, ensure_ascii=False)
        )
        # 各个 capture
        for name, content in self.data.items():
            filepath = directory / f"{name}.txt"
            filepath.write_text(content)
        log(f"📸 Snapshot '{self.label}' saved to {directory}")

    def print_summary(self):
        """打印关键信息摘要"""
        log(f"\n{'='*60}")
        log(f"📸 快照: {self.label} @ {self.timestamp.strftime('%H:%M:%S')}")
        log(f"{'='*60}")

        # GPU 显存 (使用 .get 避免 KeyError)
        nvidia_smi = self.data.get("nvidia-smi", "")
        for line in nvidia_smi.split("\n")[:4]:
            if any(k in line for k in ["Memory", "Utilization", "MiB"]):
                log(f"  GPU: {line.strip()}")

        # 系统内存
        free_data = self.data.get("free", "")
        for line in free_data.split("\n")[:3]:
            log(f"  MEM: {line.strip()}")

        # dmesg — 只看最后 5 行
        dmesg_data = self.data.get("dmesg", "")
        lines = dmesg_data.strip().split("\n")
        if dmesg_data:
            log(f"  DMESG (last {min(5, len(lines))} lines):")
            for line in lines[-5:]:
                log(f"    {line.strip()[:150]}")

        log(f"{'='*60}")


# ─── 常量 ─────────────────────────────────────────────────────
PROJECT_DIR = Path(__file__).parent.resolve()
VENV_PYTHON = PROJECT_DIR / ".venv" / "bin" / "python"
STATUS_FILE = PROJECT_DIR / "nvfp4-test-status.md"
MODEL_BASE = Path("/home/xuefeiz2/models")
LOG_DIR = PROJECT_DIR / "test-logs"
RESULTS_FILE = PROJECT_DIR / "test-api-results.json"
VLLM_PORT = 9070
VLLM_HOST = "localhost"
LITELLM_PORT = 15721

# 各测试 stage 描述
STAGES = [
    ("load_only",     "模型加载",   "vLLM serve 启动 + 模型加载，不触发推理"),
    ("first_prompt",  "首次推理",   "受监控的首次推理请求 + 实时 dmesg/GPU 监控"),
    ("basic_chat",    "基本 Chat",  "OpenAI-compatible 单条消息 chat completion"),
    ("multi_turn",    "多轮对话",    "3 轮对话 (user→assistant→user→assistant→user→assistant)"),
    ("streaming",     "Streaming",  "SSE 流式输出测试"),
    ("concurrency",   "多并发",     "5 个请求并行发送"),
    ("tool_call",     "工具调用",   "Function calling (through tool use)"),
    ("anthropic_basic",  "Anthropic 基本",  "通过 LiteLLM 代理测 Anthropic API"),
    ("anthropic_multi",  "Anthropic 多轮",  "Anthropic 多轮对话"),
    ("anthropic_stream", "Anthropic 流式",  "Anthropic SSE streaming"),
]

STAGE_BADGE = {
    "pending": "⏳",
    "running": "▶",
    "pass":    "✅",
    "fail":    "❌",
    "skip":    "⏭️",
}

# ─── 日志/状态管理 ────────────────────────────────────────────

class StatusLog:
    """管理 nvfp4-test-status.md 状态文件"""

    def __init__(self, model_name: str, gpu_mem: float):
        self.model_name = model_name
        self.gpu_mem = gpu_mem
        self.lines: list[str] = []
        self._load_existing()

    def _load_existing(self):
        """读取已有状态文件, 提取当前模型的已完成 stages"""
        if not STATUS_FILE.exists():
            return
        text = STATUS_FILE.read_text()
        # 定位到当前模型 section
        section_marker = f"## {self.model_name}"
        if section_marker not in text:
            return
        self.lines = text.split("\n")

    def _ts(self) -> str:
        return datetime.now().strftime("%H:%M:%S")

    def mark_stage(self, stage: str, status: str, detail: str = ""):
        """写入一条 stage 结果到 markdown"""
        badge = STAGE_BADGE.get(status, "•")
        ts = self._ts()
        entry = f"| {ts} | {badge} | {stage:12s} | {status:8s} | {detail} |"
        self._append(entry)
        print(f"[STATUS] {entry}")

    def mark_message(self, msg: str):
        """写入一条自由格式消息"""
        ts = self._ts()
        entry = f"| {ts} | • | {msg:50s} | | |"
        self._append(entry)
        print(f"[STATUS] {msg}")

    def _append(self, line: str):
        """追加到 markdown 并写回文件"""
        self.lines.append(line)
        # 找到当前模型 section 的"运行记录"表, 追加行
        self._flush()

    def _flush(self):
        content = self._build_content()
        STATUS_FILE.write_text(content)

    def _build_content(self) -> str:
        """基于模板 + 当前 lines 重建文件"""
        # 从已有 lines 中推断模型状态
        status_27b = "⏳ 待测"
        status_35b = "⏳ 待测"
        for line in self.lines:
            if "Qwen3.6-27B-NVFP4" in line:
                if "✅" in line:
                    status_27b = "✅ 通过"
                elif "❌" in line:
                    status_27b = "❌ 失败"
                elif "▶" in line:
                    status_27b = "▶ 进行中"
            if "Qwen3.6-35B-A3B-NVFP4" in line:
                if "✅" in line:
                    status_35b = "✅ 通过"
                elif "❌" in line:
                    status_35b = "❌ 失败"
                elif "▶" in line:
                    status_35b = "▶ 进行中"
        if self.model_name == "Qwen3.6-27B-NVFP4":
            status_27b = "▶ 进行中"
        elif self.model_name == "Qwen3.6-35B-A3B-NVFP4":
            status_35b = "▶ 进行中"

        parts = [
            f"# vLLM-Next NVFP4 测试状态\n",
            f"**项目**: vllm-next (vLLM `0.23.1rc1.dev774+g2b802ad5b.d20260706`)\n",
            f"**GPU**: 96GB (RTX PRO 6000 Blackwell)\n",
            f"**更新**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n",
            f"**端口**: {VLLM_PORT} (vLLM backend) → {LITELLM_PORT} (LiteLLM proxy)\n",
            "---\n",
        ]
        # 模型状态表
        parts.append("## 模型测试总表\n")
        parts.append("| 模型 | 状态 | 说明 |\n")
        parts.append("|------|------|------|\n")
        parts.append(f"| Qwen3.6-27B-NVFP4 | {status_27b} | |\n")
        parts.append(f"| Qwen3.6-35B-A3B-NVFP4 | {status_35b} | |\n")
        parts.append("\n---\n")

        # 当前模型的详情
        parts.append(f"## {self.model_name}\n")
        parts.append(f"**参数**: gpu_mem={self.gpu_mem}\n")
        parts.append("\n### 运行记录\n")
        parts.append("| 时间 | 状态 | 测试 | 结果 | 详情 |\n")
        parts.append("|------|------|------|------|------|\n")

        # 已记录的 log lines
        for line in self.lines:
            if line.startswith("|"):
                parts.append(line + "\n")

        return "".join(parts)


# ─── 工具函数 ─────────────────────────────────────────────────

def log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def check_port(port: int) -> bool:
    """检查端口是否已被占用"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex((VLLM_HOST, port)) == 0


def wait_for_server(port: int, timeout: int = 300, interval: int = 5) -> bool:
    """等待 vLLM server ready (通过 /v1/models)"""
    import urllib.request
    start = time.time()
    while time.time() - start < timeout:
        try:
            req = urllib.request.Request(f"http://{VLLM_HOST}:{port}/v1/models")
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read())
                if data.get("data"):
                    elapsed = time.time() - start
                    log(f"✅ Server ready after {elapsed:.0f}s")
                    return True
        except Exception:
            pass
        elapsed = time.time() - start
        if int(elapsed) % 30 == 0:
            log(f"⏳ Waiting for server... {elapsed:.0f}s")
        time.sleep(interval)
    return False


def get_gpu_memory() -> dict:
    """查询 GPU 显存"""
    import subprocess
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.free,memory.total",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=5
        )
        parts = r.stdout.strip().split(",")
        return {"used": parts[0].strip(), "free": parts[1].strip(), "total": parts[2].strip()}
    except Exception as e:
        return {"error": str(e)}


def stop_process(proc: subprocess.Popen, name: str = "server"):
    """安全停止进程 (kill process group to catch children)"""
    if proc is None:
        return
    log(f"Stopping {name} (PID {proc.pid})...")
    pgid = os.getpgid(proc.pid)
    # 先 SIGTERM 整个进程组
    os.killpg(pgid, signal.SIGTERM)
    try:
        proc.wait(timeout=30)
        log(f"{name} stopped (process group {pgid})")
    except subprocess.TimeoutExpired:
        log(f"{name} didn't stop, sending SIGKILL")
        os.killpg(pgid, signal.SIGKILL)
        proc.wait(timeout=5)


# ─── vLLM Server 管理 ─────────────────────────────────────────

def find_model_path(model_name: str) -> Optional[Path]:
    """根据模型名在 MODEL_BASE 下查找路径"""
    path = MODEL_BASE / model_name
    if path.exists():
        return path
    # 模糊搜索
    for d in MODEL_BASE.iterdir():
        if d.is_dir() and model_name.lower() in d.name.lower():
            return d
    return None


def build_vllm_args(model_path: Path, gpu_mem: float) -> list[str]:
    """构建 vllm serve 命令行参数

    使用 `python -m vllm.entrypoints.openai.api_server` 启动。
    """
    args = [
        str(VENV_PYTHON), "-m", "vllm.entrypoints.openai.api_server",
        "--model", str(model_path),
        "--host", VLLM_HOST,
        "--port", str(VLLM_PORT),
        "--tensor-parallel-size", "1",
        "--gpu-memory-utilization", str(gpu_mem),
        "--max-model-len", "4096",
        "--trust-remote-code",
        "--enable-auto-tool-choice",
        "--tool-call-parser", "qwen3_coder",
        "--reasoning-parser", "qwen3",
        "--disable-custom-all-reduce",
        "--served-model-name", model_path.name,
    ]

    # NVFP4 quantization detection
    hf_quant = model_path / "hf_quant_config.json"
    if hf_quant.exists():
        args.extend(["--quantization", "modelopt"])

    # Chat template
    chat_template = model_path / "chat_template.jinja"
    if chat_template.exists():
        args.extend(["--chat-template", str(chat_template)])
    else:
        fallback = Path("/home/xuefeiz2/models/vLLM-Qwen3-3.5-3.6-chat-template-fix/chat-template/qwen3.6-enhanced.jinja")
        if fallback.exists():
            args.extend(["--chat-template", str(fallback)])

    return args


# ─── 测试函数 ─────────────────────────────────────────────────

class TestRunner:
    """测试执行器"""

    def __init__(self, status: StatusLog, model_name: str):
        self.status = status
        self.model_name = model_name
        self.model_id = model_name  # fallback until /v1/models returns the real name
        self.base_url = f"http://{VLLM_HOST}:{VLLM_PORT}"
        self.client = None  # OpenAI client, initialized after server start
        self.results: dict = {}

    def _init_openai(self):
        """延迟初始化 OpenAI client"""
        if not HAS_OPENAI:
            log("⚠ openai SDK not installed — install with: pip install openai")
            return False
        if self.client is None:
            self.client = OpenAI(
                base_url=f"{self.base_url}/v1",
                api_key="sk-vllm-local",
                timeout=60,
                max_retries=1,
            )
        return True

    # ── 工具方法 ──────────────────────────────────────────

    def _collect_model_info(self) -> bool:
        """通过 /v1/models 获取 served model name"""
        import urllib.request
        try:
            req = urllib.request.Request(f"{self.base_url}/v1/models")
            with urllib.request.urlopen(req, timeout=10) as resp:
                models_data = json.loads(resp.read())
                for m in models_data.get("data", []):
                    self.results["served_model_name"] = m.get("id", "?")
                    log(f"Served model: {m.get('id')}")
                    self.model_id = m.get("id", self.model_name)
                return True
        except Exception as e:
            log(f"Could not get model info: {e}")
            self.model_id = self.model_name
            return False

    def stage_load_only(self):
        """Stage 0: 仅模型加载 — 不触发任何推理

        此阶段只做:
        1. 确认 vLLM serve 就绪
        2. 获取模型信息 (/v1/models)
        3. 拍摄 GPU/系统状态快照 (CrashSnapshot)
        4. 保存环境信息到状态文件

        不发送任何 prompt !!
        """
        log("=" * 60)
        log("⚠️   Stage 0: 仅模型加载 — 不触发推理")
        log("=" * 60)

        # 1. 确认 server 就绪 (wait_for_server 已在 main 中完成，但这里二次确认)
        if not wait_for_server(VLLM_PORT, timeout=30):
            log("❌ Server not ready after waiting extra 30s")
            self.status.mark_stage("load_only", "fail", "server not ready")
            return False

        # 2. 获取模型信息
        self._collect_model_info()

        # 3. GPU 基础状态
        gpu = get_gpu_memory()
        log(f"GPU 显存: {gpu}")
        self.results["gpu_before"] = gpu

        # 4. 拍摄系统快照（加载后，推理前）
        snapshot = CrashSnapshot("stage0_after_load")
        snapshot.capture()
        snapshot.print_summary()

        # 保存快照到文件
        snapshot_dir = LOG_DIR / f"stage0_snapshot_{datetime.now().strftime('%H%M%S')}"
        snapshot.save_to(snapshot_dir)
        self.results["snapshot_dir"] = str(snapshot_dir)

        # 5. 收集 vLLM 配置信息
        log("\n📋 环境信息摘要:")
        log(f"  Model:    {self.model_id}")
        log(f"  GPU:      {gpu.get('used', '?')} used / {gpu.get('total', '?')} total")
        log(f"  Port:     {VLLM_PORT}")
        log(f"  Base URL: {self.base_url}")
        log(f"  Snapshot: {snapshot_dir}")
        log("")
        log("⚠️   ⚠️   ⚠️   ⚠️   ⚠️   ⚠️   ⚠️   ⚠️")
        log("  模型已加载，服务已在运行。")
        log("  尚未发送任何推理请求。")
        log("  你可以:")
        log(f"    - 检查快照: {snapshot_dir}")
        log("    - 查看 dmesg: dmesg -T | tail -30")
        log("    - 查看 GPU: nvidia-smi")
        log("    - 查看模型: curl http://localhost:9070/v1/models")
        log("")
        log("  准备好后，运行 Stage 1 进行首次推理:")
        log(f"    python test_api_compatibility.py {self.model_name} --stage 1")
        log("⚠️   ⚠️   ⚠️   ⚠️   ⚠️   ⚠️   ⚠️   ⚠️")
        log("")

        self.status.mark_stage("load_only", "pass",
            f"model={self.model_id}, gpu_used={gpu.get('used','?')}")
        return True

    def stage_first_prompt(self):
        """Stage 1: 受监控的首次推理

        此阶段在 Stage 0 基础上执行:
        1. 启动实时 dmesg 监控 (DmesgMonitor)
        2. 拍摄推理前快照 (GPU/dmesg/system)
        3. 发送最小推理请求 ("Say hello in one word.")
        4. 实时监控: dmesg 事件、GPU 状态变化
        5. 拍摄推理后快照
        6. 对比前后状态，检测异常
        """
        log("=" * 60)
        log("⚠️   Stage 1: 受监控的首次推理")
        log("=" * 60)

        if not self._init_openai():
            self.status.mark_stage("first_prompt", "skip", "openai SDK not available")
            return False

        # 1. 确认 server 仍在运行
        import urllib.request
        try:
            req = urllib.request.Request(f"{self.base_url}/v1/models")
            with urllib.request.urlopen(req, timeout=10) as resp:
                models_data = json.loads(resp.read())
                if not models_data.get("data"):
                    log("❌ Server is running but no models found")
                    self.status.mark_stage("first_prompt", "fail", "no models")
                    return False
                for m in models_data["data"]:
                    self.model_id = m.get("id", self.model_name)
                    log(f"✅ Server alive, model: {self.model_id}")
        except Exception as e:
            log(f"❌ Server not reachable: {e}")
            log("   请先运行 Stage 0 启动 vLLM serve:")
            log(f"    python test_api_compatibility.py {self.model_name} --stage 0")
            self.status.mark_stage("first_prompt", "fail", f"server unreachable: {str(e)[:60]}")
            return False

        # 2. 设置监控
        monitor = DmesgMonitor(poll_interval=0.5)
        monitor.start()

        # 3. 拍摄推理前快照
        before_snapshot = CrashSnapshot("stage1_before_prompt")
        before_snapshot.capture()
        before_snapshot.print_summary()
        before_dir = LOG_DIR / f"stage1_before_{datetime.now().strftime('%H%M%S')}"
        before_snapshot.save_to(before_dir)
        log(f"📸 推理前快照: {before_dir}")

        # 记录 GPU 精确状态
        gpu_before = get_gpu_memory()
        log(f"GPU 推理前: {gpu_before}")

        # 4. 发送最小推理请求
        log("")
        log("🔵 发送首次推理请求...")
        log("   实时监控 dmesg 中...")
        log("")

        prompt = "Say hello in one word."
        start_time = time.time()

        try:
            resp = self.client.chat.completions.create(
                model=self.model_id,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=20,
                temperature=0.1,
            )
            elapsed = time.time() - start_time
            text = resp.choices[0].message.content or ""
            finish = resp.choices[0].finish_reason

            log(f"")
            log(f"✅ 首次推理完成!")
            log(f"   耗时:    {elapsed:.2f}s")
            log(f"   输出:    '{text[:100]}'")
            log(f"   Finish:  {finish}")

        except Exception as e:
            elapsed = time.time() - start_time
            log(f"")
            log(f"❌ 首次推理失败! (耗时 {elapsed:.1f}s)")
            log(f"   错误: {e}")
            traceback.print_exc()

            # 立即触发崩溃快照
            crash_dir = LOG_DIR / f"crash_first_prompt_{datetime.now().strftime('%H%M%S')}"
            crash_snap = CrashSnapshot("stage1_crash")
            crash_snap.capture()
            crash_snap.save_to(crash_dir)
            log(f"📸 崩溃快照已保存: {crash_dir}")

            self.results["first_prompt"] = {
                "status": "fail",
                "error": str(e)[:200],
                "time": round(elapsed, 1),
            }
            self.status.mark_stage("first_prompt", "fail", str(e)[:60])

            # 停止监控并输出事件
            monitor.stop()
            log(f"\n📊 Dmesg 监控报告:")
            log(monitor.summary())

            return False

        # 5. 拍摄推理后快照
        gpu_after = get_gpu_memory()
        log(f"GPU 推理后: {gpu_after}")

        after_snapshot = CrashSnapshot("stage1_after_prompt")
        after_snapshot.capture()
        after_snapshot.print_summary()
        after_dir = LOG_DIR / f"stage1_after_{datetime.now().strftime('%H%M%S')}"
        after_snapshot.save_to(after_dir)
        log(f"📸 推理后快照: {after_dir}")

        # 6. 停止监控并输出事件
        monitor.stop()

        log(f"\n{'='*60}")
        log("📊 Dmesg 监控报告")
        log(f"{'='*60}")
        log(monitor.summary())

        # 7. 对比前后状态
        log(f"\n{'='*60}")
        log("📊 GPU 显存变化")
        log(f"{'='*60}")
        delta = None
        try:
            used_before = int(gpu_before.get("used", "0").replace("MiB", "").strip())
            used_after  = int(gpu_after.get("used", "0").replace("MiB", "").strip())
            delta = used_after - used_before
            log(f"  推理前: {used_before} MiB")
            log(f"  推理后: {used_after} MiB")
            log(f"  变化:   {delta:+d} MiB")
        except (ValueError, TypeError):
            log(f"  推理前: {gpu_before}")
            log(f"  推理后: {gpu_after}")

        # 8. 记录结果
        has_crash = monitor.has_critical
        result_status = "pass"
        detail = f"{elapsed:.1f}s"
        if has_crash:
            result_status = "fail"
            criticals = [e for e in monitor.events if e.severity == "CRITICAL"]
            detail = f"CRASH_DETECTED: {criticals[0].category} - {criticals[0].line[:50]}"
            log(f"\n⚠️  检测到严重错误! Dmesg 中有 {len(criticals)} 个 CRITICAL 事件")
        elif monitor.has_warning:
            detail = f"{elapsed:.1f}s + warnings"
            log(f"\n⚡ Dmesg 中有警告事件，请查看详情")

        self.results["first_prompt"] = {
            "status": result_status,
            "time": round(elapsed, 1),
            "output": text[:100],
            "finish_reason": finish,
            "dmesg_critical": has_crash,
            "gpu_delta_mib": delta,
            "before_snapshot": str(before_dir),
            "after_snapshot": str(after_dir),
        }
        self.status.mark_stage("first_prompt", result_status, detail)

        # 如果检测到 crash，保存完整事件信息
        if has_crash or monitor.has_warning:
            events_log = LOG_DIR / f"dmesg_events_{datetime.now().strftime('%H%M%S')}.json"
            events_log.write_text(json.dumps([{
                "time": e.timestamp.isoformat(),
                "severity": e.severity,
                "category": e.category,
                "line": e.line,
            } for e in monitor.events], indent=2, ensure_ascii=False))
            log(f"📄 Dmesg 事件详情: {events_log}")

        return result_status == "pass"

    def stage_basic_chat(self):
        """Stage 2: 基本 Chat — OpenAI single message"""
        log("=" * 60)
        log("Stage 2: 基本 Chat — OpenAI single message")
        log("=" * 60)

        if not self._init_openai():
            self.status.mark_stage("basic_chat", "skip", "openai SDK not available")
            return False

        test_prompts = [
            "Explain quantum computing in one sentence.",
            "Write a haiku about AI.",
            "What is 2+2?",
        ]

        passed = 0
        for i, prompt in enumerate(test_prompts):
            try:
                start = time.time()
                resp = self.client.chat.completions.create(
                    model=self.model_id,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=50,
                )
                elapsed = time.time() - start
                text = (resp.choices[0].message.content or "")[:100]
                finish = resp.choices[0].finish_reason
                log(f"  [{i+1}/{len(test_prompts)}] ✅ {elapsed:.1f}s, finish={finish}")
                log(f"    → {text}")
                passed += 1
            except Exception as e:
                log(f"  [{i+1}/{len(test_prompts)}] ❌ {e}")

        detail = f"{passed}/{len(test_prompts)} passed"
        self.status.mark_stage("basic_chat", "pass" if passed > 0 else "fail", detail)
        return True

    def stage_multi_turn(self):
        """Stage 3: 多轮对话 — 3-turn conversation"""
        log("=" * 60)
        log("Stage 3: 多轮对话 — 3-turn conversation")
        log("=" * 60)

        if not self._init_openai():
            self.status.mark_stage("multi_turn", "skip", "openai SDK not available")
            return False

        conversation = [
            {"role": "user", "content": "My name is Alice."},
            {"role": "user", "content": "What's my name?"},
            {"role": "user", "content": "Can you remember what I told you?"},
        ]

        messages = []
        turns_passed = 0
        for i, msg in enumerate(conversation):
            messages.append(msg)
            try:
                start = time.time()
                resp = self.client.chat.completions.create(
                    model=self.model_id,
                    messages=messages,
                    max_tokens=50,
                )
                elapsed = time.time() - start
                content = (resp.choices[0].message.content or "")[:100]
                finish = resp.choices[0].finish_reason
                log(f"  Turn {i+1}: ✅ {elapsed:.1f}s, finish={finish}")
                log(f"    → {content}")
                messages.append({"role": "assistant", "content": content})
                turns_passed += 1
            except Exception as e:
                log(f"  Turn {i+1}: ❌ {e}")
                break

        detail = f"{turns_passed}/3 turns"
        self.status.mark_stage("multi_turn", "pass" if turns_passed > 0 else "fail", detail)
        return True

    def stage_streaming(self):
        """Stage 4: Streaming — SSE stream"""
        log("=" * 60)
        log("Stage 4: Streaming — SSE stream")
        log("=" * 60)

        if not self._init_openai():
            self.status.mark_stage("streaming", "skip", "openai SDK not available")
            return False

        try:
            start = time.time()
            collected = ""
            chunks = 0
            stream = self.client.chat.completions.create(
                model=self.model_id,
                messages=[{"role": "user", "content": "Count from 1 to 5."}],
                max_tokens=100,
                stream=True,
            )
            for chunk in stream:
                delta = chunk.choices[0].delta.content or ""
                if delta:
                    collected += delta
                    chunks += 1
            elapsed = time.time() - start
            log(f"  ✅ Stream finished: {chunks} chunks, {elapsed:.1f}s")
            log(f"    → {collected[:120]}")
            self.results["streaming"] = {
                "status": "pass",
                "chunks": chunks,
                "time": round(elapsed, 1),
            }
            self.status.mark_stage("streaming", "pass", f"{chunks} chunks, {elapsed:.1f}s")
        except Exception as e:
            log(f"  ❌ Streaming failed: {e}")
            self.results["streaming"] = {"status": "fail", "error": str(e)}
            self.status.mark_stage("streaming", "fail", str(e)[:60])

    def stage_concurrency(self):
        """Stage 5: 多并发 — 5 parallel requests"""
        log("=" * 60)
        log("Stage 5: 多并发 — 5 parallel requests")
        log("=" * 60)

        if not self._init_openai():
            self.status.mark_stage("concurrency", "skip", "openai SDK not available")
            return False

        prompts = [
            "Tell me a one-sentence story about a cat.",
            "Tell me a one-sentence story about a dog.",
            "Tell me a one-sentence story about a bird.",
            "Tell me a one-sentence story about a fish.",
            "Tell me a one-sentence story about a tree.",
        ]

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _req(p: str) -> dict:
            t0 = time.time()
            try:
                resp = self.client.chat.completions.create(
                    model=self.model_id,
                    messages=[{"role": "user", "content": p}],
                    max_tokens=30,
                )
                t = time.time() - t0
                return {"prompt": p[:30], "time": round(t, 2), "status": "ok", "content": (resp.choices[0].message.content or "")[:50]}
            except Exception as e:
                t = time.time() - t0
                return {"prompt": p[:30], "time": round(t, 2), "status": "error", "error": str(e)[:50]}

        start = time.time()
        results = []
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(_req, p) for p in prompts]
            for f in as_completed(futures):
                results.append(f.result())

        elapsed = time.time() - start
        ok_count = sum(1 for r in results if r["status"] == "ok")
        fail_count = sum(1 for r in results if r["status"] == "error")
        avg_time = sum(r["time"] for r in results if r["status"] == "ok") / max(ok_count, 1)
        log(f"  ✅ {ok_count}/{len(results)} passed, avg {avg_time:.1f}s/req, total {elapsed:.1f}s")
        for r in results:
            if r["status"] == "ok":
                log(f"    ✅ {r['prompt']}: {r['time']}s → {r['content'][:40]}")
            else:
                log(f"    ❌ {r['prompt']}: {r.get('error', '')}")

        self.results["concurrency"] = {
            "status": "pass" if fail_count == 0 else "partial",
            "passed": ok_count,
            "failed": fail_count,
            "total_time": round(elapsed, 1),
            "avg_time": round(avg_time, 1),
        }
        detail = f"{ok_count}/{len(results)} pass, avg {avg_time:.1f}s"
        badge = "pass" if fail_count == 0 else "fail"
        self.status.mark_stage("concurrency", badge, detail)

    def stage_tool_call(self):
        """Stage 6: 工具调用 — Function calling"""
        log("=" * 60)
        log("Stage 6: 工具调用 — Function calling")
        log("=" * 60)

        if not self._init_openai():
            self.status.mark_stage("tool_call", "skip", "openai SDK not available")
            return False

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get current temperature for a city",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "city": {"type": "string", "description": "City name"}
                        },
                        "required": ["city"],
                    },
                },
            }
        ]

        try:
            start = time.time()
            resp = self.client.chat.completions.create(
                model=self.model_id,
                messages=[{"role": "user", "content": "What's the weather in Beijing?"}],
                tools=tools,
                max_tokens=200,
            )
            elapsed = time.time() - start
            msg = resp.choices[0].message
            if msg.tool_calls:
                for tc in msg.tool_calls:
                    log(f"  ✅ Tool call: {tc.function.name}({tc.function.arguments})")
                self.results["tool_call"] = {"status": "pass", "tool_calls": len(msg.tool_calls), "time": round(elapsed, 1)}
                self.status.mark_stage("tool_call", "pass", f"{len(msg.tool_calls)} tool calls, {elapsed:.1f}s")
            else:
                content = (msg.content or "")[:80]
                log(f"  ⚠ No tool call, replied: {content}")
                self.results["tool_call"] = {"status": "warn", "content": content}
                self.status.mark_stage("tool_call", "skip", "model replied directly")
        except Exception as e:
            log(f"  ❌ Tool call failed: {e}")
            self.results["tool_call"] = {"status": "fail", "error": str(e)}
            self.status.mark_stage("tool_call", "fail", str(e)[:60])

    # ── Anthropic API tests (through LiteLLM proxy) ──────

    def stage_anthropic_basic(self):
        """Stage 7: Anthropic 基本消息"""
        log("=" * 60)
        log("Stage 7: Anthropic 基本消息")
        log("=" * 60)

        if not HAS_ANTHROPIC:
            log("⚠ anthropic SDK not installed, skipping")
            self.status.mark_stage("anthropic_basic", "skip", "anthropic SDK not available")
            return False

        if not check_port(LITELLM_PORT):
            log(f"⚠ LiteLLM not running on port {LITELLM_PORT}, skipping Anthropic tests")
            self.status.mark_stage("anthropic_basic", "skip", f"LiteLLM not on :{LITELLM_PORT}")
            return False

        client = anthropic.Anthropic(
            base_url=f"http://localhost:{LITELLM_PORT}",
            api_key="sk-litellm-proxy",
            timeout=60,
        )

        try:
            start = time.time()
            resp = client.messages.create(
                model="claude-opus-4-8",
                max_tokens=50,
                messages=[{"role": "user", "content": "Say hello in one word."}],
            )
            elapsed = time.time() - start
            content = "".join(b.text for b in resp.content if b.type == "text")[:100]
            log(f"  ✅ Anthropic basic: {elapsed:.1f}s")
            log(f"    → {content}")
            self.status.mark_stage("anthropic_basic", "pass", f"{elapsed:.1f}s")
        except Exception as e:
            log(f"  ❌ Anthropic basic failed: {e}")
            self.status.mark_stage("anthropic_basic", "fail", str(e)[:60])

        return True

    def stage_anthropic_multi(self):
        """Stage 8: Anthropic 多轮"""
        log("=" * 60)
        log("Stage 8: Anthropic 多轮对话")
        log("=" * 60)

        if not HAS_ANTHROPIC or not check_port(LITELLM_PORT):
            self.status.mark_stage("anthropic_multi", "skip", "SDK or LiteLLM unavailable")
            return False

        client = anthropic.Anthropic(
            base_url=f"http://localhost:{LITELLM_PORT}",
            api_key="sk-litellm-proxy",
            timeout=60,
        )

        turns = [
            {"role": "user", "content": "My name is Bob."},
            {"role": "user", "content": "What's my name?"},
            {"role": "user", "content": "What did I tell you earlier?"},
        ]

        messages = []
        passed = 0
        for i, msg in enumerate(turns):
            messages.append(msg)
            try:
                start = time.time()
                resp = client.messages.create(
                    model="claude-opus-4-8",
                    max_tokens=50,
                    messages=messages,
                )
                elapsed = time.time() - start
                text = "".join(b.text for b in resp.content if b.type == "text")[:80]
                log(f"  Turn {i+1}: ✅ {elapsed:.1f}s → {text}")
                messages.append({"role": "assistant", "content": text})
                passed += 1
            except Exception as e:
                log(f"  Turn {i+1}: ❌ {e}")
                break

        self.status.mark_stage("anthropic_multi", "pass" if passed > 0 else "fail", f"{passed}/{len(turns)} turns")
        return True

    def stage_anthropic_stream(self):
        """Stage 9: Anthropic Streaming"""
        log("=" * 60)
        log("Stage 9: Anthropic Streaming")
        log("=" * 60)

        if not HAS_ANTHROPIC or not check_port(LITELLM_PORT):
            self.status.mark_stage("anthropic_stream", "skip", "SDK or LiteLLM unavailable")
            return False

        client = anthropic.Anthropic(
            base_url=f"http://localhost:{LITELLM_PORT}",
            api_key="sk-litellm-proxy",
            timeout=120,
        )

        try:
            start = time.time()
            collected = ""
            chunks = 0
            with client.messages.stream(
                model="claude-opus-4-8",
                max_tokens=100,
                messages=[{"role": "user", "content": "Count from 1 to 5."}],
            ) as stream:
                for text in stream.text_stream:
                    collected += text
                    chunks += 1
            elapsed = time.time() - start
            log(f"  ✅ Anthropic stream: {chunks} chunks, {elapsed:.1f}s")
            log(f"    → {collected[:120]}")
            self.status.mark_stage("anthropic_stream", "pass", f"{chunks} chunks, {elapsed:.1f}s")
        except Exception as e:
            log(f"  ❌ Anthropic stream failed: {e}")
            self.status.mark_stage("anthropic_stream", "fail", str(e)[:60])

        return True

    def run_all_stages(self):
        """依次运行所有 stage"""
        stages = [
            ("load_only", self.stage_load_only),
            ("first_prompt", self.stage_first_prompt),
            ("basic_chat", self.stage_basic_chat),
            ("multi_turn", self.stage_multi_turn),
            ("streaming", self.stage_streaming),
            ("concurrency", self.stage_concurrency),
            ("tool_call", self.stage_tool_call),
            ("anthropic_basic", self.stage_anthropic_basic),
            ("anthropic_multi", self.stage_anthropic_multi),
            ("anthropic_stream", self.stage_anthropic_stream),
        ]

        for stage_name, stage_fn in stages:
            self.status.mark_message(f"▶ Running stage: {stage_name}")
            try:
                stage_fn()
            except Exception as e:
                log(f"❌ Stage {stage_name} crashed: {e}")
                traceback.print_exc()
                self.status.mark_stage(stage_name, "fail", f"crashed: {str(e)[:60]}")
            # 小间隔
            time.sleep(1)

        return self.results


# ─── LiteLLM 集成 ────────────────────────────────────────────

def start_litellm():
    """检查并尝试启动 LiteLLM proxy on 15721"""
    if check_port(LITELLM_PORT):
        log(f"LiteLLM already running on port {LITELLM_PORT}")
        return True

    log("LiteLLM not running — you can start it manually:")
    log(f"  cd ~/deploy/proxy-switch && bash start-litellm.sh")
    log("Skipping Anthropic API tests for now.")
    return False


# ─── 主流程 ───────────────────────────────────────────────────

def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="vLLM-Next API Compatibility Test (Two-Stage NVFP4 Test)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
两阶段 NVFP4 测试流程:

  阶段 0 (仅加载, 不推理):
    python test_api_compatibility.py Qwen3.6-27B-NVFP4 --stage 0
    → 启动 vLLM, 加载模型, 拍快照, 保持 server 运行
    → 你可以自由分析 GPU 状态 / dmesg / 日志

  阶段 1 (受监控的首次推理, 需阶段 0 已运行):
    python test_api_compatibility.py Qwen3.6-27B-NVFP4 --stage 1
    → 连接运行中的 server, 启动 dmesg 实时监控
    → 拍摄推理前快照 → 发送 1 条 prompt → 拍摄推理后快照
    → 如果 crash, 自动保存崩溃现场

  全自动运行 (从加载到完成):
    python test_api_compatibility.py Qwen3.6-27B-NVFP4
""")
    parser.add_argument("model", nargs="?", help="Model name (e.g., Qwen3.6-27B-NVFP4)")
    parser.add_argument("--gpu-mem", type=float, default=0.65, help="GPU memory utilization (default: 0.65)")
    parser.add_argument("--stage", type=int, default=None, help="Run specific stage only (0-9)")
    parser.add_argument("--lite", action="store_true", help="Also start/check LiteLLM for Anthropic tests")
    parser.add_argument("--keep-alive", action="store_true", help="Keep server running after stage completes (for --stage N)")
    parser.add_argument("--list-models", action="store_true", help="List available models and exit")
    args = parser.parse_args()

    # 确保在 vllm-next 目录
    os.chdir(str(PROJECT_DIR))

    # 列出模型
    if args.list_models:
        log("Available models:")
        for d in sorted(MODEL_BASE.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                nvfp4 = "✓" if (d / "hf_quant_config.json").exists() else " "
                log(f"  [{nvfp4}] {d.name}")
        return

    if not args.model:
        parser.print_help()
        log("\nAvailable models:")
        for d in sorted(MODEL_BASE.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                log(f"  {d.name}")
        return

    model_name = args.model
    gpu_mem = args.gpu_mem

    # 查找模型
    model_path = find_model_path(model_name)
    if model_path is None:
        log(f"❌ Model not found: {model_name}")
        log(f"   Looked in: {MODEL_BASE}")
        sys.exit(1)

    log(f"📦 Model: {model_name}")
    log(f"   Path: {model_path}")
    log(f"   GPU mem: {gpu_mem}")
    log(f"   NVFP4: {(model_path / 'hf_quant_config.json').exists()}")
    log(f"   vLLM: {VENV_PYTHON}")
    log("")

    # 初始化状态日志
    status = StatusLog(model_name, gpu_mem)
    status.mark_message(f"🔵 开始测试: {model_name}, gpu_mem={gpu_mem}")

    # ── 判断运行模式 ────────────────────────────────────
    stage_0_only = (args.stage == 0)  # 仅模型加载，不推理，不停止 server
    stage_1_only = (args.stage == 1)  # 仅首次推理，期望 server 已在运行
    need_server = args.stage is None or args.stage > 1  # 需要启动 server 的场景

    # 阶段 1 的特殊处理 — 不启动 server，而是连接已有的
    if stage_1_only:
        log("🔗 阶段 1: 连接已有 server (期望 stage 0 已启动)")
        if not check_port(VLLM_PORT):
            log(f"❌ Port {VLLM_PORT} 没有服务在运行！")
            log("   请先运行 Stage 0 启动 vLLM serve:")
            log(f"    python test_api_compatibility.py {model_name} --stage 0")
            status.mark_message(f"❌ Port {VLLM_PORT} not in use — run stage 0 first")
            sys.exit(1)
        server_proc = None
        log("✅ Server already running on port 9070")

    # 阶段 0 或全自动运行 — 启动 server
    else:
        if check_port(VLLM_PORT):
            log(f"⚠ Port {VLLM_PORT} already in use!")
            status.mark_message(f"⚠ Port {VLLM_PORT} already in use")
            sys.exit(1)

        log(f"🚀 Starting vLLM server on port {VLLM_PORT}...")
        vllm_args = build_vllm_args(model_path, gpu_mem)
        log(f"   Command: {' '.join(vllm_args[:8])}...")

        server_proc = subprocess.Popen(
            vllm_args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            preexec_fn=os.setsid,
        )

        # 等待 server ready
        status.mark_message("Loading model (this may take 1-3 minutes)...")
        if not wait_for_server(VLLM_PORT, timeout=600):
            log("❌ Server failed to start within timeout")
            stop_process(server_proc)
            try:
                stdout, _ = server_proc.communicate(timeout=5)
                last_lines = stdout.split("\n")[-20:]
                log("Last 20 lines of server log:")
                for line in last_lines:
                    log(f"  {line}")
            except:
                pass
            sys.exit(1)

        status.mark_message("Model loaded successfully")

    # ── 运行测试 ──────────────────────────────────────────
    runner = TestRunner(status, model_name)
    stage_fns = [
        runner.stage_load_only,
        runner.stage_first_prompt,
        runner.stage_basic_chat,
        runner.stage_multi_turn,
        runner.stage_streaming,
        runner.stage_concurrency,
        runner.stage_tool_call,
        runner.stage_anthropic_basic,
        runner.stage_anthropic_multi,
        runner.stage_anthropic_stream,
    ]
    stage_names = [s[0] for s in STAGES]

    try:
        if args.stage is not None:
            # 运行指定 stage
            if args.stage < 0 or args.stage >= len(stage_names):
                log(f"❌ Invalid stage {args.stage}. Valid: 0-{len(stage_names)-1}")
                sys.exit(1)
            stage_name = stage_names[args.stage]
            status.mark_message(f"▶ Running single stage [{args.stage}]: {stage_name}")
            stage_fns[args.stage]()
        else:
            # 运行全部
            runner.run_all_stages()

        # 保存结果
        results = runner.results
        RESULTS_FILE.write_text(json.dumps(results, indent=2, ensure_ascii=False))
        log(f"\n📄 Results saved to {RESULTS_FILE}")

        # 总结
        passed = sum(1 for v in results.values() if isinstance(v, dict) and v.get("status") == "pass")
        failed = sum(1 for v in results.values() if isinstance(v, dict) and v.get("status") == "fail")
        log(f"\n{'='*60}")
        log(f"📊 测试完成: ✅ {passed} passed, ❌ {failed} failed, ⏭️ {len(results)-passed-failed} skipped")
        log(f"{'='*60}")
        status.mark_message(f"📊 测试完成: {passed} passed, {failed} failed")

    finally:
        # ── 清理策略 ──────────────────────────────────────
        # 阶段 0 (load_only): 不停止 server, 让用户检查状态
        if stage_0_only or (args.stage is not None and args.stage == 0):
            log("\n" + "=" * 60)
            log("🔵 阶段 0 完成 — Server 保持运行等待你检查")
            log("=" * 60)
            log("")
            log("你可以:")
            log(f"  • 检查 GPU 状态: nvidia-smi")
            log(f"  • 检查内核日志: dmesg -T | tail -30")
            log(f"  • 查看模型: curl http://localhost:{VLLM_PORT}/v1/models")
            log(f"  • 测试单一 prompt: curl http://localhost:{VLLM_PORT}/v1/chat/completions")
            log(f"                         -H 'Content-Type: application/json'")
            log(f"                         -d '{{\"model\": \"{model_name}\", '"  \
                f"'\"messages\": [{{\"role\": \"user\", \"content\": \"Hi\"}}], \"max_tokens\": 10}}'")
            log("")
            log("完成后:")
            log(f"  • 启动受监控的首次推理: python test_api_compatibility.py {model_name} --stage 1")
            log(f"  • 手动停止 server:     kill %s" % (server_proc.pid if server_proc else "<vllm-pid>"))
            log("")
            log("⚠️   Server 在后台运行中 (PID %s)" % (server_proc.pid if server_proc else "?"))
            log("=" * 60)
            log("")
            return  # 不停止 server

        # 阶段 1 (first_prompt): 不停止 server (用户可能想继续测其他 stage)
        if stage_1_only and args.keep_alive:
            log("\n🔵 阶段 1 完成 — Server 保持运行 (--keep-alive)")
            log(f"   Server PID: {server_proc.pid if server_proc else '(external)'}")
            return  # 不停止 server

        # 其他情况: 停止 server
        if server_proc is not None:
            stop_process(server_proc, name="vllm server")
            # 确认端口释放
            time.sleep(2)
            if not check_port(VLLM_PORT):
                log("✅ Port 9070 released")
            else:
                log("⚠ Port 9070 still occupied, force killing...")
                subprocess.run(["fuser", "-k", f"{VLLM_PORT}/tcp"], capture_output=True)

    log("\n✅ Done!")
    log(f"📝 Status file: {STATUS_FILE}")
    log(f"📊 Results: {RESULTS_FILE}")


if __name__ == "__main__":
    main()
