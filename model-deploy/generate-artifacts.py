#!/usr/bin/env python3
"""
Generate deployment artifacts from model.yaml profiles.

Reads model.yaml from model-deploy/models/ and renders Jinja2 templates
to produce: start.sh, systemd unit, e2e-test.sh, e2e-test-config, proxy profile.

Usage:
    python3 model-deploy/generate-artifacts.py              # Generate all profiles
    python3 model-deploy/generate-artifacts.py vllm-prod    # Generate one profile
    python3 model-deploy/generate-artifacts.py --dry-run    # Show diffs only
"""

from __future__ import annotations

import argparse
import difflib
import json
import subprocess
import sys
from pathlib import Path

import jinja2
import yaml

# Derive from this script's location (model-deploy/ is a direct child of the
# deploy root) so the generator is safe to run from any checkout/worktree.
DEPLOY_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = DEPLOY_ROOT / "model-deploy" / "templates"
MODELS_DIR = DEPLOY_ROOT / "model-deploy" / "models"
PROFILES_DIR = DEPLOY_ROOT / "proxy-switch" / "profiles"

jinja_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
    trim_blocks=True,
    lstrip_blocks=True,
)

# ── Artifact registry ──────────────────────────────────────

ARTIFACTS = [
    # (output_path_func, template_name)
    (lambda p: DEPLOY_ROOT / p["folder"] / "start.sh", "start.sh.j2"),
    (
        lambda p: DEPLOY_ROOT / p["folder"] / "services" / f"{p['service']['name']}.service",
        "service.j2",
    ),
    (lambda p: DEPLOY_ROOT / p["folder"] / "e2e-test.sh", "e2e-test.sh.j2"),
    (
        lambda p: DEPLOY_ROOT / "model-deploy" / "e2e-test-config" / f"{p['id']}.yaml",
        "e2e-test-config.j2",
    ),
    (lambda p: PROFILES_DIR / f"{p['id']}.json", "proxy-profile.j2"),
]

# sidecar 类 profile（kind: embedding）不是聊天链路：它没有对话 e2e，也不该在
# proxy-switch/profiles/ 里留下一条会被人当成「可切换链路」的条目。生成
# start.sh + systemd unit 就够，其余跳过。
EMBEDDING_SKIP_TEMPLATES = {"e2e-test.sh.j2", "e2e-test-config.j2", "proxy-profile.j2"}

# ── Rendering ────────────────────────────────────────────────

def build_context(profile: dict) -> dict:
    """Build Jinja2 context from model.yaml profile."""
    ctx = {
        "id": profile["id"],
        "kind": profile.get("kind", "chat"),
        "folder": profile["folder"],
        "model": profile["model"],
        "service": profile["service"],
        "engine": profile["engine"],
        "network": profile["network"],
        "proxy": profile.get("proxy", {"enabled": False}),
        "startup": profile.get("startup", {"timeout_seconds": 180}),
        "offload": profile.get("offload", {"wait_seconds": 10, "verify_port_freed": True}),
        "fail_safe": profile.get("fail_safe", {"enabled": False}),
        "tests": profile.get("tests", {}),
        "description": profile.get("description", ""),
        # 已退役 profile（权重已删除）——生成物据此自行禁用，见 models/sglang-prod.yaml
        "retired": profile.get("retired", False),
        "retired_at": profile.get("retired_at", ""),
    }
    engine_type = profile["engine"]["type"]
    if engine_type == "vllm":
        vllm = profile.get("vllm", {})
        ctx["vllm"] = vllm
    elif engine_type == "llama-server":
        ctx["llama_server"] = profile.get("llama_server", {})
    elif engine_type == "sglang":
        ctx["sglang"] = profile.get("sglang", {})
    elif engine_type == "freetoken":
        ctx["freetoken"] = profile.get("freetoken", {})
    elif engine_type == "basalt":
        ctx["basalt"] = profile["basalt"]
    return ctx

def render_artifact(profile: dict, path_func, template_name):
    ctx = build_context(profile)
    tmpl = jinja_env.get_template(template_name)
    content = tmpl.render(ctx).rstrip("\n") + "\n"
    out_path = path_func(profile)
    return out_path, content

# ── File writing ────────────────────────────────────────────────

def write_or_diff(out_path: Path, content: str, dry_run: bool) -> bool:
    """Write content or show diff. Return True if there's a change."""
    rel = out_path.relative_to(DEPLOY_ROOT)

    if out_path.exists():
        old = out_path.read_text()
        if old == content:
            print(f"  [ok] {rel} (unchanged)")
            return False
        if dry_run:
            print(f"\n  [changed] {rel}")
            for line in difflib.unified_diff(
                old.splitlines(keepends=True),
                content.splitlines(keepends=True),
                f"a/{rel}",
                f"b/{rel}",
            ):
                print(f"    {line.rstrip()}")
            return True
    else:
        if dry_run:
            print(f"  [create] {rel} ({len(content)} bytes)")
            return True

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content)
    print(f"  [{rel} ({len(content)} bytes)")
    return True

# ── Main ─────────────────────────────────────────────────────

# ── Gate: pgrep pattern collisions ────────────────────────────

def _approx_cmdline(p: dict) -> str:
    m = p["model"]["path"]
    eng = p["engine"]["type"]
    if eng == "vllm":
        return f"vllm serve {m}"
    if eng == "sglang":
        return f"sglang serve --model-path {m}"
    if eng == "llama-server":
        return f"llama-server --model {m}"
    if eng == "freetoken":
        return f"ft serve --model-path {m}"
    if eng == "basalt":
        return f"basalt --serve --model {m}"
    return m

def check_pgrep_collisions(profiles: dict) -> list[str]:
    """Detect pgrep patterns that could match a SIBLING profile's cmdline.

    Patterns are used as plain substrings by pgrep -f / /proc scanning, so a
    pattern is unsafe if it is a substring of another profile's approximate
    command line. This catches the qwen38 (BF16) vs qwen38-fp8 false-positive
    class that produces false-green status, and identical-pattern siblings
    that defeat the watchdog's model detection (2026-10-15: coder390 eval vs
    mixed — same model dir, different port; the trailing-space boundary
    anchor must be appended to the approximation too, or the comparison
    silently passes).
    """
    collisions = []
    ids = sorted(profiles)
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            for pat, other, owner in (
                (profiles[a]["model"]["pgrep_pattern"], b, a),
                (profiles[b]["model"]["pgrep_pattern"], a, b),
            ):
                if pat and pat in _approx_cmdline(profiles[other]) + " ":
                    collisions.append(
                        f"{owner} pattern {pat!r} matches {other} cmdline"
                    )
    return collisions

def check_missing_cli_wrappers(profiles: dict) -> list[str]:
    """Profiles missing their hand-maintained CLI wrapper (port 9070 only).

    The deploy TUI resolves start_script from the YAML; a missing wrapper
    silently falls back to `systemctl --user start`, which returns when
    systemd forks the process and reports a half-loaded 27B as deployed
    (2026-10-15 incident: sglang-coder390-mixed + sglang-prod missing).
    Eval/parallel profiles on other ports are not TUI-deployed.
    """
    missing = []
    for pid, prof in profiles.items():
        cli = (prof.get("service") or {}).get("cli_name")
        if not cli:
            continue
        if (prof.get("network") or {}).get("port", 9070) != 9070:
            continue
        wrapper = DEPLOY_ROOT / (prof.get("folder") or pid) / cli
        if not wrapper.is_file():
            missing.append(f"{pid}: expected {wrapper.relative_to(DEPLOY_ROOT)}")
    return missing


def main():
    parser = argparse.ArgumentParser(
        description="Generate deployment artifacts from model.yaml profiles"
    )
    parser.add_argument("profile", nargs="?", help="Profile ID (e.g. vllm-prod). Omit for all profiles")
    parser.add_argument("--dry-run", action="store_true", help="Show diffs only")
    parser.add_argument("--check", action="store_true",
                        help="Drift gate: report drift without writing; exit 1 if any drift")
    parser.add_argument("--no-restart", action="store_true",
                        help="Skip the LiteLLM proxy restart after writing")
    args = parser.parse_args()
    if args.check:
        args.dry_run = True  # check implies read-only

    # Load profiles
    profiles = {}
    for yml in sorted(MODELS_DIR.glob("*.yaml")):
        data = yaml.safe_load(yml.read_text())
        profiles[data["id"]] = data

    # Gate: pgrep collisions (global property — check all profiles always)
    collisions = check_pgrep_collisions(profiles)
    if collisions:
        print("\nPGRP COLLISIONS DETECTED — a pattern must not match a sibling's cmdline:")
        for c in collisions:
            print(f"  ✗ {c}")
        print("  Anchor with engine form + trailing boundary, e.g.:")
        print('  pgrep_pattern: "vllm serve /path/to/Model "')
        sys.exit(1)

    if args.profile:
        if args.profile not in profiles:
            print(f"Error: profile '{args.profile}' not found. Available: {', '.join(sorted(profiles))}")
            sys.exit(1)
        target_ids = [args.profile]
    else:
        target_ids = sorted(profiles)

    changed = False
    for pid in target_ids:
        profile = profiles[pid]
        print(f"\n=== {pid} ({profile['engine']['type']}) ===")
        artifacts = ARTIFACTS
        if profile["engine"]["type"] == "basalt":
            artifacts = [*ARTIFACTS, (lambda p: DEPLOY_ROOT / p["folder"] / "basalt.json", "basalt.json.j2")]
        for path_func, tmpl_name in artifacts:
            if profile.get("kind") == "embedding" and tmpl_name in EMBEDDING_SKIP_TEMPLATES:
                print(f"  [skip] {tmpl_name} (kind=embedding：sidecar 无对话 e2e / proxy profile)")
                continue
            try:
                out_path, content = render_artifact(profile, path_func, tmpl_name)
                if write_or_diff(out_path, content, args.dry_run):
                    changed = True
            except Exception as e:
                print(f"  [ERROR] {tmpl_name}: {e}")
                sys.exit(1)


    print()
    if args.check:
        # CLI wrapper presence — hand-maintained (not generated), so the
        # artifact loop above cannot see them. See check_missing_cli_wrappers.
        missing_clis = check_missing_cli_wrappers(profiles)
        if missing_clis:
            print("\nCLI WRAPPERS MISSING — deploy-tui falls back to systemctl "
                  "start (no readiness gate):")
            for m in missing_clis:
                print(f"  ✗ {m}")
            sys.exit(1)
        if changed:
            print("\nDRIFT DETECTED - run without --check to regenerate, or review the diffs above.")
            sys.exit(1)
        print("\nNo drift detected. All artifacts match their source-of-truth YAMLs.")
        return
    if args.dry_run and not changed:
        print("No changes needed.")
    elif args.dry_run:
        print("Changes staged for review. Run without --dry-run to apply.")
    else:
        print("Artifacts written.")
        if args.no_restart:
            print("\nLiteLLM proxy restart skipped (--no-restart).")
            return
        # Trigger LiteLLM proxy restart to pick up any config changes
        # (config may have been regenerated by start-litellm.sh or register_litellm)
        print("\nRestarting LiteLLM proxy to pick up config changes...")
        result = subprocess.run(
            ["bash", str(DEPLOY_ROOT / "proxy-switch" / "start-litellm.sh"), "--force", "--no-config"],
            capture_output=True, text=True
        )
        if result.returncode == 0:
            print("  ✓ LiteLLM proxy restarted successfully")
        else:
            print(f"  ✗ LiteLLM proxy restart failed (exit code {result.returncode}):")
            print(result.stderr[:500])
            print("  Run 'bash ~/deploy/proxy-switch/start-litellm.sh --force' manually to fix.")

if __name__ == "__main__":
    main()
