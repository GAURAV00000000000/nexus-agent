"""Tornado REST + Server-Sent Events (SSE) server for NexusAgent."""

from __future__ import annotations

import asyncio
import hmac
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import tornado.iostream
import tornado.web

from nexus.runtime import NexusRuntime

STATIC_DIR = Path(__file__).resolve().parent / "static"


class BaseAPIHandler(tornado.web.RequestHandler):
    """Shared JSON helper and runtime accessor."""

    @property
    def runtime(self) -> NexusRuntime:
        return self.application.settings["runtime"]

    def set_default_headers(self) -> None:
        self.set_header("X-Content-Type-Options", "nosniff")
        self.set_header("X-Frame-Options", "DENY")
        self.set_header("Referrer-Policy", "same-origin")
        allowed_origin = self.runtime.config.allowed_origin
        if allowed_origin and self.request.headers.get("Origin") == allowed_origin:
            self.set_header("Access-Control-Allow-Origin", allowed_origin)
            self.set_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.set_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.set_header("Vary", "Origin")

    def prepare(self) -> None:
        token = self.runtime.config.access_token
        if (
            not token
            or self.request.path == "/api/auth"
            or self.request.method == "OPTIONS"
        ):
            return
        authorization = self.request.headers.get("Authorization", "")
        scheme, separator, bearer_token = authorization.partition(" ")
        supplied = self.get_cookie("nexus_auth", "")
        if authorization:
            supplied = (
                bearer_token
                if separator and scheme.lower() == "bearer"
                else ""
            )
        if not hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
            self.write_json({"error": "Authentication required."}, status=401)

    def options(self, *_args: Any) -> None:
        self.set_status(204)
        self.finish()

    def parse_json_body(self) -> dict[str, Any]:
        if not self.request.body:
            return {}
        try:
            data = json.loads(self.request.body.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError as exc:
            raise tornado.web.HTTPError(400, reason=f"Invalid JSON: {exc}")

    def write_json(self, payload: Any, status: int = 200) -> None:
        self.set_status(status)
        self.set_header("Content-Type", "application/json; charset=utf-8")
        self.finish(json.dumps(payload, default=str))


class IndexHandler(tornado.web.RequestHandler):
    def get(self) -> None:
        index_file = STATIC_DIR / "index.html"
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.finish(index_file.read_text(encoding="utf-8"))


class HealthHandler(BaseAPIHandler):
    async def get(self) -> None:
        report = await self.runtime.run_doctor()
        self.write_json(report)


class AuthHandler(BaseAPIHandler):
    def get(self) -> None:
        self.write_json({"required": bool(self.runtime.config.access_token)})

    def post(self) -> None:
        token = self.runtime.config.access_token
        body = self.parse_json_body()
        supplied = str(body.get("token", ""))
        if not token or not hmac.compare_digest(
            supplied.encode("utf-8"), token.encode("utf-8")
        ):
            self.write_json({"error": "Invalid access token."}, status=401)
            return

        self.set_cookie(
            "nexus_auth",
            token,
            httponly=True,
            secure=self.runtime.config.host not in {"127.0.0.1", "localhost", "::1"},
            samesite="Strict",
            expires_days=1,
        )
        self.write_json({"authenticated": True})


class RunsHandler(BaseAPIHandler):
    def get(self) -> None:
        limit = int(self.get_argument("limit", "40"))
        self.write_json({"runs": self.runtime.db.list_runs(limit=limit)})

    def post(self) -> None:
        body = self.parse_json_body()
        goal = str(body.get("goal", "")).strip()
        if not goal:
            self.write_json({"error": "Field 'goal' is required."}, status=400)
            return
        run_id = self.runtime.start_run_background(goal)
        run = self.runtime.db.get_run(run_id)
        self.write_json({"run": run}, status=201)


class RunDetailHandler(BaseAPIHandler):
    def get(self, run_id: str) -> None:
        run = self.runtime.db.get_run(run_id)
        if not run:
            self.write_json({"error": "Run not found"}, status=404)
            return
        events = self.runtime.db.get_run_events(run_id)
        self.write_json({"run": run, "events": events})


class RunCancelHandler(BaseAPIHandler):
    def post(self, run_id: str) -> None:
        cancelled = self.runtime.cancel_run(run_id)
        self.write_json({"run_id": run_id, "cancel_requested": cancelled})


class RunInjectHandler(BaseAPIHandler):
    def post(self, run_id: str) -> None:
        body = self.parse_json_body()
        note = str(body.get("note", "")).strip()
        if not note:
            self.write_json({"error": "Field 'note' is required."}, status=400)
            return
        self.runtime.inject_context(run_id, note)
        self.write_json({"run_id": run_id, "injected": note})


class EventStreamHandler(BaseAPIHandler):
    """Server-Sent Events stream delivering real-time agent decisions, tool calls, and adaptations."""

    async def get(self) -> None:
        self.set_header("Content-Type", "text/event-stream; charset=utf-8")
        self.set_header("Cache-Control", "no-cache")
        self.set_header("Connection", "keep-alive")
        run_filter = self.get_argument("run_id", "").strip()

        queue = self.runtime.event_bus.subscribe_queue()
        try:
            self.write(f"event: connected\ndata: {json.dumps({'ok': True})}\n\n")
            await self.flush()
            while True:
                try:
                    evt = await asyncio.wait_for(queue.get(), timeout=15.0)
                    if run_filter and evt.run_id != run_filter:
                        continue
                    payload = json.dumps(evt.to_dict(), default=str)
                    self.write(f"event: agent_event\ndata: {payload}\n\n")
                    await self.flush()
                except asyncio.TimeoutError:
                    self.write(": keepalive\n\n")
                    await self.flush()
        except (tornado.iostream.StreamClosedError, asyncio.CancelledError):
            pass
        finally:
            self.runtime.event_bus.unsubscribe_queue(queue)


class ApprovalsHandler(BaseAPIHandler):
    def get(self) -> None:
        status = self.get_argument("status", "")
        self.write_json({"approvals": self.runtime.db.list_approvals(status=status)})


class ApprovalResolveHandler(BaseAPIHandler):
    def post(self, approval_id: str) -> None:
        body = self.parse_json_body()
        approved = bool(body.get("approved", False))
        rec = self.runtime.approvals.resolve(approval_id, approved)
        if not rec:
            self.write_json({"error": "Approval not found"}, status=404)
            return
        self.write_json({"approval": rec})


class ToolsHandler(BaseAPIHandler):
    def get(self) -> None:
        self.write_json({"tools": self.runtime.registry.list_catalog()})


class ToolToggleHandler(BaseAPIHandler):
    def post(self, tool_name: str) -> None:
        body = self.parse_json_body()
        enabled = bool(body.get("enabled", True))
        ok = self.runtime.registry.set_enabled(tool_name, enabled)
        if not ok:
            self.write_json({"error": "Tool not found"}, status=404)
            return
        self.write_json({"name": tool_name, "enabled": enabled})


class CustomToolsHandler(BaseAPIHandler):
    def get(self) -> None:
        self.write_json({"custom_tools": self.runtime.db.list_custom_tools()})

    def post(self) -> None:
        body = self.parse_json_body()
        name = str(body.get("name", "")).strip()
        endpoint_url = str(body.get("endpoint_url", "")).strip()
        description = str(body.get("description", "")).strip() or f"Webhook tool {name}"
        method = str(body.get("method", "POST")).upper()
        if not name or not endpoint_url:
            self.write_json({"error": "Fields 'name' and 'endpoint_url' are required."}, status=400)
            return
        tool = self.runtime.db.upsert_custom_tool(
            name=name,
            description=description,
            endpoint_url=endpoint_url,
            method=method,
            headers=body.get("headers") or {},
            parameters_schema=body.get("parameters_schema"),
        )
        self.runtime.connectors.sync_custom_tools()
        self.write_json({"custom_tool": tool}, status=201)


class CustomToolDeleteHandler(BaseAPIHandler):
    def delete(self, name: str) -> None:
        deleted = self.runtime.db.delete_custom_tool(name)
        self.runtime.connectors.sync_custom_tools()
        self.write_json({"deleted": deleted, "name": name})


class MemoriesHandler(BaseAPIHandler):
    def get(self) -> None:
        query = self.get_argument("q", "")
        self.write_json({"memories": self.runtime.db.search_memories(query=query)})

    def post(self) -> None:
        body = self.parse_json_body()
        key = str(body.get("key", "")).strip()
        value = str(body.get("value", "")).strip()
        if not key or not value:
            self.write_json({"error": "Fields 'key' and 'value' are required."}, status=400)
            return
        mem = self.runtime.db.upsert_memory(key=key, value=value, tags=body.get("tags") or [])
        self.write_json({"memory": mem}, status=201)


class MemoryDeleteHandler(BaseAPIHandler):
    def delete(self, key: str) -> None:
        deleted = self.runtime.db.delete_memory(key)
        self.write_json({"deleted": deleted, "key": key})


class SchedulesHandler(BaseAPIHandler):
    def get(self) -> None:
        self.write_json({"schedules": self.runtime.db.list_schedules()})

    def post(self) -> None:
        body = self.parse_json_body()
        name = str(body.get("name", "")).strip()
        goal = str(body.get("goal", "")).strip()
        interval = max(10, int(body.get("interval_seconds", 300)))
        if not name or not goal:
            self.write_json({"error": "Fields 'name' and 'goal' are required."}, status=400)
            return
        next_run = (datetime.now(timezone.utc) + timedelta(seconds=interval)).isoformat()
        sched = self.runtime.db.create_schedule(name, goal, interval, next_run)
        self.write_json({"schedule": sched}, status=201)


class ScheduleToggleHandler(BaseAPIHandler):
    def post(self, sched_id: str) -> None:
        body = self.parse_json_body()
        enabled = bool(body.get("enabled", True))
        self.runtime.db.update_schedule(sched_id, enabled=enabled)
        self.write_json({"schedule": self.runtime.db.get_schedule(sched_id)})


class ScheduleDeleteHandler(BaseAPIHandler):
    def delete(self, sched_id: str) -> None:
        deleted = self.runtime.db.delete_schedule(sched_id)
        self.write_json({"deleted": deleted, "id": sched_id})


class SettingsHandler(BaseAPIHandler):
    def get(self) -> None:
        self.write_json({"settings": self.runtime.config.to_public_dict()})

    def post(self) -> None:
        body = self.parse_json_body()
        updated = self.runtime.update_settings(body)
        self.write_json({"settings": updated})


def create_tornado_app(runtime: NexusRuntime) -> tornado.web.Application:
    """Create the Tornado application wired to the live NexusRuntime."""
    routes: list[Any] = [
        (r"/", IndexHandler),
        (r"/api/auth", AuthHandler),
        (r"/api/health", HealthHandler),
        (r"/api/runs", RunsHandler),
        (r"/api/runs/([^/]+)", RunDetailHandler),
        (r"/api/runs/([^/]+)/cancel", RunCancelHandler),
        (r"/api/runs/([^/]+)/inject", RunInjectHandler),
        (r"/api/events", EventStreamHandler),
        (r"/api/approvals", ApprovalsHandler),
        (r"/api/approvals/([^/]+)/resolve", ApprovalResolveHandler),
        (r"/api/tools", ToolsHandler),
        (r"/api/tools/([^/]+)/toggle", ToolToggleHandler),
        (r"/api/custom-tools", CustomToolsHandler),
        (r"/api/custom-tools/([^/]+)", CustomToolDeleteHandler),
        (r"/api/memories", MemoriesHandler),
        (r"/api/memories/(.+)", MemoryDeleteHandler),
        (r"/api/schedules", SchedulesHandler),
        (r"/api/schedules/([^/]+)/toggle", ScheduleToggleHandler),
        (r"/api/schedules/([^/]+)", ScheduleDeleteHandler),
        (r"/api/settings", SettingsHandler),
        (r"/static/(.*)", tornado.web.StaticFileHandler, {"path": str(STATIC_DIR)}),
    ]
    return tornado.web.Application(routes, runtime=runtime)
