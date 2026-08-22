"""Unit tests for deploylib.process — the /proc scan, exercised against a
fake proc dir so no GPU/systemd/living process is needed.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploylib.process import read_proc_cmdlines, find_pid, process_running


def _mkproc(tmp_path, name, args, pid=None):
    """Create fake /proc/<pid>/cmdline with args NUL-joined."""
    if pid is None:
        pid = abs(hash(name)) % 900000 + 1000
    d = tmp_path / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "cmdline").write_bytes("\x00".join(args).encode())
    return pid


def test_read_proc_cmdlines_basic(tmp_path):
    _mkproc(tmp_path, "shell", ["/bin/bash", "-c", "echo hi"], pid=11)
    _mkproc(tmp_path, "vllm", ["vllm", "serve", "/home/x/models/Qwen3.8-27B", "--port", "9070"], pid=22)
    procs = read_proc_cmdlines(str(tmp_path))
    by_pid = dict(procs)
    assert by_pid[11] == "/bin/bash -c echo hi"
    assert by_pid[22] == "vllm serve /home/x/models/Qwen3.8-27B --port 9070"


def test_nonnumeric_and_missing_skipped(tmp_path):
    (tmp_path / "self").mkdir()            # non-numeric entry (like /proc/self)
    (tmp_path / "self" / "cmdline").write_text("should be ignored")
    _mkproc(tmp_path, "vllm", ["vllm", "serve", "/home/x/m"], pid=33)
    procs = read_proc_cmdlines(str(tmp_path))
    assert [p for p, _ in procs] == [33]


def test_missing_proc_dir_returns_empty(tmp_path):
    assert read_proc_cmdlines(str(tmp_path / "nope")) == []


def test_find_pid_matches(tmp_path):
    _mkproc(tmp_path, "vllm", ["vllm", "serve", "/home/x/models/Qwen3.8-27B", "--port", "9070"], pid=55)
    assert find_pid("vllm serve /home/x/models/Qwen3.8-27B ", str_read(str(tmp_path))) == "55"


def str_read(proc_dir):
    return read_proc_cmdlines(proc_dir)


def test_engine_anchor_distinguishes_bf16_from_fp8(tmp_path):
    """The qwen38 (BF16) vs qwen38-fp8 false-positive class.

    An engine-anchored pattern with a trailing boundary must match ONLY its own
    process, even when the sibling's path is a string-suffix-extension of it.
    """
    p_bf16 = _mkproc(tmp_path, "bf16",
                     ["vllm", "serve", "/home/x/models/Qwen3.8-27B",
                      "--attention-backend", "TRITON_ATTN"], pid=61)
    p_fp8 = _mkproc(tmp_path, "fp8",
                    ["vllm", "serve", "/home/x/models/Qwen3.8-27B-FP8",
                      "--quantization", "fp8"], pid=62)
    table = read_proc_cmdlines(str(tmp_path))
    # anchored + trailing space: each matches only itself
    assert find_pid("vllm serve /home/x/models/Qwen3.8-27B ", table) == str(p_bf16)
    assert find_pid("vllm serve /home/x/models/Qwen3.8-27B-FP8 ", table) == str(p_fp8)


def test_unanchored_pattern_matches_both(tmp_path):
    """Demonstrates WHY the anchor is required: a bare-prefix pattern is a
    substring of the FP8 cmdline, so it wrongly matches the FP8 process too."""
    _mkproc(tmp_path, "fp8", ["vllm", "serve", "/home/x/models/Qwen3.8-27B-FP8"], pid=72)
    table = read_proc_cmdlines(str(tmp_path))
    # The OLD buggy pattern 'models/Qwen3.8-27B' matches the FP8 cmdline
    assert find_pid("models/Qwen3.8-27B", table) == "72"


def test_bad_regex_returns_none(tmp_path):
    _mkproc(tmp_path, "vllm", ["vllm", "serve", "x"], pid=88)
    assert find_pid("vllm serve [unclosed", read_proc_cmdlines(str(tmp_path))) is None


def test_empty_pattern_returns_none(tmp_path):
    _mkproc(tmp_path, "vllm", ["vllm", "serve", "x"], pid=99)
    assert find_pid("", read_proc_cmdlines(str(tmp_path))) is None
    assert find_pid(None, read_proc_cmdlines(str(tmp_path))) is None


def test_exclude_pid(tmp_path):
    _mkproc(tmp_path, "vllm", ["vllm", "serve", "/home/x/m"], pid=101)
    table = read_proc_cmdlines(str(tmp_path))
    assert find_pid("vllm serve", table, exclude_pid=101) is None
    assert find_pid("vllm serve", table, exclude_pid=99999) == "101"


def test_process_running_uses_proc_dir(tmp_path):
    _mkproc(tmp_path, "sglang", ["sglang", "serve", "--model-path", "/home/x/models/Qwen3.8-27B", "--tp", "1"], pid=102)
    assert process_running(
        "sglang serve --model-path /home/x/models/Qwen3.8-27B ",
        proc_dir=str(tmp_path), exclude_pid=0,
    ) == "102"
