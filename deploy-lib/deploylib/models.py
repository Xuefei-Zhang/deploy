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


def _cli_name(profile: dict, profile_id: str) -> str:
    return (profile.get("service") or {}).get("cli_name") or profile_id


def known_cli_names(models: Optional[Dict[str, dict]] = None) -> List[str]:
    """The set of model CLIs the watchdog may restore, derived from YAML.

    Replaces the hardcoded ``KNOWN_MODELS=(...)`` in scripts/watchdog.sh.
    Returns sorted, de-duplicated cli_names.
    """
    if models is None:
        models = load_models()
    seen = set()
    for pid, prof in models.items():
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
