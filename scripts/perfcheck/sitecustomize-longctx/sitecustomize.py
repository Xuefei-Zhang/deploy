# sitecustomize-longctx：长上下文 bench 客户端垫片（补偿上游 vllm#39963）。
#
# 病因（上游缺陷，本机 venv vLLM 0.21.0 已 grep 确认未修）：
#   vllm issue #39963（2026-04）：`vllm bench serve` 的 aiohttp session 用默认
#   read_bufsize=64KB（aiohttp 3.13.5 `ClientSession.__init__` 形参
#   `read_bufsize: int = 2**16`，vllm serve.py L657 创建 session 时没显式传）。
#   50K+ ctx 高并发下，64KB 缓冲区装不下长 SSE 行，客户端吞吐塌 ~10×、
#   TTFT 飙到分钟级 —— **客户端伪影，服务端无辜**。修复它的 PR #40050
#   （读缓冲参数化）在本机 serve.py 中不存在。
#
# 处方（增补提案 §5.3 方案 2）：不动共享 venv（纪律），用 PYTHONPATH 注入本
# 目录。Python 解释器启动时自动 `import sitecustomize`，于是这里对
# aiohttp.ClientSession.__init__ 打一个垫片：调用方没显式给 read_bufsize
# 时，把默认值从 64KB 调到 16MB。vllm bench serve 的 session 创建路径
# （serve.py L646-660）不传该参数，因此整条链路的读缓冲都会被放大；
# `_request` 侧 `read_bufsize=None → self._read_bufsize`（aiohttp client.py
# L603）会把新默认值传到 ResponseHandler，无需二次改动。
#
# 只放大读缓冲、不改任何语义；非长上下文 workload 同样安全（缓冲按需分配，
# 不是常驻开销）。16MB 的取值依据：单请求最长 SSE 行 << 16MB，留有余量；
# 与 vllm#40050 修复方向一致（参数化 + 放大）。
#
# 用法（bench_serve.bench_env(long_ctx_shim=True) 自动完成）：
#   PYTHONPATH=<本目录> vllm bench serve ...

_READ_BUFSIZE = 16 * 1024 * 1024   # 16 MiB（默认 64 KiB 的 256 倍）
_PATCHED_FLAG = "_perfcheck_longctx_shim_applied"

try:  # 没有 aiohttp 的环境（本仓库其它工具）静默跳过：垫片只服务于 bench 子进程
    import aiohttp as _aiohttp
except Exception:  # pragma: no cover - 无 aiohttp 时本文件无副作用
    pass
else:
    if not getattr(_aiohttp.ClientSession, _PATCHED_FLAG, False):
        _orig_init = _aiohttp.ClientSession.__init__
        _NOT_SET = object()

        def _patched_init(self, *args, read_bufsize=_NOT_SET, **kwargs):
            # 没显式传 read_bufsize，或传了比垫片更小的值 → 放大到 16 MiB。
            # （vllm bench serve 属于前者；哨兵对象用来区分"没传"与"传了默认值"。）
            if read_bufsize is _NOT_SET or read_bufsize < _READ_BUFSIZE:
                read_bufsize = _READ_BUFSIZE
            return _orig_init(self, *args, read_bufsize=read_bufsize, **kwargs)

        _patched_init.__wrapped__ = _orig_init
        _aiohttp.ClientSession.__init__ = _patched_init
        setattr(_aiohttp.ClientSession, _PATCHED_FLAG, True)
