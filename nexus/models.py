"""Domain data models for NexusAgent."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any
import uuid


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp."""
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    """Generate a short unique identifier with prefix."""
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


@dataclass
class PlanStep:
    """A single step in an autonomous execution plan."""

    id: str
    title: str
    description: str
    status: str = "pending"  # pending | in_progress | done | failed | adapted | skipped
    suggested_tool: str = ""
    fallback_strategy: str = ""
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PlanStep":
        return cls(
            id=str(data.get("id") or new_id("step")),
            title=str(data.get("title") or "Untitled step"),
            description=str(data.get("description") or ""),
            status=str(data.get("status") or "pending"),
            suggested_tool=str(data.get("suggested_tool") or ""),
            fallback_strategy=str(data.get("fallback_strategy") or ""),
            notes=str(data.get("notes") or ""),
        )


@dataclass
class TaskPlan:
    """Structured multi-step plan that can be adapted dynamically."""

    goal: str
    steps: list[PlanStep] = field(default_factory=list)
    revision: int = 1
    adaptation_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "revision": self.revision,
            "adaptation_reason": self.adaptation_reason,
            "steps": [s.to_dict() for s in self.steps],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskPlan":
        return cls(
            goal=str(data.get("goal") or ""),
            revision=int(data.get("revision") or 1),
            adaptation_reason=str(data.get("adaptation_reason") or ""),
            steps=[PlanStep.from_dict(s) for s in data.get("steps", [])],
        )


@dataclass
class ToolCall:
    """Invocation request for a registered tool."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ToolResult:
    """Structured outcome returned by executing a tool."""

    call_id: str
    tool_name: str
    ok: bool
    output: Any = None
    error: str = ""
    duration_ms: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AgentEvent:
    """Real-time lifecycle event emitted by the agent runtime."""

    run_id: str
    event_type: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=utc_now_iso)
    id: str = field(default_factory=lambda: new_id("evt"))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunRecord:
    """Persisted record of an autonomous task run."""

    id: str
    goal: str
    status: str = "queued"  # queued | running | waiting_approval | completed | failed | cancelled
    provider: str = ""
    model: str = ""
    plan: dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    error: str = ""
    iteration_count: int = 0
    adaptation_count: int = 0
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    completed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
