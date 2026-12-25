"""Exercise the boot readiness gate with fake probes and lifecycle commands."""

import runpy
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "model-ready-check.sh"


@pytest.mark.parametrize(
    ("backend", "proxy"),
    [(False, True), (True, False), (False, False), (True, True)],
    ids=["backend-loading", "proxy-down", "stack-down", "ready"],
)
def test_readiness_gate_does_not_recycle_model(tmp_path, monkeypatch, backend, proxy):
    actions = tmp_path / "actions"
    commands = {
        "python3": """
if [[ $2 == *check_backend* ]]; then
    [[ $BACKEND_READY == 1 ]]
else
    [[ $PROXY_READY == 1 ]]
fi
""",
        "model-cli": 'printf "%s\\n" "$*" >> "$MODEL_ACTIONS"\n',
        "sleep": "exit 0\n",
    }
    for command, body in commands.items():
        path = tmp_path / command
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)

    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("DEFAULT_MODEL_CLI", "model-cli")
    monkeypatch.setenv("MODEL_ACTIONS", str(actions))
    monkeypatch.setenv("BACKEND_READY", str(int(backend)))
    monkeypatch.setenv("PROXY_READY", str(int(proxy)))

    ready = backend and proxy
    harness = runpy.run_path(str(ROOT / "scripts" / "loop-harness.py"))
    assert harness["check_model_ready"]() == ready
    assert not actions.exists(), actions.read_text() if actions.exists() else ""

    for args in ([], ["--check-only"]):
        result = subprocess.run(["bash", str(PROBE), *args], capture_output=True, timeout=5)
        assert result.returncode == (0 if ready else 1), result.stdout
        assert not actions.exists(), actions.read_text() if actions.exists() else ""
