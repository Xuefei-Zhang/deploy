#!/usr/bin/env python3
"""Minimal A2A v1.0 JSON-RPC client — stdlib only, no SDK dependency.

For talking to the local A2A workers (a2a/worker.py) from plain Python
environments (e.g. scripts/loop-harness.py running on system python3).

API (import or CLI):
    card = get_agent_card(base_url)
    task = run_agent(base_url, "do X", timeout=300)   # returns final Task
    text = artifact_text(task)                        # artifact body

CLI:
    a2a_client.py <base_url> "task text" [--timeout 300]
    a2a_client.py --card <base_url>

Terminal states: completed / failed / canceled / rejected.
"""

import json
import sys
import time
import uuid
import urllib.error
import urllib.request

A2A_VERSION = "1.0"

TERMINAL_STATES = {
    "TASK_STATE_COMPLETED",
    "TASK_STATE_FAILED",
    "TASK_STATE_CANCELED",
    "TASK_STATE_REJECTED",
}


class A2AError(RuntimeError):
    pass


def _rpc(base_url: str, method: str, params: dict, timeout: float) -> dict:
    """POST one JSON-RPC 2.0 request to {base_url}/a2a/jsonrpc."""
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    ).encode()
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/a2a/jsonrpc",
        data=body,
        headers={
            "Content-Type": "application/json",
            "A2A-Version": A2A_VERSION,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read())
    if "error" in payload:
        raise A2AError(f"{method}: {payload['error']}")
    return payload["result"]


def get_agent_card(base_url: str, timeout: float = 10) -> dict:
    url = f"{base_url.rstrip('/')}/.well-known/agent-card.json"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read())


def send_message(base_url: str, text: str, timeout: float) -> dict:
    """Send a one-shot user message. Returns Task (or bare Message)."""
    result = _rpc(
        base_url,
        "SendMessage",
        {
            "message": {
                "role": "ROLE_USER",
                "message_id": str(uuid.uuid4()),
                "parts": [{"text": text}],
            }
        },
        timeout,
    )
    # v1.0 responses come back as protobuf JSON with a task/message wrapper.
    if "task" in result:
        return result["task"]
    if "message" in result:
        return result["message"]
    return result


def get_task(base_url: str, task_id: str, timeout: float = 10) -> dict:
    return _rpc(base_url, "GetTask", {"id": task_id}, timeout)


def run_agent(
    base_url: str,
    text: str,
    timeout: float = 300,
    poll_interval: float = 2.0,
) -> dict:
    """Send a task, poll until a terminal state, return the final Task."""
    first = send_message(base_url, text, timeout)
    task_id = first.get("id")
    if not task_id:
        # Direct Message response — already terminal, no task tracking.
        return first

    deadline = time.monotonic() + timeout
    task = first
    while time.monotonic() < deadline:
        state = task.get("status", {}).get("state", "")
        if state in TERMINAL_STATES:
            return task
        time.sleep(poll_interval)
        task = get_task(base_url, task_id)
    raise A2AError(f"task {task_id} not finished within {timeout:.0f}s")


def artifact_text(task: dict) -> str:
    """Concatenate text parts of all task artifacts."""
    out = []
    for art in task.get("artifacts", []) or []:
        for part in art.get("parts", []) or []:
            if part.get("text"):
                out.append(part["text"])
    return "\n".join(out)


def main() -> int:
    if len(sys.argv) < 3 or sys.argv[1] == "--card":
        base = sys.argv[1] if sys.argv[1] != "--card" else sys.argv[2]
        card = get_agent_card(base)
        print(
            json.dumps(
                {
                    "name": card.get("name"),
                    "url": card.get("supportedInterfaces", [{}])[0].get("url")
                    if card.get("supportedInterfaces")
                    else None,
                    "skills": [s.get("id") for s in card.get("skills", [])],
                },
                indent=2,
            )
        )
        return 0

    base, text = sys.argv[1], sys.argv[2]
    timeout = float(sys.argv[4]) if len(sys.argv) > 4 else 300.0
    try:
        task = run_agent(base, text, timeout=timeout)
        state = task.get("status", {}).get("state", "MESSAGE")
        print(f"state: {state}")
        body = artifact_text(task)
        if not body and task.get("status", {}).get("message"):
            body = "\n".join(
                p.get("text", "")
                for p in task["status"]["message"].get("parts", [])
            )
        print(body)
        return 0 if state == "TASK_STATE_COMPLETED" else 1
    except (A2AError, urllib.error.URLError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
