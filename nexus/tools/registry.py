"""Tool registry, JSON schema validation, and execution wrapper."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import jsonschema

from nexus.models import ToolCall, ToolResult

if TYPE_CHECKING:
    from nexus.config import NexusConfig
    from nexus.storage.database import Database


@dataclass
class ToolContext:
    """Runtime context passed into every tool execution."""

    config: "NexusConfig"
    db: "Database"
    run_id: str = ""
    runtime: Any = None


ToolHandler = Callable[[dict[str, Any], ToolContext], Awaitable[Any]]


@dataclass
class ToolDefinition:
    """Registered capability exposed to the autonomous agent."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    category: str = "general"
    risk_level: str = "safe"  # safe | mutating | external | destructive
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_llm_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }

    def to_catalog_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "risk_level": self.risk_level,
            "enabled": self.enabled,
            "parameters": self.parameters,
        }


class ToolRegistry:
    """Central registry connecting built-in tools, external connectors, and custom webhooks."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def set_enabled(self, name: str, enabled: bool) -> bool:
        tool = self._tools.get(name)
        if not tool:
            return False
        tool.enabled = enabled
        return True

    def list_llm_schemas(self) -> list[dict[str, Any]]:
        return [t.to_llm_schema() for t in self._tools.values() if t.enabled]

    def list_catalog(self) -> list[dict[str, Any]]:
        return [t.to_catalog_dict() for t in self._tools.values()]

    async def execute(self, call: ToolCall, ctx: ToolContext) -> ToolResult:
        """Validate arguments and execute a tool safely, capturing errors as structured ToolResult."""
        started = time.perf_counter()
        tool = self._tools.get(call.name)
        if not tool:
            return ToolResult(
                call_id=call.id,
                tool_name=call.name,
                ok=False,
                error=f"Unknown tool '{call.name}'. Available tools: {', '.join(sorted(self._tools))}",
            )
        if not tool.enabled:
            return ToolResult(
                call_id=call.id,
                tool_name=call.name,
                ok=False,
                error=f"Tool '{call.name}' is currently disabled.",
            )

        try:
            jsonschema.validate(instance=call.arguments or {}, schema=tool.parameters)
        except jsonschema.ValidationError as exc:
            return ToolResult(
                call_id=call.id,
                tool_name=call.name,
                ok=False,
                error=f"Invalid arguments for '{call.name}': {exc.message}",
            )

        try:
            output = await asyncio.wait_for(
                tool.handler(call.arguments or {}, ctx),
                timeout=max(10, ctx.config.command_timeout_sec + 15),
            )
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return ToolResult(
                call_id=call.id,
                tool_name=call.name,
                ok=True,
                output=output,
                duration_ms=elapsed_ms,
            )
        except asyncio.TimeoutError:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return ToolResult(
                call_id=call.id,
                tool_name=call.name,
                ok=False,
                error=f"Tool '{call.name}' timed out.",
                duration_ms=elapsed_ms,
            )
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return ToolResult(
                call_id=call.id,
                tool_name=call.name,
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                duration_ms=elapsed_ms,
            )
