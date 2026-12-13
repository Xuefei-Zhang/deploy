"""Model registry derived from ``model-deploy/models/*.yaml``.

The YAML profiles are the single source of truth for the deploy topology. This
module lets a Python consumer (the watchdog's detection, the CLIs, tests) ask
"which model CLI owns this process?" without a hardcoded ``KNOWN_MODELS`` list
— the list is *derived*, so adding a model in YAML is enough.

Stdlib + PyYAML only.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional

import yaml


def _default_models_dir() -> Path:
    # deploylib/models.py  ->  deploy-lib/  ->  <deploy root>/model-deploy/models
    return Path(__file__).resolve().parents[2] / "model-deploy" / "models"


def load_models(models_dir: Optional[Path] = None) -> Dict[str, dict]:
    """Return ``{profile_id: parsed_yaml}`` for every ``*.yaml`` in the dir.

    Files that fail to parse are skipped (a broken file shouldn't blank out
    the whole registry); the caller can re-glob and check if it cares.
    """
    d = Path(models_dir) if models_dir else _default_models_dir()
    out: Dict[str, dict] = {}
    if not d.is_dir():
        return out
    for yml in sorted(d.glob("*.yaml")):
        try:
            data = yaml.safe_load(yml.read_text())
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(data, dict) and data.get("id"):
            out[data["id"]] = data
    return out


def _pgrep_of(profile: dict) -> Optional[str]:
    return (profile.get("model") or {}).get("pgrep_pattern")


def is_chain(profile: dict) -> bool:
    """Is this profile a *chain* (a switchable model CLI) or a sidecar?

    ``kind: embedding`` profiles (e.g. the RAG sidecar on 9075) are attach-only:
    they have a pgrep_pattern so status can see them, but they are NOT
    switchable chains. Including them in chain identity has a real failure mode:
    the watchdog takes ``pgrep -af 'sglang serve|...' | head -1`` and restores
    whatever CLI that resolves to — if the sidecar wins that race, the watchdog
    would try to restore a CLI that does not exist, i.e. exactly the
    2026-10-15 "silently restored the wrong model" incident in a new outfit.
    """
    return profile.get("kind") != "embedding"


def _cli_name(profile: dict, profile_id: str) -> str:
    return (profile.get("service") or {}).get("cli_name") or profile_id


def serve_log_path(profile: dict, profile_id: str) -> Optional[str]:
    """Where does this profile's engine write its ``serve.log``?

    Authority: the unit's own ``StandardOutput`` (``engine.systemd_extra``),
    because that is what the process actually writes to. Fall back to the
    conventional ``logs/<folder without -prod>/serve.log``.

    Single source of truth for this mapping — ``scripts/boot-load-profile.py``
    and ``deploylib/bootphase.py`` both read the log through here, so a new
    profile never has to be wired into two places by hand.
    """
    so = ((profile.get("engine") or {}).get("systemd_extra") or {}).get("StandardOutput") or ""
    m = re.search(r"append:(\S+)", so)
    if m:
        return m.group(1)
    folder = profile.get("folder") or profile_id
    if folder.endswith("-prod"):
        folder = folder[:-len("-prod")]
    return str(Path(__file__).resolve().parents[2] / "logs" / folder / "serve.log")


def boot_default_profile(models: Optional[Dict[str, dict]] = None) -> Optional[str]:
    """Which profile does the boot start? → the model unit linked into default.target.

    The boot path is the one path that does NOT go through a CLI wrapper, so it
    cannot ask "what is running" — it has to know what *should* be running.
    This is the mapping that says so: a model unit symlinked into
    ``~/.config/systemd/user/default.target.wants/`` is the boot default.

    Single source of truth — ``scripts/boot-load-profile.py``,
    ``scripts/post-start-link.sh`` and ``deploylib/bootphase.py`` all read it
    from here.
    """
    if models is None:
        models = load_models()
    wants = Path.home() / ".config" / "systemd" / "user" / "default.target.wants"
    if not wants.is_dir():
        return None
    for link in sorted(wants.iterdir()):
        if not link.name.endswith(".service"):
            continue
        svc = link.name[:-len(".service")]
        for pid, prof in models.items():
            if (prof.get("service") or {}).get("name") == svc:
                return pid
    return None


def known_cli_names(models: Optional[Dict[str, dict]] = None) -> List[str]:
    """The set of model CLIs the watchdog may restore, derived from YAML.

    Replaces the hardcoded ``KNOWN_MODELS=(...)`` in scripts/watchdog.sh.
    Returns sorted, de-duplicated cli_names.
    """
    if models is None:
        models = load_models()
    seen = set()
    for pid, prof in models.items():
        if not is_chain(prof):
            continue  # sidecar（kind: embedding）不可被 watchdog「恢复」
        seen.add(_cli_name(prof, pid))
    return sorted(seen)


def detect_cli_name(cmdline: str, models: Optional[Dict[str, dict]] = None) -> Optional[str]:
    """Given a process's full cmdline, return the model CLI that owns it.

    Matches the profile whose ``pgrep_pattern`` (an ERE, same semantics as
    ``pgrep -f``) is found in the cmdline. Because patterns are engine-anchored
    (enforced by the generator's pgrep-collision gate), at most one profile
    matches a well-formed cmdline; if several do, the longest (most specific)
    pattern wins.
    """
    if not cmdline:
        return None
    if models is None:
        models = load_models()
    best_cli: Optional[str] = None
    best_len = -1
    for pid, prof in models.items():
        if not is_chain(prof):
            continue  # sidecar 不会被读成「当前链路」
        pat = _pgrep_of(prof)
        if not pat:
            continue
        try:
            rx = re.compile(pat)
        except re.error:
            continue
        if rx.search(cmdline) and len(pat) > best_len:
            best_cli = _cli_name(prof, pid)
            best_len = len(pat)
    return best_cli
