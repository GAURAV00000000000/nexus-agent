"""CLI entrypoint connecting run, chat, serve, and doctor commands to NexusRuntime."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from nexus.config import NexusConfig
from nexus.models import AgentEvent
from nexus.runtime import NexusRuntime
from nexus.web.server import create_tornado_app


def _print_live_event(event: AgentEvent) -> None:
    print(f"[{event.event_type.upper()}] {event.message}", flush=True)


async def _cmd_serve(host: str | None, port: int | None) -> int:
    cfg = NexusConfig.from_env()
    if host:
        cfg.host = host
    if port:
        cfg.port = port

    if cfg.host not in {"127.0.0.1", "localhost", "::1"} and not cfg.access_token:
        print(
            "NEXUS_ACCESS_TOKEN is required when binding NexusAgent to a public interface.",
            file=sys.stderr,
        )
        return 2

    runtime = NexusRuntime(config=cfg)
    runtime.scheduler.start()
    app = create_tornado_app(runtime)
    app.listen(cfg.port, address=cfg.host)
    print(
        f"NexusAgent Mission Control running at http://{cfg.host}:{cfg.port} "
        f"(provider={runtime.llm.provider_name}, tools={len(runtime.registry.list_llm_schemas())})",
        flush=True,
    )
    stop_event = asyncio.Event()
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await runtime.shutdown()
    return 0


async def _cmd_run(goal: str) -> int:
    runtime = NexusRuntime()
    runtime.event_bus.subscribe_callback(_print_live_event)
    try:
        rec = await runtime.run_goal_sync(goal)
        print("\n=== FINAL RESULT ===")
        print(rec.summary or rec.error)
        return 0 if rec.status == "completed" else 1
    finally:
        await runtime.shutdown()


async def _cmd_chat() -> int:
    runtime = NexusRuntime()
    runtime.event_bus.subscribe_callback(_print_live_event)
    print(
        f"NexusAgent Interactive Mode (provider={runtime.llm.provider_name}). Type 'exit' to quit."
    )
    try:
        while True:
            try:
                goal = await asyncio.to_thread(input, "\nGoal> ")
            except EOFError:
                break
            goal = goal.strip()
            if not goal:
                continue
            if goal.lower() in {"exit", "quit"}:
                break
            rec = await runtime.run_goal_sync(goal)
            print(f"\nResult ({rec.status}):\n{rec.summary or rec.error}")
    finally:
        await runtime.shutdown()
    return 0


async def _cmd_doctor() -> int:
    runtime = NexusRuntime()
    try:
        report = await runtime.run_doctor()
        print(json.dumps(report, indent=2))
        return 0 if report.get("workspace_writable") else 1
    finally:
        await runtime.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="nexus", description="NexusAgent — Autonomous Multi-Step AI Agent System"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Start Web Control Center and Scheduler")
    serve_p.add_argument("--host", default=None, help="Bind host (default 127.0.0.1)")
    serve_p.add_argument("--port", type=int, default=None, help="Bind port (default 8765)")

    run_p = sub.add_parser("run", help="Execute a single autonomous multi-step goal")
    run_p.add_argument("goal", help="Goal description for the agent")

    sub.add_parser("chat", help="Interactive multi-turn autonomous agent REPL")
    sub.add_parser("doctor", help="Check all connected tools, DB, workspace, and LLM providers")

    args = parser.parse_args(argv)
    if args.command == "serve":
        return asyncio.run(_cmd_serve(args.host, args.port))
    if args.command == "run":
        return asyncio.run(_cmd_run(args.goal))
    if args.command == "chat":
        return asyncio.run(_cmd_chat())
    if args.command == "doctor":
        return asyncio.run(_cmd_doctor())
    return 1


if __name__ == "__main__":
    sys.exit(main())
