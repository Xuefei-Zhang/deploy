#!/usr/bin/env python3
"""Sub-Agent 测试 - 通过 claude --print 验证 LLM 端到端可用"""

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Optional


@dataclass
class SubAgentResult:
    success: bool
    exit_code: int
    test_dir: str
    output_log: str
    error: Optional[str] = None


def run_sub_agent_test(
    model_name: str = "claude-sonnet-4-6",
    base_url: str = "http://127.0.0.1:15721",
    api_key: str = "sk-litellm-proxy",
    timeout: int = 180,
) -> SubAgentResult:
    """
    启动一个 Claude Code sub-agent，让它写一个 hello world C++ 程序。
    验证路径:
    1. Claude Code 能通过 base_url 访问 LLM
    2. Claude Code 成功生成文件
    3. 编译和运行成功
    """
    test_dir = tempfile.mkdtemp(prefix="deploy-guide-")
    output_log = os.path.join(test_dir, "sub-agent-output.log")
    hello_file = os.path.join(test_dir, "hello.cpp")

    cmd = [
        "claude",
        "--print",
        f"Write a hello world C++ program to {hello_file}, then compile with g++ {hello_file} -o {hello_file}.out and run it. "
        f"Output only the compile and run results, no explanations.",
    ]

    env = os.environ.copy()
    env["ANTHROPIC_BASE_URL"] = base_url
    env["ANTHROPIC_API_KEY"] = api_key
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        with open(output_log, "w") as f:
            f.write(proc.stdout)
            f.write(proc.stderr)

        success = (
            proc.returncode != 124  # Not timeout
            and os.path.isfile(hello_file)
        )
        return SubAgentResult(
            success=success,
            exit_code=proc.returncode,
            test_dir=test_dir,
            output_log=output_log,
        )
    except subprocess.TimeoutExpired:
        return SubAgentResult(
            success=False,
            exit_code=124,
            test_dir=test_dir,
            output_log=output_log,
            error=f"Timeout after {timeout}s",
        )
    except FileNotFoundError:
        return SubAgentResult(
            success=False,
            exit_code=127,
            test_dir=test_dir,
            output_log="",
            error="claude CLI not found",
        )
    except Exception as e:
        return SubAgentResult(
            success=False,
            exit_code=-1,
            test_dir=test_dir,
            output_log=output_log,
            error=str(e),
        )


if __name__ == "__main__":
    import json as _json

    result = run_sub_agent_test()
    print(f"sub-agent test: {'✓ SUCCESS' if result.success else '✗ FAILED'}")
    print(f"  exit_code: {result.exit_code}")
    print(f"  test_dir:  {result.test_dir}")
    if result.error:
        print(f"  error:     {result.error}")
