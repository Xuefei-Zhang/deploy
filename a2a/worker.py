#!/usr/bin/env python3
"""A2A worker — wraps a local coding-agent CLI as an A2A server (v1.0, JSON-RPC).

Each worker runs one agent on its own port:
    grok   → 127.0.0.1:41241
    claude → 127.0.0.1:41242

The agent CLI is the worker body: the task text is passed as a one-shot
prompt (`-p`), captured output is returned as a task artifact. Agent config
(model endpoint, env, approval flags) stays inside each CLI's own settings,
so this wrapper only owns A2A plumbing + process execution.

Endpoints:
    POST /a2a/jsonrpc              JSON-RPC (SendMessage, GetTask, ...)
    GET  /.well-known/agent-card.json   agent card
    GET  /healthz                  liveness (not part of the protocol)

Env overrides:
    AGENT_WORKER_TIMEOUT   per-task timeout in seconds (default 800)
"""

import asyncio
import logging
import os
import sys
import time
from typing import ClassVar

import uvicorn
from fastapi import FastAPI

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCard,
    AgentCapabilities,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    Part,
    Task,
    TaskState,
    TaskStatus,
)

REPO_ROOT = "/home/xuefeiz2/deploy"
TASK_TIMEOUT = float(os.environ.get("AGENT_WORKER_TIMEOUT", "800"))

GROK_BIN = os.environ.get(
    "GROK_BIN", "/home/xuefeiz2/3rd/grok-build/target/debug/xai-grok-pager"
)

# name → (CLI argv template, agent card identity).
# The "{prompt}" placeholder is replaced with the task text at execution time.
# Claude Code needs --dangerously-skip-permissions for unattended one-shot
# runs (no interactive approval channel); grok uses its native flag.
AGENTS = {
    "grok": {
        "argv": [GROK_BIN, "-p", "{prompt}", "--always-approve"],
        "name": "Grok Worker",
        "desc": "Grok CLI coding agent (xai-grok-pager) on the local model stack.",
        "org": "grok-build",
    },
    "claude": {
        "argv": ["claude", "-p", "{prompt}", "--dangerously-skip-permissions"],
        "name": "Claude Code Worker",
        "desc": "Claude Code CLI coding agent on the local model stack.",
        "org": "anthropic",
    },
}


class CliAgentExecutor(AgentExecutor):
    """Runs one task as a single CLI subprocess; stdout is the artifact."""

    argv: ClassVar[list[str]]
    name: ClassVar[str]

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if not context.message or not context.task_id:
            return
        prompt = context.get_user_input()
        updater = TaskUpdater(event_queue, context.task_id, context.context_id or "")

        # The Task object MUST be enqueued before any TaskStatusUpdateEvent.
        await event_queue.enqueue_event(
            Task(
                id=context.task_id,
                context_id=context.context_id or "",
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                history=[context.message],
            )
        )
        await updater.start_work()
        started = time.monotonic()

        cmd = [arg.replace("{prompt}", prompt) for arg in self.argv]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=REPO_ROOT,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=TASK_TIMEOUT
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            await updater.failed(
                message=await updater.new_agent_message(
                    parts=[Part(text=f"agent timed out after {TASK_TIMEOUT:.0f}s")]
                )
            )
            return

        duration = round(time.monotonic() - started, 1)
        out = stdout.decode(errors="replace").strip()
        err = stderr.decode(errors="replace").strip()
        if proc.returncode != 0:
            detail = (err or out or f"exit code {proc.returncode}")[-4000:]
            await updater.failed(
                message=await updater.new_agent_message(parts=[Part(text=detail)])
            )
            return

        parts = [Part(text=out)] if out else [Part(text="(no output)")]
        await updater.add_artifact(
            parts=parts,
            name="result",
            last_chunk=True,
            metadata={"agent": self.name, "duration_s": duration},
        )
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        # Tasks run in-process with no shared registry; nothing to cancel.
        pass


def build_executor(spec_name: str) -> AgentExecutor:
    spec = AGENTS[spec_name]
    return type(
        f"{spec_name.title()}Executor",
        (CliAgentExecutor,),
        {"argv": spec["argv"], "name": spec_name},
    )()


def build_agent_card(spec_name: str, port: int) -> AgentCard:
    spec = AGENTS[spec_name]
    base = f"http://127.0.0.1:{port}"
    return AgentCard(
        name=spec["name"],
        description=spec["desc"],
        provider=AgentProvider(organization=spec["org"], url="http://127.0.0.1"),
        version="0.1.0",
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=["text"],
        default_output_modes=["text"],
        skills=[
            AgentSkill(
                id=f"{spec_name}-task",
                name=f"{spec['name']} task",
                description=(
                    "Send an instruction as one-shot task text; the agent works in "
                    f"{REPO_ROOT} and returns its output as the task artifact."
                ),
                tags=[spec_name, "coding-agent"],
                examples=["Reply with exactly: OK"],
                input_modes=["text"],
                output_modes=["text"],
            )
        ],
        supported_interfaces=[
            AgentInterface(
                protocol_binding="JSONRPC",
                protocol_version="1.0",
                url=f"{base}/a2a/jsonrpc",
            )
        ],
    )


async def serve(agent: str, port: int) -> None:
    card = build_agent_card(agent, port)
    handler = DefaultRequestHandler(
        agent_executor=build_executor(agent),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    app = FastAPI()
    for route in create_jsonrpc_routes(handler, rpc_url="/a2a/jsonrpc"):
        app.router.routes.append(route)
    for route in create_agent_card_routes(card):
        app.router.routes.append(route)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "agent": agent, "port": port}

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="info")
    )
    await server.serve()


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in AGENTS:
        print(f"usage: worker.py {{{'|'.join(AGENTS)}}} <port>", file=sys.stderr)
        return 2
    agent, port = sys.argv[1], int(sys.argv[2])
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    try:
        asyncio.run(serve(agent, port))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
