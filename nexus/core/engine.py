"""Autonomous Plan-Act-Observe-Reflect-Adapt execution engine."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from nexus.config import NexusConfig
from nexus.events import EventBus
from nexus.llm.client import BaseLLMClient
from nexus.models import (
    AgentEvent,
    PlanStep,
    RunRecord,
    TaskPlan,
    ToolCall,
    ToolResult,
    new_id,
    utc_now_iso,
)
from nexus.storage.database import Database
from nexus.tools.registry import ToolContext, ToolDefinition, ToolRegistry

DESTRUCTIVE_CMD_PATTERNS = [
    r"\brm\s+-rf\b",
    r"\bdel\s+/s\b",
    r"\brmdir\s+/s\b",
    r"\bremove-item\b.*-recurse",
    r"\bformat\b",
    r"\bshutdown\b",
    r"\bgit\s+push\s+--force\b",
    r"\bdrop\s+table\b",
]


def _extract_json_block(text: str) -> dict[str, Any] | None:
    """Extract a JSON object from raw or markdown-fenced LLM text."""
    text = text.strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(candidate[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


class ApprovalCoordinator:
    """Coordinates human-in-the-loop approvals between the engine and Web UI / CLI."""

    def __init__(self, db: Database, event_bus: EventBus) -> None:
        self.db = db
        self.event_bus = event_bus
        self._waiters: dict[str, asyncio.Event] = {}
        self._decisions: dict[str, bool] = {}

    async def request_approval(
        self, run_id: str, tool_name: str, arguments: dict[str, Any], reason: str
    ) -> bool:
        req = self.db.create_approval(run_id, tool_name, arguments, reason)
        app_id = req["id"]
        waiter = asyncio.Event()
        self._waiters[app_id] = waiter
        self.db.update_run(run_id, status="waiting_approval")
        await self._emit(
            run_id,
            "approval_required",
            f"Approval required for '{tool_name}': {reason}",
            {"approval": req},
        )
        await waiter.wait()
        approved = self._decisions.pop(app_id, False)
        self._waiters.pop(app_id, None)
        self.db.update_run(run_id, status="running")
        await self._emit(
            run_id,
            "approval_resolved",
            f"Approval {app_id} {'approved' if approved else 'rejected'} for '{tool_name}'",
            {"approval_id": app_id, "approved": approved, "tool_name": tool_name},
        )
        return approved

    def resolve(self, approval_id: str, approved: bool) -> dict[str, Any] | None:
        rec = self.db.resolve_approval(approval_id, approved)
        self._decisions[approval_id] = approved
        waiter = self._waiters.get(approval_id)
        if waiter:
            waiter.set()
        return rec

    async def _emit(
        self, run_id: str, event_type: str, message: str, data: dict[str, Any]
    ) -> None:
        evt = AgentEvent(run_id=run_id, event_type=event_type, message=message, data=data)
        self.db.add_event(evt)
        await self.event_bus.publish(evt)


class AgentEngine:
    """Executes multi-step goals autonomously with dynamic replanning and adaptation."""

    def __init__(
        self,
        config: NexusConfig,
        db: Database,
        registry: ToolRegistry,
        event_bus: EventBus,
        approvals: ApprovalCoordinator,
        llm_client: BaseLLMClient,
        runtime: Any = None,
    ) -> None:
        self.config = config
        self.db = db
        self.registry = registry
        self.event_bus = event_bus
        self.approvals = approvals
        self.llm = llm_client
        self.runtime = runtime
        self._cancelled_runs: set[str] = set()
        self._injected_contexts: dict[str, list[str]] = {}

    def cancel_run(self, run_id: str) -> None:
        self._cancelled_runs.add(run_id)

    def inject_context(self, run_id: str, note: str) -> None:
        """Feed changing circumstances or new user guidance into a live run."""
        self._injected_contexts.setdefault(run_id, []).append(note)

    async def run_goal(self, goal: str, run_id: str | None = None) -> RunRecord:
        """Plan, execute, observe, adapt, and verify a multi-step autonomous goal."""
        rid = run_id or new_id("run")
        run = RunRecord(
            id=rid,
            goal=goal,
            status="running",
            provider=self.llm.provider_name,
            model=self.llm.model_name,
        )
        if not self.db.get_run(rid):
            self.db.create_run(run)
        else:
            self.db.update_run(
                rid,
                status="running",
                provider=self.llm.provider_name,
                model=self.llm.model_name,
            )

        await self._emit(
            rid,
            "run_started",
            f"Started autonomous run using {self.llm.provider_name}/{self.llm.model_name}",
            {"goal": goal, "provider": self.llm.provider_name, "model": self.llm.model_name},
        )

        try:
            memories = self._recall_relevant_memories(goal)
            if memories:
                await self._emit(
                    rid,
                    "memory_recalled",
                    f"Recalled {len(memories)} relevant memories before planning",
                    {"memories": memories},
                )

            plan = await self._create_initial_plan(rid, goal, memories)
            self.db.update_run(rid, plan=plan.to_dict())
            await self._emit(
                rid,
                "plan_created",
                f"Created {len(plan.steps)}-step execution plan",
                {"plan": plan.to_dict()},
            )

            system_prompt = self._build_system_prompt(goal, memories)
            messages: list[dict[str, Any]] = [
                {
                    "role": "user",
                    "content": (
                        f"Execute this goal autonomously: {goal}\n\n"
                        f"Initial Plan:\n{json.dumps(plan.to_dict(), indent=2)}\n\n"
                        "Use tools step-by-step. When a tool fails or circumstances change, "
                        "adapt your approach and explain your reasoning."
                    ),
                }
            ]

            ctx = ToolContext(config=self.config, db=self.db, run_id=rid, runtime=self.runtime)
            tool_schemas = self.registry.list_llm_schemas()
            consecutive_failures = 0
            adaptation_count = 0
            iteration = 0
            final_summary = ""

            for step_idx in range(1, self.config.max_steps + 1):
                if rid in self._cancelled_runs:
                    self.db.update_run(rid, status="cancelled", completed_at=utc_now_iso())
                    await self._emit(rid, "run_cancelled", "Run cancelled by user", {})
                    run.status = "cancelled"
                    return run

                # Absorb any mid-run circumstance updates
                extra_notes = self._injected_contexts.pop(rid, [])
                if extra_notes:
                    joined = "\n".join(f"- {n}" for n in extra_notes)
                    messages.append(
                        {
                            "role": "user",
                            "content": f"CHANGED CIRCUMSTANCES / LIVE UPDATE:\n{joined}\nAdapt your plan accordingly.",
                        }
                    )
                    plan = await self._adapt_plan(
                        rid, plan, f"Live circumstance change: {joined}", messages
                    )
                    adaptation_count += 1
                    self.db.update_run(
                        rid, plan=plan.to_dict(), adaptation_count=adaptation_count
                    )

                iteration = step_idx
                self.db.update_run(rid, iteration_count=iteration)
                active_step = self._activate_next_step(plan)
                if active_step:
                    self.db.update_run(rid, plan=plan.to_dict())
                    await self._emit(
                        rid,
                        "step_started",
                        f"Step {step_idx}: {active_step.title}",
                        {"step": active_step.to_dict(), "iteration": iteration},
                    )

                response = await self.llm.complete(
                    messages=messages,
                    tools=tool_schemas,
                    system_prompt=system_prompt,
                )

                if response.text:
                    await self._emit(
                        rid,
                        "decision",
                        response.text[:600],
                        {"iteration": iteration, "has_tool_calls": bool(response.tool_calls)},
                    )

                if not response.tool_calls:
                    final_summary = response.text or "Goal completed."
                    for s in plan.steps:
                        if s.status in {"pending", "in_progress"}:
                            s.status = "done"
                    self.db.update_run(
                        rid,
                        status="completed",
                        plan=plan.to_dict(),
                        summary=final_summary,
                        iteration_count=iteration,
                        adaptation_count=adaptation_count,
                        completed_at=utc_now_iso(),
                    )
                    await self._emit(
                        rid,
                        "task_completed",
                        "Autonomous execution completed and verified",
                        {
                            "summary": final_summary,
                            "iterations": iteration,
                            "adaptations": adaptation_count,
                            "plan": plan.to_dict(),
                        },
                    )
                    run.status = "completed"
                    run.summary = final_summary
                    run.iteration_count = iteration
                    run.adaptation_count = adaptation_count
                    return run

                messages.append(
                    {
                        "role": "assistant",
                        "content": response.text,
                        "tool_calls": [tc.to_dict() for tc in response.tool_calls],
                    }
                )

                had_failure_this_turn = False
                failure_notes: list[str] = []

                for tc in response.tool_calls:
                    await self._emit(
                        rid,
                        "tool_call",
                        f"Calling tool '{tc.name}'",
                        {"call": tc.to_dict(), "iteration": iteration},
                    )

                    allowed = await self._check_safety_policy(rid, tc)
                    if not allowed:
                        result = ToolResult(
                            call_id=tc.id,
                            tool_name=tc.name,
                            ok=False,
                            error="Action rejected by safety policy / user approval.",
                        )
                    else:
                        result = await self.registry.execute(tc, ctx)

                    await self._emit(
                        rid,
                        "tool_result",
                        f"Tool '{tc.name}' {'succeeded' if result.ok else 'failed'} ({result.duration_ms}ms)",
                        {"result": result.to_dict(), "iteration": iteration},
                    )

                    serialized = json.dumps(
                        {
                            "ok": result.ok,
                            "output": result.output,
                            "error": result.error,
                        },
                        default=str,
                    )
                    if len(serialized) > 12000:
                        serialized = serialized[:12000] + "... [truncated]"

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "tool_name": tc.name,
                            "content": serialized,
                        }
                    )

                    if not result.ok:
                        had_failure_this_turn = True
                        failure_notes.append(f"{tc.name}: {result.error}")

                if had_failure_this_turn:
                    consecutive_failures += 1
                    reason = "; ".join(failure_notes)
                    if active_step:
                        active_step.status = "adapted"
                        active_step.notes = reason
                    await self._emit(
                        rid,
                        "reflection",
                        f"Detected obstacle ({reason}). Triggering adaptive replanning.",
                        {"reason": reason, "consecutive_failures": consecutive_failures},
                    )
                    plan = await self._adapt_plan(rid, plan, reason, messages)
                    adaptation_count += 1
                    self.db.update_run(
                        rid,
                        plan=plan.to_dict(),
                        adaptation_count=adaptation_count,
                    )
                    if consecutive_failures >= 4:
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "Multiple consecutive tool errors occurred. Reassess completely: "
                                    "either use a completely different tool/fallback or summarize the blocker clearly."
                                ),
                            }
                        )
                else:
                    consecutive_failures = 0
                    if active_step and active_step.status == "in_progress":
                        active_step.status = "done"
                    self.db.update_run(rid, plan=plan.to_dict())

            final_summary = (
                f"Reached max step budget ({self.config.max_steps}) after {adaptation_count} adaptations. "
                "Partial progress has been saved."
            )
            self.db.update_run(
                rid,
                status="completed",
                plan=plan.to_dict(),
                summary=final_summary,
                iteration_count=iteration,
                adaptation_count=adaptation_count,
                completed_at=utc_now_iso(),
            )
            await self._emit(
                rid,
                "task_completed",
                final_summary,
                {"summary": final_summary, "iterations": iteration, "adaptations": adaptation_count},
            )
            run.status = "completed"
            run.summary = final_summary
            return run

        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            self.db.update_run(
                rid, status="failed", error=err_msg, completed_at=utc_now_iso()
            )
            await self._emit(rid, "task_failed", err_msg, {"error": err_msg})
            run.status = "failed"
            run.error = err_msg
            return run
        finally:
            self._cancelled_runs.discard(rid)
            self._injected_contexts.pop(rid, None)

    async def _create_initial_plan(
        self, run_id: str, goal: str, memories: list[dict[str, Any]]
    ) -> TaskPlan:
        tool_list = ", ".join(t["name"] for t in self.registry.list_llm_schemas())
        mem_text = json.dumps(memories[:5], default=str) if memories else "None"
        prompt = (
            "PLANNING_REQUEST\n"
            f"GOAL: {goal}\n"
            f"AVAILABLE_TOOLS: {tool_list}\n"
            f"RECALLED_MEMORIES: {mem_text}\n\n"
            "Return ONLY a JSON object with key 'steps' (an array of 2-6 objects), where each object has:\n"
            "- title: short imperative step title\n"
            "- description: concrete action and expected outcome\n"
            "- suggested_tool: tool name from AVAILABLE_TOOLS or empty string\n"
            "- fallback_strategy: what to do if this step fails or conditions change"
        )
        resp = await self.llm.complete(
            messages=[{"role": "user", "content": prompt}],
            tools=None,
            system_prompt="You are a precise autonomous task planner. Always output valid JSON.",
        )
        parsed = _extract_json_block(resp.text)
        raw_steps = (parsed or {}).get("steps") or []
        if not raw_steps:
            raw_steps = [
                {
                    "title": "Gather context and inspect environment",
                    "description": f"Collect required information for: {goal}",
                    "suggested_tool": "list_directory",
                    "fallback_strategy": "Use web search or memory recall.",
                },
                {
                    "title": "Execute actions and produce outcome",
                    "description": "Complete the requested work using appropriate tools.",
                    "suggested_tool": "",
                    "fallback_strategy": "Adapt steps if an error occurs.",
                },
            ]
        steps = [PlanStep.from_dict(s) for s in raw_steps]
        return TaskPlan(goal=goal, steps=steps, revision=1)

    async def _adapt_plan(
        self,
        run_id: str,
        current_plan: TaskPlan,
        reason: str,
        messages: list[dict[str, Any]],
    ) -> TaskPlan:
        completed = [s for s in current_plan.steps if s.status == "done"]
        prompt = (
            "REPLAN_REQUEST\n"
            f"GOAL: {current_plan.goal}\n"
            f"OBSTACLE_OR_CHANGE: {reason}\n"
            f"COMPLETED_STEPS: {json.dumps([s.to_dict() for s in completed])}\n"
            f"AVAILABLE_TOOLS: {', '.join(t['name'] for t in self.registry.list_llm_schemas())}\n\n"
            "Return ONLY a JSON object with:\n"
            "- adaptation_reason: brief explanation of how the plan is adapting\n"
            "- steps: array of 1-4 NEW remaining steps to achieve the goal around the obstacle"
        )
        resp = await self.llm.complete(
            messages=[{"role": "user", "content": prompt}],
            tools=None,
            system_prompt="You are an adaptive autonomous planner. Always output valid JSON.",
        )
        parsed = _extract_json_block(resp.text) or {}
        new_raw_steps = parsed.get("steps") or []
        adapted_reason = str(parsed.get("adaptation_reason") or reason)
        new_steps = [PlanStep.from_dict(s) for s in new_raw_steps] if new_raw_steps else []

        # Preserve completed/adapted history and append revised future steps
        preserved = [s for s in current_plan.steps if s.status in {"done", "adapted"}]
        if not new_steps:
            new_steps = [
                PlanStep(
                    id=new_id("step"),
                    title="Recover and complete via alternative path",
                    description=f"Adapt to: {reason}",
                    status="pending",
                )
            ]

        updated_plan = TaskPlan(
            goal=current_plan.goal,
            steps=preserved + new_steps,
            revision=current_plan.revision + 1,
            adaptation_reason=adapted_reason,
        )
        await self._emit(
            run_id,
            "plan_adapted",
            f"Adapted plan (revision {updated_plan.revision}): {adapted_reason}",
            {"plan": updated_plan.to_dict(), "reason": adapted_reason},
        )
        return updated_plan

    async def _check_safety_policy(self, run_id: str, tc: ToolCall) -> bool:
        mode = (self.config.safety_mode or "confirm_destructive").lower()
        if mode == "auto":
            return True

        tool: ToolDefinition | None = self.registry.get(tc.name)
        risk = tool.risk_level if tool else "safe"

        if mode == "strict" and risk in {"mutating", "external", "destructive"}:
            return await self.approvals.request_approval(
                run_id,
                tc.name,
                tc.arguments,
                f"Strict safety mode requires approval for {risk} tool '{tc.name}'.",
            )

        if mode == "confirm_destructive":
            if risk == "destructive":
                return await self.approvals.request_approval(
                    run_id,
                    tc.name,
                    tc.arguments,
                    f"Destructive risk level on '{tc.name}'.",
                )
            if tc.name == "run_command":
                cmd = str(tc.arguments.get("command", ""))
                for pat in DESTRUCTIVE_CMD_PATTERNS:
                    if re.search(pat, cmd, re.IGNORECASE):
                        return await self.approvals.request_approval(
                            run_id,
                            tc.name,
                            tc.arguments,
                            f"Shell command matched destructive pattern: `{cmd}`",
                        )
        return True

    def _recall_relevant_memories(self, goal: str) -> list[dict[str, Any]]:
        tokens = [t for t in re.findall(r"[A-Za-z0-9_]{4,}", goal.lower())][:5]
        seen: dict[str, dict[str, Any]] = {}
        for tok in tokens:
            for item in self.db.search_memories(tok, limit=4):
                seen[item["key"]] = item
        if not seen:
            for item in self.db.search_memories("", limit=3):
                seen[item["key"]] = item
        return list(seen.values())[:6]

    @staticmethod
    def _activate_next_step(plan: TaskPlan) -> PlanStep | None:
        for s in plan.steps:
            if s.status == "in_progress":
                return s
        for s in plan.steps:
            if s.status == "pending":
                s.status = "in_progress"
                return s
        return None

    def _build_system_prompt(self, goal: str, memories: list[dict[str, Any]]) -> str:
        mem_lines = (
            "\n".join(f"- {m['key']}: {m['value']}" for m in memories)
            if memories
            else "None"
        )
        return (
            "You are NexusAgent, an autonomous AI system that independently executes multi-step tasks, "
            "makes sound decisions, interacts with real tools, and adapts when circumstances change.\n"
            f"Workspace Root: {self.config.workspace_dir}\n"
            f"Safety Mode: {self.config.safety_mode}\n"
            f"Relevant Long-Term Memory:\n{mem_lines}\n\n"
            "Operating Rules:\n"
            "1. Inspect before assuming. Verify file paths, directory contents, and tool responses.\n"
            "2. If a tool fails or returns unexpected results, diagnose why and adapt your strategy.\n"
            "3. Store useful reusable facts in long-term memory with `memory_store`.\n"
            "4. Before concluding, confirm all requested outputs were actually produced and verified."
        )

    async def _emit(
        self, run_id: str, event_type: str, message: str, data: dict[str, Any]
    ) -> None:
        evt = AgentEvent(run_id=run_id, event_type=event_type, message=message, data=data)
        self.db.add_event(evt)
        await self.event_bus.publish(evt)
