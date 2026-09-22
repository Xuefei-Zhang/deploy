#!/usr/bin/env python3
"""TypeSafe API smoke test — exercises all three primitives in ONE request.

Usage:
  export TYPESAFE_API_KEY=tsk_...          # from https://console.typesafe.ai/keys
  python3 tests/typesafe_smoke.py          # or: --key tsk_... / --state-file some.txt
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request

ENDPOINT = "https://api.typesafe.ai/v1/systemone"

# One request, three independent questions over the same state (they run in
# parallel per the skill's "compose and verify" guidance).
QUESTIONS = {
    # Choice: one of a defined set -> chosen option + full distribution
    "triage_bucket": {
        "type": "choice",
        "instructions": "Classify this support report into exactly one bucket",
        "criteria": {
            "fix": "A concrete bug with enough detail to reproduce and fix automatically",
            "quarantine": "Something is wrong but the report is ambiguous; isolate and re-check later",
            "escalate": "Beyond what an automated agent should handle (security, data loss, hardware)",
            "noise": "Not actionable: chatter, thanks, duplicates, or out of scope",
        },
    },
    # Noul: yes/no -> single probability of yes
    "is_regression": {
        "type": "noul",
        "instructions": "Does this report describe a regression of something that previously worked",
        "criteria": {
            "true": "Names a previously-working behavior that now fails",
            "false": "New feature request, first-time bug, or no prior state referenced",
        },
    },
    # Score: degree along an ordered dimension
    "severity": {
        "type": "score",
        "instructions": "How severe is the reported problem for an operator of a local LLM inference stack",
        "criteria": [
            "Cosmetic or doc-level; nothing is broken",
            "Degraded: something slower, noisier, or suboptimal but usable",
            "Broken: a workflow fails, but workarounds exist",
            "Down: the primary serving path or data path is unavailable",
        ],
    },
}

STATE = (
    "vLLM 0.21.0 with Qwen3.6-27B-FP8 stopped serving after yesterday's update. "
    "Port 9070 is listening but /v1/chat/completions returns 503 and the KV cache "
    "shows 0% utilization. Before the update, streaming worked fine. No GPU OOM in dmesg."
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", default=None, help="API key (default: $TYPESAFE_API_KEY)")
    ap.add_argument("--state", default=None, help="Override the demo state text")
    args = ap.parse_args()

    key = args.key or None
    if not key:
        import os

        key = os.environ.get("TYPESAFE_API_KEY")
    if not key:
        print("No key. Get one at https://console.typesafe.ai/keys, then:", file=sys.stderr)
        print("  export TYPESAFE_API_KEY=tsk_... && python3 tests/typesafe_smoke.py", file=sys.stderr)
        return 2

    payload = {
        "state": args.state or STATE,
        "model": "jev-latest",
        "questions": QUESTIONS,
    }
    req = urllib.request.Request(
        ENDPOINT,
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )

    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        print(f"HTTP {e.code}: {detail}", file=sys.stderr)
        return 1

    dt = time.time() - t0
    print(f"model   : {body.get('model')}   ({dt:.2f}s)")
    for qid, ans in body.get("answers", {}).items():
        kind = ans.get("type")
        if kind == "choice":
            dist = ", ".join(f"{k}={v:.2f}" for k, v in ans["probabilities"].items())
            print(f"choice  : {qid} = {ans['choice']}  (conf {ans['confidence']:.2f})  [{dist}]")
        elif kind == "noul":
            print(f"noul    : {qid} = {ans['noul']:.2f}")
        elif kind == "score":
            p = ", ".join(f"{k}={v:.2f}" for k, v in ans["probabilities"].items())
            print(f"score   : {qid} = {ans['score']:.2f}  (conf {ans['confidence']:.2f})  [{p}]")
    print(f"usage   : {body.get('usage')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
