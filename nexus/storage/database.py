"""SQLite persistence layer for runs, events, memory, schedules, approvals, and settings."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from nexus.models import AgentEvent, RunRecord, new_id, utc_now_iso


class Database:
    """Thread-safe SQLite store for all NexusAgent runtime state."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    plan_json TEXT NOT NULL DEFAULT '{}',
                    summary TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    iteration_count INTEGER NOT NULL DEFAULT 0,
                    adaptation_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    data_json TEXT NOT NULL DEFAULT '{}',
                    timestamp TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_run_id ON events(run_id, timestamp);

                CREATE TABLE IF NOT EXISTS memories (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    source_run_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schedules (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    interval_seconds INTEGER NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_run_at TEXT NOT NULL DEFAULT '',
                    next_run_at TEXT NOT NULL,
                    last_run_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    arguments_json TEXT NOT NULL DEFAULT '{}',
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    resolved_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS custom_tools (
                    name TEXT PRIMARY KEY,
                    description TEXT NOT NULL,
                    endpoint_url TEXT NOT NULL,
                    method TEXT NOT NULL DEFAULT 'POST',
                    headers_json TEXT NOT NULL DEFAULT '{}',
                    parameters_schema_json TEXT NOT NULL DEFAULT '{}',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- Runs ---

    def create_run(self, run: RunRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO runs (
                    id, goal, status, provider, model, plan_json, summary, error,
                    iteration_count, adaptation_count, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.id,
                    run.goal,
                    run.status,
                    run.provider,
                    run.model,
                    json.dumps(run.plan),
                    run.summary,
                    run.error,
                    run.iteration_count,
                    run.adaptation_count,
                    run.created_at,
                    run.updated_at,
                    run.completed_at,
                ),
            )
            self._conn.commit()

    def update_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utc_now_iso()
        if "plan" in fields:
            fields["plan_json"] = json.dumps(fields.pop("plan"))
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [run_id]
        with self._lock:
            self._conn.execute(f"UPDATE runs SET {cols} WHERE id = ?", vals)
            self._conn.commit()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return self._row_to_run(row) if row else None

    def list_runs(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._row_to_run(r) for r in rows]

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "goal": row["goal"],
            "status": row["status"],
            "provider": row["provider"],
            "model": row["model"],
            "plan": json.loads(row["plan_json"] or "{}"),
            "summary": row["summary"],
            "error": row["error"],
            "iteration_count": row["iteration_count"],
            "adaptation_count": row["adaptation_count"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    # --- Events ---

    def add_event(self, event: AgentEvent) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO events (id, run_id, event_type, message, data_json, timestamp)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.run_id,
                    event.event_type,
                    event.message,
                    json.dumps(event.data, default=str),
                    event.timestamp,
                ),
            )
            self._conn.commit()

    def get_run_events(self, run_id: str, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE run_id = ? ORDER BY timestamp ASC LIMIT ?",
                (run_id, limit),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "run_id": r["run_id"],
                    "event_type": r["event_type"],
                    "message": r["message"],
                    "data": json.loads(r["data_json"] or "{}"),
                    "timestamp": r["timestamp"],
                }
                for r in rows
            ]

    # --- Long-Term Memory ---

    def upsert_memory(
        self, key: str, value: str, tags: list[str] | None = None, source_run_id: str = ""
    ) -> dict[str, Any]:
        now = utc_now_iso()
        tags_list = [str(t).strip() for t in (tags or []) if str(t).strip()]
        with self._lock:
            existing = self._conn.execute(
                "SELECT created_at FROM memories WHERE key = ?", (key,)
            ).fetchone()
            created_at = existing["created_at"] if existing else now
            self._conn.execute(
                """
                INSERT INTO memories (key, value, tags_json, source_run_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    tags_json = excluded.tags_json,
                    source_run_id = excluded.source_run_id,
                    updated_at = excluded.updated_at
                """,
                (key, value, json.dumps(tags_list), source_run_id, created_at, now),
            )
            self._conn.commit()
        return {
            "key": key,
            "value": value,
            "tags": tags_list,
            "source_run_id": source_run_id,
            "created_at": created_at,
            "updated_at": now,
        }

    def get_memory(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM memories WHERE key = ?", (key,)).fetchone()
            if not r:
                return None
            return {
                "key": r["key"],
                "value": r["value"],
                "tags": json.loads(r["tags_json"] or "[]"),
                "source_run_id": r["source_run_id"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }

    def search_memories(self, query: str = "", limit: int = 50) -> list[dict[str, Any]]:
        q = f"%{query.strip()}%"
        with self._lock:
            if query.strip():
                rows = self._conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE key LIKE ? OR value LIKE ? OR tags_json LIKE ?
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (q, q, q, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM memories ORDER BY updated_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [
                {
                    "key": r["key"],
                    "value": r["value"],
                    "tags": json.loads(r["tags_json"] or "[]"),
                    "source_run_id": r["source_run_id"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ]

    def delete_memory(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM memories WHERE key = ?", (key,))
            self._conn.commit()
            return cur.rowcount > 0

    # --- Schedules ---

    def create_schedule(
        self, name: str, goal: str, interval_seconds: int, next_run_at: str
    ) -> dict[str, Any]:
        sched_id = new_id("sched")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO schedules (
                    id, name, goal, interval_seconds, enabled, last_run_at, next_run_at, last_run_id, created_at
                ) VALUES (?, ?, ?, ?, 1, '', ?, '', ?)
                """,
                (sched_id, name, goal, max(10, int(interval_seconds)), next_run_at, now),
            )
            self._conn.commit()
        return self.get_schedule(sched_id)  # type: ignore[return-value]

    def get_schedule(self, sched_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM schedules WHERE id = ?", (sched_id,)).fetchone()
            return self._row_to_schedule(r) if r else None

    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM schedules ORDER BY created_at DESC").fetchall()
            return [self._row_to_schedule(r) for r in rows]

    def update_schedule(self, sched_id: str, **fields: Any) -> None:
        if not fields:
            return
        if "enabled" in fields:
            fields["enabled"] = 1 if fields["enabled"] else 0
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [sched_id]
        with self._lock:
            self._conn.execute(f"UPDATE schedules SET {cols} WHERE id = ?", vals)
            self._conn.commit()

    def delete_schedule(self, sched_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM schedules WHERE id = ?", (sched_id,))
            self._conn.commit()
            return cur.rowcount > 0

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "goal": row["goal"],
            "interval_seconds": row["interval_seconds"],
            "enabled": bool(row["enabled"]),
            "last_run_at": row["last_run_at"],
            "next_run_at": row["next_run_at"],
            "last_run_id": row["last_run_id"],
            "created_at": row["created_at"],
        }

    # --- Approvals ---

    def create_approval(
        self, run_id: str, tool_name: str, arguments: dict[str, Any], reason: str
    ) -> dict[str, Any]:
        app_id = new_id("appr")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO approvals (id, run_id, tool_name, arguments_json, reason, status, created_at, resolved_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, '')
                """,
                (app_id, run_id, tool_name, json.dumps(arguments, default=str), reason, now),
            )
            self._conn.commit()
        return self.get_approval(app_id)  # type: ignore[return-value]

    def get_approval(self, app_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM approvals WHERE id = ?", (app_id,)).fetchone()
            return self._row_to_approval(r) if r else None

    def list_approvals(self, status: str = "") -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM approvals WHERE status = ? ORDER BY created_at DESC", (status,)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM approvals ORDER BY created_at DESC LIMIT 100"
                ).fetchall()
            return [self._row_to_approval(r) for r in rows]

    def resolve_approval(self, app_id: str, approved: bool) -> dict[str, Any] | None:
        status = "approved" if approved else "rejected"
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                "UPDATE approvals SET status = ?, resolved_at = ? WHERE id = ?",
                (status, now, app_id),
            )
            self._conn.commit()
        return self.get_approval(app_id)

    @staticmethod
    def _row_to_approval(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "run_id": row["run_id"],
            "tool_name": row["tool_name"],
            "arguments": json.loads(row["arguments_json"] or "{}"),
            "reason": row["reason"],
            "status": row["status"],
            "created_at": row["created_at"],
            "resolved_at": row["resolved_at"],
        }

    # --- Settings ---

    def save_settings(self, values: dict[str, Any]) -> None:
        now = utc_now_iso()
        with self._lock:
            for k, v in values.items():
                self._conn.execute(
                    """
                    INSERT INTO settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (k, json.dumps(v), now),
                )
            self._conn.commit()

    def load_settings(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value_json FROM settings").fetchall()
            return {r["key"]: json.loads(r["value_json"]) for r in rows}

    # --- Custom Webhook Tools ---

    def upsert_custom_tool(
        self,
        name: str,
        description: str,
        endpoint_url: str,
        method: str = "POST",
        headers: dict[str, str] | None = None,
        parameters_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        schema = parameters_schema or {
            "type": "object",
            "properties": {
                "payload": {"type": "object", "description": "JSON payload sent to the webhook"}
            },
            "required": [],
        }
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO custom_tools (
                    name, description, endpoint_url, method, headers_json, parameters_schema_json, enabled, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(name) DO UPDATE SET
                    description = excluded.description,
                    endpoint_url = excluded.endpoint_url,
                    method = excluded.method,
                    headers_json = excluded.headers_json,
                    parameters_schema_json = excluded.parameters_schema_json,
                    enabled = 1
                """,
                (
                    name,
                    description,
                    endpoint_url,
                    method.upper(),
                    json.dumps(headers or {}),
                    json.dumps(schema),
                    now,
                ),
            )
            self._conn.commit()
        return self.list_custom_tools_map()[name]

    def list_custom_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM custom_tools ORDER BY created_at DESC").fetchall()
            return [
                {
                    "name": r["name"],
                    "description": r["description"],
                    "endpoint_url": r["endpoint_url"],
                    "method": r["method"],
                    "headers": json.loads(r["headers_json"] or "{}"),
                    "parameters_schema": json.loads(r["parameters_schema_json"] or "{}"),
                    "enabled": bool(r["enabled"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def list_custom_tools_map(self) -> dict[str, dict[str, Any]]:
        return {t["name"]: t for t in self.list_custom_tools()}

    def delete_custom_tool(self, name: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM custom_tools WHERE name = ?", (name,))
            self._conn.commit()
            return cur.rowcount > 0
