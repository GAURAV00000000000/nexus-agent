"""Unified NexusRuntime wiring config, DB, LLM, tools, connectors, engine, and scheduler."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from nexus.config import NexusConfig
from nexus.connectors.hub import ConnectorHub
from nexus.core.engine import AgentEngine, ApprovalCoordinator
from nexus.events import EventBus
from nexus.llm.client import BaseLLMClient, build_llm_client, resolve_provider
from nexus.models import RunRecord, new_id
from nexus.scheduler.loop import TaskScheduler
from nexus.storage.database import Database
from nexus.tools.builtin import register_builtin_tools
from nexus.tools.registry import ToolRegistry


class NexusRuntime:
    """Single connected runtime coordinating every NexusAgent subsystem."""

    def __init__(
        self,
        config: NexusConfig | None = None,
        llm_client: BaseLLMClient | None = None,
    ) -> None:
        self.config = config or NexusConfig.from_env()
        self.db = Database(self.config.db_path)

        # Load any persisted UI setting overrides on top of env config
        saved = self.db.load_settings()
        if saved:
            self.config.apply_overrides(saved)

        self.event_bus = EventBus()
        self.registry = ToolRegistry()
        register_builtin_tools(self.registry)

        self.connectors = ConnectorHub(self.config, self.db, self.registry)
        self.connectors.register_connectors()

        self.approvals = ApprovalCoordinator(self.db, self.event_bus)
        self.llm = llm_client or build_llm_client(self.config)
        self.engine = AgentEngine(
            config=self.config,
            db=self.db,
            registry=self.registry,
            event_bus=self.event_bus,
            approvals=self.approvals,
            llm_client=self.llm,
            runtime=self,
        )
        self.scheduler = TaskScheduler(self)
        self._active_tasks: dict[str, asyncio.Task[RunRecord]] = {}

    def refresh_llm(self) -> None:
        """Rebuild active LLM client after configuration changes."""
        self.llm = build_llm_client(self.config)
        self.engine.llm = self.llm

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Persist new settings, apply them live, and refresh connected clients."""
        filtered = {k: v for k, v in updates.items() if v is not None and v != ""}
        # Allow explicitly clearing model or switching provider to auto/demo
        for clearable in ("model", "provider", "safety_mode"):
            if clearable in updates:
                filtered[clearable] = updates[clearable]
        self.db.save_settings(filtered)
        self.config.apply_overrides(filtered)
        self.refresh_llm()
        self.connectors.sync_custom_tools()
        return self.config.to_public_dict()

    def start_run_background(self, goal: str) -> str:
        """Create a run record and execute it asynchronously in the background."""
        run_id = new_id("run")
        rec = RunRecord(
            id=run_id,
            goal=goal,
            status="queued",
            provider=self.llm.provider_name,
            model=self.llm.model_name,
        )
        self.db.create_run(rec)

        task = asyncio.create_task(
            self.engine.run_goal(goal=goal, run_id=run_id),
            name=f"nexus-run-{run_id}",
        )
        self._active_tasks[run_id] = task
        task.add_done_callback(lambda _t, rid=run_id: self._active_tasks.pop(rid, None))
        return run_id

    async def run_goal_sync(self, goal: str) -> RunRecord:
        """Execute a goal and await its completion."""
        return await self.engine.run_goal(goal=goal)

    def cancel_run(self, run_id: str) -> bool:
        self.engine.cancel_run(run_id)
        return run_id in self._active_tasks

    def inject_context(self, run_id: str, note: str) -> None:
        self.engine.inject_context(run_id, note)

    async def shutdown(self) -> None:
        await self.scheduler.stop()
        for task in list(self._active_tasks.values()):
            if not task.done():
                task.cancel()
        self.db.close()

    async def run_doctor(self) -> dict[str, Any]:
        """Report provider configuration and local subsystem reachability."""
        provider, model = resolve_provider(self.config)
        ollama_ok = False
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                r = await client.get(f"{self.config.ollama_base_url.rstrip('/')}/api/tags")
                ollama_ok = r.status_code == 200
        except Exception:
            ollama_ok = False

        status = self.connectors.get_status()
        status["ollama_reachable"] = ollama_ok
        status["active_llm"] = {"provider": provider, "model": model}
        status["workspace_writable"] = self._check_workspace_writable()
        status["active_runs"] = len(self._active_tasks)
        status["scheduler_running"] = bool(
            self.scheduler._task and not self.scheduler._task.done()
        )
        return status

    def _check_workspace_writable(self) -> bool:
        try:
            probe = Path(self.config.workspace_dir) / ".nexus_write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return True
        except OSError:
            return False
