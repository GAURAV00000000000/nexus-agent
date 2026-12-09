"""Connector hub wiring GitHub, Slack, Discord, SMTP Email, and dynamic custom webhook tools."""

from __future__ import annotations

import asyncio
import smtplib
from email.message import EmailMessage
from typing import Any

import httpx

from nexus.config import NexusConfig
from nexus.llm.client import resolve_provider
from nexus.storage.database import Database
from nexus.tools.registry import ToolContext, ToolDefinition, ToolRegistry


async def _github_api(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    endpoint = str(args["endpoint"]).lstrip("/")
    method = str(args.get("method", "GET")).upper()
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "NexusAgent/1.0",
    }
    if ctx.config.github_token:
        headers["Authorization"] = f"Bearer {ctx.config.github_token}"

    url = f"https://api.github.com/{endpoint}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.request(method, url, headers=headers, json=args.get("json_body"))
        resp.raise_for_status()
        return {"status_code": resp.status_code, "data": resp.json()}


async def _send_slack_message(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    url = ctx.config.slack_webhook_url
    if not url:
        raise RuntimeError("Slack connector not configured. Set SLACK_WEBHOOK_URL in Settings.")
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, json={"text": str(args["text"])})
        resp.raise_for_status()
    return {"sent": True, "channel": "slack"}


async def _send_discord_message(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    url = ctx.config.discord_webhook_url
    if not url:
        raise RuntimeError("Discord connector not configured. Set DISCORD_WEBHOOK_URL in Settings.")
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, json={"content": str(args["text"])})
        resp.raise_for_status()
    return {"sent": True, "channel": "discord"}


async def _send_email(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    cfg = ctx.config
    if not (cfg.smtp_host and cfg.smtp_user and cfg.smtp_pass):
        raise RuntimeError("SMTP connector not configured. Set SMTP host, user, and password in Settings.")

    msg = EmailMessage()
    msg["Subject"] = str(args["subject"])
    msg["From"] = cfg.smtp_from or cfg.smtp_user
    msg["To"] = str(args["to"])
    msg.set_content(str(args["body"]))

    def _send_sync() -> None:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20) as server:
            server.starttls()
            server.login(cfg.smtp_user, cfg.smtp_pass)
            server.send_message(msg)

    await asyncio.to_thread(_send_sync)
    return {"sent": True, "to": str(args["to"]), "subject": str(args["subject"])}


class ConnectorHub:
    """Manages external connectors, custom webhook tools, and unified connection health."""

    def __init__(self, config: NexusConfig, db: Database, registry: ToolRegistry) -> None:
        self.config = config
        self.db = db
        self.registry = registry

    def register_connectors(self) -> None:
        """Register connector tools and all persisted custom webhook tools."""
        connector_tools = [
            ToolDefinition(
                name="github_api",
                description="Call GitHub REST API endpoints (e.g. 'repos/owner/repo/issues'). Uses GITHUB_TOKEN if configured.",
                category="connector",
                risk_level="external",
                parameters={
                    "type": "object",
                    "properties": {
                        "endpoint": {"type": "string", "description": "GitHub API path after api.github.com/"},
                        "method": {"type": "string", "description": "HTTP method (GET, POST, PATCH)"},
                        "json_body": {"type": "object", "description": "Optional JSON payload"},
                    },
                    "required": ["endpoint"],
                },
                handler=_github_api,
            ),
            ToolDefinition(
                name="send_slack_message",
                description="Send a notification or task summary to the connected Slack webhook.",
                category="connector",
                risk_level="external",
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string", "description": "Message text"}},
                    "required": ["text"],
                },
                handler=_send_slack_message,
            ),
            ToolDefinition(
                name="send_discord_message",
                description="Send a notification or task summary to the connected Discord webhook.",
                category="connector",
                risk_level="external",
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string", "description": "Message content"}},
                    "required": ["text"],
                },
                handler=_send_discord_message,
            ),
            ToolDefinition(
                name="send_email",
                description="Send an email via the configured SMTP connector.",
                category="connector",
                risk_level="external",
                parameters={
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "Recipient email"},
                        "subject": {"type": "string", "description": "Email subject"},
                        "body": {"type": "string", "description": "Plain text email body"},
                    },
                    "required": ["to", "subject", "body"],
                },
                handler=_send_email,
            ),
        ]
        for tool in connector_tools:
            self.registry.register(tool)

        self.sync_custom_tools()

    def sync_custom_tools(self) -> None:
        """Synchronize persisted custom webhook tools into the live ToolRegistry."""
        for existing in list(self.registry.list_catalog()):
            if existing["category"] == "custom":
                self.registry.unregister(existing["name"])

        for ct in self.db.list_custom_tools():
            if not ct["enabled"]:
                continue
            endpoint_url = ct["endpoint_url"]
            method = ct["method"]
            headers = ct["headers"]

            async def _webhook_handler(
                args: dict[str, Any],
                ctx: ToolContext,
                _url: str = endpoint_url,
                _method: str = method,
                _headers: dict[str, str] = headers,
            ) -> dict[str, Any]:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    resp = await client.request(
                        _method,
                        _url,
                        headers=_headers,
                        json=args if _method != "GET" else None,
                        params=args if _method == "GET" else None,
                    )
                    resp.raise_for_status()
                    try:
                        body: Any = resp.json()
                    except ValueError:
                        body = resp.text[:4000]
                return {"status_code": resp.status_code, "response": body}

            self.registry.register(
                ToolDefinition(
                    name=ct["name"],
                    description=ct["description"],
                    category="custom",
                    risk_level="external",
                    parameters=ct["parameters_schema"],
                    handler=_webhook_handler,
                )
            )

    def get_status(self) -> dict[str, Any]:
        """Return live connection status for all LLM providers, core subsystems, and connectors."""
        active_provider, active_model = resolve_provider(self.config)
        return {
            "active_llm": {"provider": active_provider, "model": active_model},
            "providers": [
                {
                    "id": "gemini",
                    "name": "Google Gemini",
                    "status": "configured" if self.config.gemini_api_key else "not_configured",
                },
                {
                    "id": "openai",
                    "name": "OpenAI / Compatible",
                    "status": "configured" if self.config.openai_api_key else "not_configured",
                },
                {
                    "id": "anthropic",
                    "name": "Anthropic Claude",
                    "status": "configured" if self.config.anthropic_api_key else "not_configured",
                },
                {
                    "id": "ollama",
                    "name": "Ollama Local",
                    "status": "configured" if self.config.ollama_base_url else "not_configured",
                },
                {
                    "id": "demo",
                    "name": "Demo Offline Planner",
                    "status": "connected",
                },
            ],
            "connectors": [
                {
                    "id": "workspace",
                    "name": "Local Workspace & Shell",
                    "status": "connected" if self.config.workspace_dir.exists() else "error",
                    "detail": str(self.config.workspace_dir),
                },
                {
                    "id": "database",
                    "name": "SQLite Memory & State",
                    "status": "connected",
                    "detail": str(self.config.db_path),
                },
                {
                    "id": "web",
                    "name": "Web Search & HTTP Client",
                    "status": "connected",
                    "detail": "httpx + BeautifulSoup4",
                },
                {
                    "id": "github",
                    "name": "GitHub API",
                    "status": "connected" if self.config.github_token else "public_only",
                    "detail": "Authenticated token" if self.config.github_token else "Public endpoints only",
                },
                {
                    "id": "slack",
                    "name": "Slack Webhook",
                    "status": "connected" if self.config.slack_webhook_url else "not_configured",
                    "detail": "Webhook ready" if self.config.slack_webhook_url else "Add SLACK_WEBHOOK_URL",
                },
                {
                    "id": "discord",
                    "name": "Discord Webhook",
                    "status": "connected" if self.config.discord_webhook_url else "not_configured",
                    "detail": "Webhook ready" if self.config.discord_webhook_url else "Add DISCORD_WEBHOOK_URL",
                },
                {
                    "id": "smtp",
                    "name": "SMTP Email",
                    "status": "connected"
                    if (self.config.smtp_host and self.config.smtp_user and self.config.smtp_pass)
                    else "not_configured",
                    "detail": self.config.smtp_host or "Configure SMTP host & credentials",
                },
            ],
            "custom_tools": self.db.list_custom_tools(),
            "tool_count": len(self.registry.list_llm_schemas()),
        }
