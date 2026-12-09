"""Recurring autonomous task scheduler loop."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nexus.runtime import NexusRuntime


class TaskScheduler:
    """Polls due scheduled tasks and launches autonomous agent runs."""

    def __init__(self, runtime: "NexusRuntime", poll_seconds: float = 5.0) -> None:
        self.runtime = runtime
        self.poll_seconds = poll_seconds
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop(), name="nexus-scheduler")

    async def stop(self) -> None:
        self._stopping = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                await self.tick()
            except Exception:
                pass
            await asyncio.sleep(self.poll_seconds)

    async def tick(self) -> list[str]:
        """Evaluate schedules once and trigger any due autonomous runs."""
        now = datetime.now(timezone.utc)
        triggered_run_ids: list[str] = []
        for sched in self.runtime.db.list_schedules():
            if not sched["enabled"]:
                continue
            try:
                due_at = datetime.fromisoformat(sched["next_run_at"])
            except ValueError:
                due_at = now
            if due_at <= now:
                next_run = (now + timedelta(seconds=max(10, int(sched["interval_seconds"])))).isoformat()
                run_id = self.runtime.start_run_background(sched["goal"])
                self.runtime.db.update_schedule(
                    sched["id"],
                    last_run_at=now.isoformat(),
                    next_run_at=next_run,
                    last_run_id=run_id,
                )
                triggered_run_ids.append(run_id)
        return triggered_run_ids
