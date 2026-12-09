"""End-to-end unit and integration tests for NexusAgent."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from tornado.testing import AsyncHTTPTestCase

from nexus.cli import _cmd_serve
from nexus.config import NexusConfig
from nexus.llm.client import AnthropicClient, BaseLLMClient, GeminiClient, LLMResponse
from nexus.models import ToolCall
from nexus.runtime import NexusRuntime
from nexus.web.server import create_tornado_app


class ScriptedAdaptiveLLM(BaseLLMClient):
    """Deterministic LLM double that exercises planning, failure recovery, and adaptation."""

    def __init__(self, scenario: str = "adapt_on_failure") -> None:
        self.provider_name = "scripted"
        self.model_name = "test-model"
        self.scenario = scenario
        self.turn = 0

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str = "",
        temperature: float = 0.2,
    ) -> LLMResponse:
        last_user = ""
        for m in reversed(messages):
            if m["role"] == "user":
                last_user = str(m.get("content", ""))
                break

        if "PLANNING_REQUEST" in last_user:
            return LLMResponse(
                text=json.dumps(
                    {
                        "steps": [
                            {
                                "title": "Read target config",
                                "description": "Read missing_config.json",
                                "suggested_tool": "read_file",
                                "fallback_strategy": "List workspace and create default config.",
                            },
                            {
                                "title": "Write summary",
                                "description": "Write recovered.md",
                                "suggested_tool": "write_file",
                                "fallback_strategy": "Store in memory.",
                            },
                        ]
                    }
                ),
                provider=self.provider_name,
                model=self.model_name,
            )

        if "REPLAN_REQUEST" in last_user:
            return LLMResponse(
                text=json.dumps(
                    {
                        "adaptation_reason": "Adapted around missing file by creating fallback artifact.",
                        "steps": [
                            {
                                "title": "Inspect workspace",
                                "description": "List available files",
                                "suggested_tool": "list_directory",
                                "fallback_strategy": "Proceed directly.",
                            },
                            {
                                "title": "Create fallback output",
                                "description": "Write recovered.md",
                                "suggested_tool": "write_file",
                                "fallback_strategy": "Return text summary.",
                            },
                        ],
                    }
                ),
                provider=self.provider_name,
                model=self.model_name,
            )

        self.turn += 1
        if self.scenario == "adapt_on_failure":
            if self.turn == 1:
                return LLMResponse(
                    text="Attempting to read missing_config.json",
                    tool_calls=[
                        ToolCall(
                            id="tc_1",
                            name="read_file",
                            arguments={"path": "missing_config.json"},
                        )
                    ],
                    provider=self.provider_name,
                    model=self.model_name,
                )
            if self.turn == 2:
                return LLMResponse(
                    text="File was missing; inspecting workspace instead.",
                    tool_calls=[
                        ToolCall(id="tc_2", name="list_directory", arguments={"path": "."})
                    ],
                    provider=self.provider_name,
                    model=self.model_name,
                )
            if self.turn == 3:
                return LLMResponse(
                    text="Writing recovered deliverable.",
                    tool_calls=[
                        ToolCall(
                            id="tc_3",
                            name="write_file",
                            arguments={"path": "recovered.md", "content": "# Recovered\nAdapted OK\n"},
                        )
                    ],
                    provider=self.provider_name,
                    model=self.model_name,
                )
            return LLMResponse(
                text="Recovered from missing file and created recovered.md.",
                provider=self.provider_name,
                model=self.model_name,
            )

        if self.scenario == "approval_gate":
            if self.turn == 1:
                return LLMResponse(
                    text="Writing gated file.",
                    tool_calls=[
                        ToolCall(
                            id="tc_gate",
                            name="write_file",
                            arguments={"path": "gated.txt", "content": "approved-content"},
                        )
                    ],
                    provider=self.provider_name,
                    model=self.model_name,
                )
            return LLMResponse(
                text="Gated write completed.",
                provider=self.provider_name,
                model=self.model_name,
            )

        return LLMResponse(text="Done.", provider=self.provider_name, model=self.model_name)


def _make_temp_config(tmp: Path, safety_mode: str = "auto") -> NexusConfig:
    ws = tmp / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    db = tmp / "data" / "nexus.db"
    return NexusConfig(
        provider="demo",
        workspace_dir=ws,
        db_path=db,
        safety_mode=safety_mode,
        max_steps=10,
    )


class TestAgentCore(unittest.IsolatedAsyncioTestCase):
    async def test_provider_key_presence_is_reported_as_configured(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_temp_config(Path(td))
            cfg.provider = "auto"
            cfg.gemini_api_key = "test-key"
            runtime = NexusRuntime(config=cfg)
            try:
                status = runtime.connectors.get_status()
                gemini = next(
                    provider for provider in status["providers"] if provider["id"] == "gemini"
                )
                self.assertEqual(gemini["status"], "configured")
            finally:
                await runtime.shutdown()

    async def test_public_server_refuses_to_start_without_access_token(self) -> None:
        config = NexusConfig(host="0.0.0.0")
        with patch("nexus.cli.NexusConfig.from_env", return_value=config):
            result = await _cmd_serve(None, None)

        self.assertEqual(result, 2)

    async def test_gemini_api_key_is_sent_in_header_not_url(self) -> None:
        captured: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"parts": [{"text": "ok"}]}}
                    ]
                },
            )

        transport = httpx.MockTransport(respond)
        client = httpx.AsyncClient(transport=transport)
        with patch("nexus.llm.client.httpx.AsyncClient", return_value=client):
            result = await GeminiClient(
                api_key="test-key", model="gemini-test"
            ).complete(messages=[{"role": "user", "content": "test"}])

        self.assertEqual(result.text, "ok")
        self.assertEqual(len(captured), 1)
        self.assertNotIn("key=", str(captured[0].url))
        self.assertEqual(captured[0].headers["x-goog-api-key"], "test-key")

    async def test_anthropic_request_uses_model_default_temperature(self) -> None:
        captured: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(
                200,
                json={"content": [{"type": "text", "text": "ok"}]},
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch("nexus.llm.client.httpx.AsyncClient", return_value=client):
            result = await AnthropicClient(
                api_key="test-key", model="claude-sonnet-5-5"
            ).complete(
                messages=[{"role": "user", "content": "test"}],
                temperature=0,
            )

        self.assertEqual(result.text, "ok")
        self.assertNotIn("temperature", json.loads(captured[0].content))

    async def test_adaptive_replanning_on_tool_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_temp_config(Path(td))
            runtime = NexusRuntime(config=cfg, llm_client=ScriptedAdaptiveLLM("adapt_on_failure"))
            try:
                rec = await runtime.run_goal_sync("Read missing_config.json and recover")
                self.assertEqual(rec.status, "completed")
                self.assertGreaterEqual(rec.adaptation_count, 1)
                self.assertTrue((cfg.workspace_dir / "recovered.md").exists())

                events = runtime.db.get_run_events(rec.id)
                event_types = [e["event_type"] for e in events]
                self.assertIn("plan_created", event_types)
                self.assertIn("reflection", event_types)
                self.assertIn("plan_adapted", event_types)
                self.assertIn("task_completed", event_types)
            finally:
                await runtime.shutdown()

    async def test_demo_llm_end_to_end_and_memory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_temp_config(Path(td))
            (cfg.workspace_dir / "hello.txt").write_text("world", encoding="utf-8")
            runtime = NexusRuntime(config=cfg)
            try:
                rec = await runtime.run_goal_sync(
                    "Inspect workspace and write a summary to audit.md"
                )
                self.assertEqual(rec.status, "completed")
                self.assertTrue((cfg.workspace_dir / "audit.md").exists())
                memories = runtime.db.search_memories()
                self.assertGreaterEqual(len(memories), 1)
            finally:
                await runtime.shutdown()

    async def test_workspace_path_traversal_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_temp_config(Path(td))
            runtime = NexusRuntime(config=cfg)
            try:
                from nexus.models import ToolCall
                from nexus.tools.registry import ToolContext

                ctx = ToolContext(config=cfg, db=runtime.db, run_id="test", runtime=runtime)
                res = await runtime.registry.execute(
                    ToolCall(id="1", name="read_file", arguments={"path": "../../outside.txt"}),
                    ctx,
                )
                self.assertFalse(res.ok)
                self.assertIn("outside workspace", res.error)
            finally:
                await runtime.shutdown()

    async def test_strict_approval_gate_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_temp_config(Path(td), safety_mode="strict")
            runtime = NexusRuntime(config=cfg, llm_client=ScriptedAdaptiveLLM("approval_gate"))
            try:
                run_id = runtime.start_run_background("Write gated.txt")
                # Wait briefly for approval request to appear
                approval = None
                for _ in range(30):
                    pending = runtime.db.list_approvals(status="pending")
                    if pending:
                        approval = pending[0]
                        break
                    await asyncio.sleep(0.05)
                self.assertIsNotNone(approval)
                runtime.approvals.resolve(approval["id"], approved=True)

                # Wait for run completion
                final_run = None
                for _ in range(40):
                    r = runtime.db.get_run(run_id)
                    if r and r["status"] == "completed":
                        final_run = r
                        break
                    await asyncio.sleep(0.05)
                self.assertIsNotNone(final_run)
                self.assertEqual((cfg.workspace_dir / "gated.txt").read_text(encoding="utf-8"), "approved-content")
            finally:
                await runtime.shutdown()

    async def test_scheduler_and_custom_webhook_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_temp_config(Path(td))
            runtime = NexusRuntime(config=cfg)
            try:
                runtime.db.upsert_custom_tool(
                    name="notify_ci",
                    description="Trigger CI webhook",
                    endpoint_url="https://example.invalid/hook",
                    method="POST",
                )
                runtime.connectors.sync_custom_tools()
                names = {t["name"] for t in runtime.registry.list_llm_schemas()}
                self.assertIn("notify_ci", names)

                past = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
                sched = runtime.db.create_schedule("Test Sched", "Inspect workspace", 60, past)
                triggered = await runtime.scheduler.tick()
                self.assertEqual(len(triggered), 1)
                await asyncio.sleep(0.2)
                updated = runtime.db.get_schedule(sched["id"])
                self.assertEqual(updated["last_run_id"], triggered[0])
            finally:
                await runtime.shutdown()


class TestWebAPI(AsyncHTTPTestCase):
    def get_app(self):
        self._tmp = tempfile.TemporaryDirectory()
        cfg = _make_temp_config(Path(self._tmp.name))
        self.runtime = NexusRuntime(config=cfg)
        return create_tornado_app(self.runtime)

    def tearDown(self) -> None:
        self.runtime.db.close()
        self._tmp.cleanup()
        super().tearDown()

    def test_rest_endpoints(self) -> None:
        # Health
        r = self.fetch("/api/health")
        self.assertEqual(r.code, 200)
        health = json.loads(r.body)
        self.assertIn("connectors", health)
        self.assertGreaterEqual(health["tool_count"], 15)

        # Tools
        r_tools = self.fetch("/api/tools")
        self.assertEqual(r_tools.code, 200)
        tools_data = json.loads(r_tools.body)
        self.assertTrue(any(t["name"] == "read_file" for t in tools_data["tools"]))

        # Memory CRUD
        r_mem = self.fetch(
            "/api/memories",
            method="POST",
            body=json.dumps({"key": "user_pref", "value": "concise", "tags": ["style"]}),
        )
        self.assertEqual(r_mem.code, 201)
        r_mem_list = self.fetch("/api/memories?q=concise")
        self.assertEqual(len(json.loads(r_mem_list.body)["memories"]), 1)

        # Settings live update
        r_set = self.fetch(
            "/api/settings",
            method="POST",
            body=json.dumps({"safety_mode": "auto", "max_steps": 12}),
        )
        self.assertEqual(r_set.code, 200)
        self.assertEqual(json.loads(r_set.body)["settings"]["max_steps"], 12)

        # UI root
        r_ui = self.fetch("/")
        self.assertEqual(r_ui.code, 200)
        self.assertIn(b"NexusAgent", r_ui.body)


class TestProtectedWebAPI(AsyncHTTPTestCase):
    def get_app(self):
        self._tmp = tempfile.TemporaryDirectory()
        cfg = _make_temp_config(Path(self._tmp.name))
        cfg.host = "0.0.0.0"
        cfg.access_token = "test-access-token"
        cfg.allowed_origin = "https://nexus-agent.netlify.app"
        self.runtime = NexusRuntime(config=cfg)
        return create_tornado_app(self.runtime)

    def tearDown(self) -> None:
        self.runtime.db.close()
        self._tmp.cleanup()
        super().tearDown()

    def test_api_requires_token_cookie(self) -> None:
        public_page = self.fetch("/")
        self.assertEqual(public_page.code, 200)

        unauthenticated = self.fetch("/api/settings")
        self.assertEqual(unauthenticated.code, 401)

        rejected = self.fetch(
            "/api/auth",
            method="POST",
            body=json.dumps({"token": "not-the-right-token"}),
        )
        self.assertEqual(rejected.code, 401)

        unicode_token = self.fetch(
            "/api/auth",
            method="POST",
            body=json.dumps({"token": "wrong-\u00e9"}),
        )
        self.assertEqual(unicode_token.code, 401)

        login = self.fetch(
            "/api/auth",
            method="POST",
            body=json.dumps({"token": "test-access-token"}),
        )
        self.assertEqual(login.code, 200)
        set_cookie = login.headers["Set-Cookie"]
        self.assertIn("Secure", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        cookie = login.headers["Set-Cookie"].split(";", maxsplit=1)[0]

        authenticated = self.fetch("/api/settings", headers={"Cookie": cookie})
        self.assertEqual(authenticated.code, 200)
        self.assertNotIn("access_token", json.loads(authenticated.body)["settings"])

    def test_cors_preflight_and_bearer_auth(self) -> None:
        origin = "https://nexus-agent.netlify.app"
        preflight = self.fetch(
            "/api/settings",
            method="OPTIONS",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        self.assertEqual(preflight.code, 204)
        self.assertEqual(preflight.headers["Access-Control-Allow-Origin"], origin)
        self.assertIn("Authorization", preflight.headers["Access-Control-Allow-Headers"])

        authenticated = self.fetch(
            "/api/settings",
            headers={
                "Origin": origin,
                "Authorization": "Bearer test-access-token",
            },
        )
        self.assertEqual(authenticated.code, 200)
        self.assertEqual(authenticated.headers["Access-Control-Allow-Origin"], origin)

        untrusted_origin = self.fetch(
            "/api/settings",
            headers={
                "Origin": "https://untrusted.example",
                "Authorization": "Bearer test-access-token",
            },
        )
        self.assertEqual(untrusted_origin.code, 200)
        self.assertNotIn("Access-Control-Allow-Origin", untrusted_origin.headers)


if __name__ == "__main__":
    unittest.main()
