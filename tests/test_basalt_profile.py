"""Offline checks for the optional Qwen4 Basalt profile. No real units or ports."""
import io
import json
from pathlib import Path
import runpy
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "model-deploy"
NAME = "basalt-qwen4-nvfp4-prod"
FOLDER = ROOT / NAME
CLI = FOLDER / "basalt_qwen4_nvfp4"
SERVICE = "basalt-qwen4-nvfp4.service"
PREVIEW = "basalt-qwen4-preview.service"


def test_runtime_config_and_e2e_match_profile():
    source = yaml.safe_load((DEPLOY / "models" / f"{NAME}.yaml").read_text())
    registered = yaml.safe_load((DEPLOY / "config.yaml").read_text())["profiles"][NAME]
    runtime = json.loads((FOLDER / "basalt.json").read_text())
    assert runtime["server"] == {"host": "127.0.0.1", "port": registered["port"]}
    assert runtime["version"] == 2
    assert runtime["models"] == [dict(source["basalt"], model=registered["model"],
                                       alias=registered["served_name"])]
    assert registered["pgrep_pattern"] == source["model"]["pgrep_pattern"]
    assert registered["systemd_service"] == source["service"]["name"]
    assert Path(registered["start_script"]).name == CLI.name
    e2e = runpy.run_path(str(DEPLOY / "e2e-test.py"))
    cfg = e2e["load_profile_config"](NAME).deploy
    assert e2e["build_deploy_command"](cfg) == ["bash", str(Path.home() / "deploy" / NAME / "start.sh")]


def test_quick_suite_targets_registered_basalt_unit(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from perfcheck import suite

    profile = yaml.safe_load((DEPLOY / "models" / f"{NAME}.yaml").read_text())
    assert suite.PROFILES[NAME] == {
        "model": profile["model"]["served_name"],
        "port": profile["network"]["port"],
        "unit": profile["service"]["name"] + ".service",
    }
    assert suite.DEFAULT_PROFILE != NAME


@pytest.mark.parametrize("status,loaded", [("loading", False), ("loaded", True)])
def test_basalt_readiness_and_actions(monkeypatch, status, loaded):
    monkeypatch.syspath_prepend(str(DEPLOY))
    import tui_topology
    import ctx_check
    tui = runpy.run_path(str(DEPLOY / "deploy-tui.py"))
    data = {"data": [{"owned_by": "basalt", "status": {"value": status},
                      "id": "alias", "context_length": 262144}]}
    probe = lambda *args, **kwargs: (True, data, None)
    monkeypatch.setattr(tui_topology, "check_http_health", probe)
    assert tui_topology.check_vllm_health()["ok"] is loaded
    profiles = {NAME: {"engine": "basalt", "pgrep_pattern": "worker", "start_script": str(CLI)}}
    env = tui["refresh_status"].__globals__
    monkeypatch.setitem(env, "check_http_health", probe)
    monkeypatch.setitem(env, "load_profiles", lambda: ({}, profiles))
    monkeypatch.setitem(env, "process_running", lambda pattern: "10")
    monkeypatch.setitem(env, "process_age_seconds", lambda pid: 10)
    state = tui["refresh_status"](profiles, {})[NAME]
    assert state["healthy"] is loaded
    assert tui["backend_action_cli"]() == str(CLI)
    monkeypatch.setattr(ctx_check.urllib.request, "urlopen",
                        lambda *a, **kw: io.BytesIO(json.dumps(data).encode()))
    assert ctx_check.fetch_server("http://test.invalid") == (262144, "alias", "")


@pytest.fixture
def wrapper(tmp_path):
    # Isolate the shared shell helpers, service manager and state files.
    home = tmp_path
    root = home / "deploy"
    for d in ("common", "deploy-lib"):
        (root / d).mkdir(parents=True)
    (root / "common/desired-state.sh").write_text(
        'set_desired_state() { echo "$1" > "$HOME/desired"; }\n')
    (root / "common/port9070-guard.sh").write_text('guard_port9070() { return "$BUSY"; }\n')
    (root / "deploy-lib/litellm-register.sh").write_text(
        'DEPLOY_DIR="$HOME/deploy"\nregister_litellm() { echo route >> "$HOME/actions"; return "$FAIL"; }\n')
    (home / "systemctl").write_text("""#!/bin/bash
case "$2" in
    is-active) [[ -f "$HOME/$4" ]] ;;
    start) echo "start $3" >> "$HOME/actions"; touch "$HOME/$3" ;;
    stop) echo "stop $3" >> "$HOME/actions"; rm -f "$HOME/$3" ;;
    *) exit 99 ;;
esac
""")
    (home / "python3").write_text('#!/bin/bash\necho ready >> "$HOME/actions"\n')
    for script in ("python3", "systemctl"):
        (home / script).chmod(0o755)

    def invoke(action, busy="0", fail="0"):
        env = dict(HOME=str(home), PATH=f"{home}:/usr/bin:/bin", BUSY=busy, FAIL=fail,
                   CURRENT_MODEL_FILE=str(home / "current"))
        return subprocess.run([CLI, action], env=env, timeout=5, capture_output=True).returncode

    return invoke


def test_only_explicit_start_updates_runtime_selection(wrapper, tmp_path):
    assert wrapper("status") == 0
    assert wrapper("start", busy="1") != 0
    assert not (tmp_path / "current").exists()
    assert wrapper("start") == 0
    assert (tmp_path / "actions").read_text().splitlines() == [f"start {SERVICE}", "ready", "route"]
    assert (tmp_path / "current").read_text().strip() == CLI.name
    assert (tmp_path / "desired").read_text().strip() == "running"
    assert wrapper("stop") == 0
    assert (tmp_path / "desired").read_text().strip() == "stopped"
    assert not (tmp_path / SERVICE).exists()


def test_failed_registration_stops_only_a_new_unit(wrapper, tmp_path):
    assert wrapper("start", fail="1") != 0
    assert not (tmp_path / SERVICE).exists()
    assert not (tmp_path / "current").exists()
    (tmp_path / PREVIEW).touch()
    assert wrapper("start", fail="1") != 0
    assert (tmp_path / PREVIEW).exists()
    assert wrapper("stop") == 0
    assert not (tmp_path / PREVIEW).exists()
