#!/usr/bin/env python3
"""TypeSafe L1 triage judgments — SHADOW MODE.

Sends each pending issue to ONE System One call (4 Choice + 2 Noul),
applies the .loop/skills/triage.mds rules in code, and appends the raw
typed answers to .loop/triage-answers.jsonl for agreement analysis.
Auto CI notifications (label 'proxy-ci', set only by ci.yml) are
pre-filtered to noise in code — no API call.

Shadow mode NEVER changes behavior: it does not comment on issues, does
not write STATE.md, and does not gate the agent triage path. The agent
path stays the source of truth until the P2 switch.

Usage:
  python3 scripts/triage_judgments.py --selftest      # offline rule tests
  python3 scripts/triage_judgments.py --dry-run [-issue N]  # print state + questions
  python3 scripts/triage_judgments.py --shadow        # judge pending tasks (fallback: new open issues)
  python3 scripts/triage_judgments.py --issue N       # judge one issue

API key: env TYPESAFE_API_KEY, or ~/.config/deploy/typesafe.key (mode 600).
"""

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from typesafe_sdk import Choice, Noul, NoulCriteria

REPO_ROOT = Path(__file__).resolve().parent.parent
ANSWERS_FILE = REPO_ROOT / ".loop" / "triage-answers.jsonl"
KEY_FILE = Path.home() / ".config" / "deploy" / "typesafe.key"

# ── Rules lifted from .loop/skills/triage.mds (keep in sync) ─────────────
FROZEN_AREAS = [
    "nvfp4-prod/",
    "qwen35-9b-deepseek-prod/",
    "vllm-next/",
    "vllm-nightly/",
]
CRITICAL_CONSTRAINTS = [
    "flash-attn must NOT be installed (sm_120 compile failure)",
    "vLLM 0.21.0 Zero-Compile Mode; attention backend FLEX_ATTENTION",
    "port 9070 is exclusive - one model at a time",
]

# ── Thresholds (calibrate on this project's data during shadow phase) ──
FROZEN_THRESHOLD = 0.7     # Noul: any change lands in a frozen path
SAFETY_THRESHOLD = 0.7     # Noul: OOM / restore failure / proxy break
CONFIDENCE_FLOOR = 0.5     # Choice: below this -> quarantine
MAX_FIX_ATTEMPTS = 3       # pure code rule: consecutive failed fix attempts

TRIAGE_QUESTIONS = {
    "bucket": Choice(
        instructions="Which bucket does this deploy-project issue belong to?",
        criteria={
            "fix": {
                "what": "Actionable in this repo and resolvable by an agent "
                        "(docs, config, script fix)",
                "not_for": "Anything needing hardware changes, external "
                           "services, or architectural decisions",
            },
            "quarantine": "Uncertain - needs observation or more information "
                          "before acting",
            "escalate": {
                "what": "Beyond agent capability: GPU OOM, model restore "
                        "failure, proxy routing broken, security issues",
            },
            "noise": {
                "what": "Not actionable: already answered by docs, duplicate, "
                        "or out of scope for this project",
            },
        },
    ),
    "priority": Choice(
        instructions="Priority of this issue?",
        criteria={
            "high": "Breaks production serving or the triage loop itself",
            "medium": "Degraded but usable",
            "low": "Nice to have",
        },
    ),
    "readiness": Choice(
        instructions="Is this issue ready for work now?",
        criteria={
            "ready": "All needed information present, no open questions",
            "needs_discussion": "A design decision or ambiguity remains",
            "blocked": "Depends on external work or unavailable hardware",
        },
    ),
    "effort": Choice(
        instructions="Estimated effort to fix?",
        criteria={"small": None, "medium": None, "large": None},
    ),
    # Independent conditions -> independent Nouls, combined in code.
    "touches_frozen_area": Noul(
        instructions="Does fixing this issue require changing files under "
                     + ", ".join(FROZEN_AREAS) + "?",
        criteria=NoulCriteria(
            {
                "true": "Any required change lands in a frozen path",
                "false": "All required changes are outside frozen paths",
            }
        ),
    ),
    "needs_human_safety": Noul(
        instructions="Is this a GPU OOM, a model-restore failure, or a "
                     "proxy-routing break that an agent must not fix alone?",
    ),
}


# ── Helpers ──────────────────────────────────────────────────────────────

def load_api_key():
    """API key from env, then key file. None if unavailable."""
    key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    if key:
        return key
    if KEY_FILE.exists():
        return KEY_FILE.read_text().strip()
    return None


def load_harness():
    """Import loop-harness.py (hyphenated filename) for its data helpers."""
    path = REPO_ROOT / "scripts" / "loop-harness.py"
    spec = importlib.util.spec_from_file_location("loop_harness", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_state(task: dict, issue_data: dict, state_md: str) -> dict:
    """Named JSON state for the model (docs: prefer named fields)."""
    labels = [
        l.get("name") for l in issue_data.get("labels", []) if isinstance(l, dict)
    ]
    return {
        "issue": {
            "number": int(task["number"]),
            "title": task.get("title") or issue_data.get("title", ""),
            "body": issue_data.get("body", ""),
            "labels": labels,
        },
        "frozen_areas": FROZEN_AREAS,
        "critical_constraints": CRITICAL_CONSTRAINTS,
        "previous_handling": state_md[:1500],
    }


def is_ci_notification(issue_data: dict) -> bool:
    """Auto-generated CI failure notifications are noise by construction —
    the ci.yml notification job is the only thing that assigns the 'proxy-ci'
    label, so humans never have one. First shadow run (2026-09-21): the model
    misread these as proxy-routing failures (#36-39). Decided in code, no API call."""
    labels = [
        l.get("name", "") for l in issue_data.get("labels", []) if isinstance(l, dict)
    ]
    return "proxy-ci" in labels


def judge(state: dict):
    """One System One call. Raises on any API failure."""
    key = load_api_key()
    if not key:
        raise RuntimeError(f"no API key (env TYPESAFE_API_KEY or {KEY_FILE})")
    os.environ["TYPESAFE_API_KEY"] = key  # SDK client reads env
    from typesafe_sdk import TypeSafeClient

    with TypeSafeClient() as client:
        return client.system_one(state=state, questions=TRIAGE_QUESTIONS)


def apply_rules(answers: dict, fail_count: int = 0):
    """triage.mds rules as hard code. Returns (final_bucket, override)."""
    if fail_count >= MAX_FIX_ATTEMPTS:
        return "escalate", "fail_count"
    if answers["touches_frozen_area"].noul > FROZEN_THRESHOLD:
        return "noise", "frozen_area"
    if answers["needs_human_safety"].noul > SAFETY_THRESHOLD:
        return "escalate", "human_safety"
    if answers["bucket"].confidence < CONFIDENCE_FLOOR:
        return "quarantine", "low_confidence"
    return answers["bucket"].choice, None


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def judge_task(task: dict, state_md: str) -> dict:
    """Judge one issue; returns the JSONL record. Raises on hard failure."""
    harness = load_harness()
    issue_data = harness.get_issue_body(task["number"])
    if not issue_data:
        raise RuntimeError(f"gh issue view failed for #{task['number']}")
    if is_ci_notification(issue_data):
        title = task.get("title") or issue_data.get("title", "")
        return {
            "ts": utcnow(),
            "issue": task["number"],
            "title": title[:200],
            "model": None,
            "bucket": "noise",
            "bucket_raw": None,
            "confidence": None,
            "probabilities": None,
            "priority": None,
            "readiness": None,
            "effort": None,
            "frozen_area": None,
            "human_safety": None,
            "override": "ci_notification",
            "usage": None,
        }
    state = build_state(task, issue_data, state_md)
    response = judge(state)
    answers = response.answers
    final_bucket, override = apply_rules(answers)
    usage = response.usage
    return {
        "ts": utcnow(),
        "issue": task["number"],
        "title": state["issue"]["title"][:200],
        "model": response.model,
        "bucket": final_bucket,
        "bucket_raw": answers["bucket"].choice,
        "confidence": answers["bucket"].confidence,
        "probabilities": answers["bucket"].probabilities,
        "priority": answers["priority"].choice,
        "readiness": answers["readiness"].choice,
        "effort": answers["effort"].choice,
        "frozen_area": answers["touches_frozen_area"].noul,
        "human_safety": answers["needs_human_safety"].noul,
        "override": override,
        "usage": {
            "input_tokens": getattr(usage, "input_tokens", None),
            "output_tokens": getattr(usage, "output_tokens", None),
        },
    }


# ── Modes ────────────────────────────────────────────────────────────────

def list_open_issues() -> list[dict]:
    """Open issues via gh CLI — fallback signal source when task_list.md is
    absent (daily-triage is disabled, so Actions no longer generates it)."""
    try:
        r = subprocess.run(
            ["gh", "issue", "list", "--state", "open", "--json", "number,title"],
            capture_output=True, text=True, timeout=30, cwd=str(REPO_ROOT),
        )
        if r.returncode == 0:
            return json.loads(r.stdout)
    except Exception:
        pass
    return []


def already_judged(answers_file: Path = ANSWERS_FILE) -> set:
    """Issue numbers already recorded in the answers JSONL (dedup source)."""
    seen = set()
    if answers_file.exists():
        for line in answers_file.read_text(encoding="utf-8").splitlines():
            try:
                seen.add(json.loads(line)["issue"])
            except (json.JSONDecodeError, KeyError, TypeError):
                continue
    return seen


def run_shadow() -> int:
    """Judge all pending tasks, append raw answers to JSONL. Never fails hard."""
    if not load_api_key():
        print(f"shadow: no API key (env TYPESAFE_API_KEY or {KEY_FILE}) — skipped")
        return 0

    harness = load_harness()
    tasks = harness.read_task_list()
    if not tasks:
        # Fallback: task_list.md is Actions-generated and nothing produces it
        # right now (daily-triage disabled) — judge open issues not yet in the
        # answers JSONL so shadow data keeps accumulating (2026-09-21 decision).
        seen = already_judged()
        tasks = [
            {"number": str(i["number"]), "title": i.get("title", "")}
            for i in list_open_issues()
            if str(i["number"]) not in seen
        ]
        if not tasks:
            print("shadow: no pending tasks, no new open issues")
            return 0
        print(f"shadow: task_list empty — judging {len(tasks)} new open issue(s)")
    state_md = harness.read_state()

    ANSWERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    ok, err = 0, 0
    for task in tasks:
        try:
            rec = judge_task(task, state_md)
            with open(ANSWERS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            override = f" (override: {rec['override']})" if rec["override"] else ""
            conf = (
                f"conf={rec['confidence']:.2f}"
                if rec["confidence"] is not None
                else "conf=n/a"
            )
            print(f"shadow: #{rec['issue']} -> {rec['bucket']}{override} ({conf})")
            ok += 1
        except Exception as e:
            err += 1
            print(f"shadow: #{task['number']} failed: {e}", file=sys.stderr)
    print(f"shadow: {ok}/{len(tasks)} judged, {err} errors, -> {ANSWERS_FILE.name}")
    return 0


def selftest() -> int:
    """Offline rule tests — no network, no gh, no API."""
    from typesafe_sdk import ChoiceAnswer, NoulAnswer

    def choice(opt, conf, probs):
        return ChoiceAnswer(
            type="choice", choice=opt, confidence=conf, probabilities=probs
        )

    def noul(p):
        return NoulAnswer(type="noul", noul=p)

    base = {
        "bucket": choice(
            "fix", 0.9, {"fix": 0.9, "quarantine": 0.05, "escalate": 0.03, "noise": 0.02}
        ),
        "touches_frozen_area": noul(0.05),
        "needs_human_safety": noul(0.1),
    }

    # 1. plain confident fix passes through
    assert apply_rules(base) == ("fix", None)
    # 2. frozen area overrides to noise
    a = dict(base, touches_frozen_area=noul(0.8))
    assert apply_rules(a) == ("noise", "frozen_area")
    # 3. human safety overrides to escalate
    a = dict(base, needs_human_safety=noul(0.9))
    assert apply_rules(a) == ("escalate", "human_safety")
    # 4. low confidence -> quarantine
    a = dict(
        base,
        bucket=choice("fix", 0.3, {"fix": 0.5, "noise": 0.4, "quarantine": 0.05, "escalate": 0.05}),
    )
    assert apply_rules(a) == ("quarantine", "low_confidence")
    # 5. fail-count rule is pure code, no model involved
    assert apply_rules(base, fail_count=3) == ("escalate", "fail_count")
    # 6. CI notification pre-filter: 'proxy-ci' label is set only by the
    #    ci.yml notification job -> noise in code, no model involved
    assert is_ci_notification({"labels": [{"name": "proxy-ci"}, {"name": "failure"}]})
    assert is_ci_notification({"labels": [{"name": "proxy-ci"}]})
    assert not is_ci_notification({"labels": [{"name": "bug"}]})
    assert not is_ci_notification({"labels": []})
    assert not is_ci_notification({})
    # 7. already_judged parses the answers JSONL (fallback dedup source)
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        f.write('{"issue": "36"}\nnot-json\n{"issue": "13"}\n')
        tmp = f.name
    assert already_judged(Path(tmp)) == {"36", "13"}
    assert already_judged(Path("/nonexistent/answers.jsonl")) == set()
    os.unlink(tmp)

    # state shape
    st = build_state(
        {"number": "42", "title": "t"},
        {"body": "b", "labels": [{"name": "bug"}]},
        "STATE",
    )
    assert st["issue"] == {"number": 42, "title": "t", "body": "b", "labels": ["bug"]}
    assert st["frozen_areas"] == FROZEN_AREAS
    assert len(TRIAGE_QUESTIONS) == 6

    print("selftest: all rules OK")
    return 0


def dry_run(issue_num: str | None) -> int:
    """Print state + questions. No API call."""
    harness = load_harness()
    state_md = harness.read_state()
    if issue_num:
        issue_data = harness.get_issue_body(issue_num)
        if not issue_data:
            print(f"dry-run: could not fetch issue #{issue_num} via gh")
            return 1
        task = {"number": issue_num, "title": issue_data.get("title", "")}
    else:  # synthetic issue — no network at all
        task = {"number": "0", "title": "demo: KV cache usage metric missing"}
        issue_data = {
            "body": "The /metrics endpoint does not expose KV cache usage.",
            "labels": [{"name": "enhancement"}],
        }
    state = build_state(task, issue_data, state_md)
    print(json.dumps(state, indent=2, ensure_ascii=False)[:2000])
    print("\nquestions:")
    print(
        json.dumps(
            {
                k: {"instructions": q.instructions, "criteria": str(q.criteria)}
                for k, q in TRIAGE_QUESTIONS.items()
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="TypeSafe L1 triage judgments (shadow mode)"
    )
    parser.add_argument(
        "--shadow", action="store_true", help="judge all pending tasks, append JSONL"
    )
    parser.add_argument("--issue", metavar="N", help="judge a single issue number")
    parser.add_argument(
        "--dry-run", action="store_true", help="print state + questions, no API call"
    )
    parser.add_argument("--selftest", action="store_true", help="offline rule tests")
    args = parser.parse_args()

    if args.selftest:
        return selftest()
    if args.dry_run:
        return dry_run(args.issue)
    if args.shadow:
        return run_shadow()
    if args.issue:
        if not load_api_key():
            print(f"no API key (env TYPESAFE_API_KEY or {KEY_FILE})")
            return 1
        harness = load_harness()
        issue_data = harness.get_issue_body(args.issue)
        if not issue_data:
            print(f"could not fetch issue #{args.issue} via gh")
            return 1
        task = {"number": args.issue, "title": issue_data.get("title", "")}
        try:
            rec = judge_task(task, harness.read_state())
        except Exception as e:
            print(f"judge failed: {e}")
            return 1
        ANSWERS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(ANSWERS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(json.dumps(rec, indent=2, ensure_ascii=False))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
