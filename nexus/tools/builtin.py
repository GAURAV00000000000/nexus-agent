"""Built-in workspace, shell, web, memory, and scheduler tools."""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup

from nexus.tools.registry import ToolContext, ToolDefinition, ToolRegistry


def _resolve_workspace_path(ctx: ToolContext, raw_path: str) -> Path:
    """Resolve a relative or workspace path safely inside workspace_dir."""
    root = ctx.config.workspace_dir.resolve()
    candidate = Path(raw_path or ".")
    resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(
            f"Access denied: '{raw_path}' resolves outside workspace '{root}'."
        )
    return resolved


# --- Filesystem Tools ---

async def _list_directory(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    target = _resolve_workspace_path(ctx, str(args.get("path", ".")))
    if not target.exists():
        raise FileNotFoundError(f"Directory does not exist: {target}")
    if not target.is_dir():
        raise NotADirectoryError(f"Not a directory: {target}")

    entries: list[dict[str, Any]] = []
    for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:200]:
        entries.append(
            {
                "name": item.name,
                "type": "dir" if item.is_dir() else "file",
                "size": item.stat().st_size if item.is_file() else 0,
            }
        )
    return {"path": str(target.relative_to(ctx.config.workspace_dir.resolve())), "entries": entries}


async def _read_file(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    target = _resolve_workspace_path(ctx, str(args["path"]))
    if not target.exists():
        raise FileNotFoundError(f"File not found: {args['path']}")
    if not target.is_file():
        raise IsADirectoryError(f"Path is a directory, not a file: {args['path']}")
    text = target.read_text(encoding="utf-8", errors="replace")
    max_chars = int(args.get("max_chars", 24000))
    truncated = len(text) > max_chars
    return {
        "path": str(target.relative_to(ctx.config.workspace_dir.resolve())),
        "content": text[:max_chars],
        "truncated": truncated,
        "size_bytes": target.stat().st_size,
    }


async def _write_file(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    target = _resolve_workspace_path(ctx, str(args["path"]))
    target.parent.mkdir(parents=True, exist_ok=True)
    content = str(args["content"])
    mode = "a" if args.get("append") else "w"
    with target.open(mode, encoding="utf-8") as fh:
        fh.write(content)
    return {
        "path": str(target.relative_to(ctx.config.workspace_dir.resolve())),
        "bytes_written": len(content.encode("utf-8")),
        "appended": bool(args.get("append")),
    }


async def _edit_file(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    target = _resolve_workspace_path(ctx, str(args["path"]))
    if not target.exists():
        raise FileNotFoundError(f"File not found: {args['path']}")
    original = target.read_text(encoding="utf-8")
    old_text = str(args["old_text"])
    new_text = str(args["new_text"])
    if old_text not in original:
        raise ValueError(f"Target snippet not found in '{args['path']}'.")
    count = original.count(old_text)
    updated = original.replace(old_text, new_text, 1 if not args.get("replace_all") else -1)
    target.write_text(updated, encoding="utf-8")
    return {
        "path": str(target.relative_to(ctx.config.workspace_dir.resolve())),
        "replacements": count if args.get("replace_all") else 1,
    }


async def _search_files(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    root = _resolve_workspace_path(ctx, str(args.get("path", ".")))
    pattern = re.compile(str(args["pattern"]), re.IGNORECASE)
    matches: list[dict[str, Any]] = []
    for file_path in root.rglob("*"):
        if not file_path.is_file() or file_path.stat().st_size > 1_000_000:
            continue
        try:
            lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for idx, line in enumerate(lines, start=1):
            if pattern.search(line):
                matches.append(
                    {
                        "file": str(file_path.relative_to(ctx.config.workspace_dir.resolve())),
                        "line": idx,
                        "text": line[:240],
                    }
                )
                if len(matches) >= 60:
                    return {"matches": matches, "truncated": True}
    return {"matches": matches, "truncated": False}


# --- Shell Tool ---

async def _run_command(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    cmd = str(args["command"])
    cwd = _resolve_workspace_path(ctx, str(args.get("cwd", ".")))
    timeout = min(int(args.get("timeout", ctx.config.command_timeout_sec)), 120)

    if os.name == "nt":
        proc = await asyncio.create_subprocess_exec(
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            cmd,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    else:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise TimeoutError(f"Command timed out after {timeout}s")

    stdout = stdout_b.decode("utf-8", errors="replace").strip()
    stderr = stderr_b.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command exited with code {proc.returncode}. stderr: {stderr[:1500]} stdout: {stdout[:800]}"
        )
    return {
        "returncode": proc.returncode,
        "stdout": stdout[:8000],
        "stderr": stderr[:2000],
    }


# --- Web & HTTP Tools ---

async def _fetch_webpage(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    url = str(args["url"]).strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("URL must start with http:// or https://")
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "NexusAgent/1.0"})
        resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    links = [
        {"text": a.get_text(strip=True)[:80], "href": a["href"]}
        for a in soup.find_all("a", href=True)[:20]
    ]
    return {
        "url": str(resp.url),
        "status_code": resp.status_code,
        "title": title,
        "text": text[:10000],
        "links": links,
    }


async def _web_search(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    query = str(args["query"]).strip()
    max_results = min(int(args.get("max_results", 6)), 12)
    url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0 NexusAgent/1.0"})
        resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    results: list[dict[str, str]] = []
    for node in soup.select(".result")[:max_results]:
        link_el = node.select_one(".result__a")
        snippet_el = node.select_one(".result__snippet")
        if not link_el:
            continue
        results.append(
            {
                "title": link_el.get_text(" ", strip=True),
                "url": str(link_el.get("href", "")),
                "snippet": snippet_el.get_text(" ", strip=True) if snippet_el else "",
            }
        )
    return {"query": query, "results": results}


async def _http_request(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    method = str(args.get("method", "GET")).upper()
    url = str(args["url"]).strip()
    headers = args.get("headers") or {}
    json_body = args.get("json_body")
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
        resp = await client.request(method, url, headers=headers, json=json_body)
        resp.raise_for_status()
        try:
            body: Any = resp.json()
        except ValueError:
            body = resp.text[:6000]
    return {"status_code": resp.status_code, "headers": dict(resp.headers), "body": body}


# --- Memory Tools ---

async def _memory_store(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    return ctx.db.upsert_memory(
        key=str(args["key"]),
        value=str(args["value"]),
        tags=args.get("tags") or [],
        source_run_id=ctx.run_id,
    )


async def _memory_recall(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    item = ctx.db.get_memory(str(args["key"]))
    if not item:
        return {"found": False, "key": args["key"]}
    return {"found": True, "memory": item}


async def _memory_search(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    items = ctx.db.search_memories(str(args.get("query", "")), limit=int(args.get("limit", 15)))
    return {"count": len(items), "memories": items}


# --- Scheduler & Runtime Tools ---

async def _schedule_task(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    interval = max(10, int(args["interval_seconds"]))
    next_run = (datetime.now(timezone.utc) + timedelta(seconds=interval)).isoformat()
    return ctx.db.create_schedule(
        name=str(args["name"]),
        goal=str(args["goal"]),
        interval_seconds=interval,
        next_run_at=next_run,
    )


async def _list_schedules(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    return {"schedules": ctx.db.list_schedules()}


async def _list_recent_runs(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    runs = ctx.db.list_runs(limit=min(int(args.get("limit", 10)), 30))
    return {
        "runs": [
            {
                "id": r["id"],
                "goal": r["goal"],
                "status": r["status"],
                "adaptation_count": r["adaptation_count"],
                "created_at": r["created_at"],
            }
            for r in runs
        ]
    }


def register_builtin_tools(registry: ToolRegistry) -> None:
    """Register all built-in filesystem, shell, web, memory, and scheduler tools."""
    tools = [
        ToolDefinition(
            name="list_directory",
            description="List files and subdirectories inside the workspace.",
            category="filesystem",
            risk_level="safe",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative directory path (default '.')"}
                },
            },
            handler=_list_directory,
        ),
        ToolDefinition(
            name="read_file",
            description="Read the UTF-8 contents of a file inside the workspace.",
            category="filesystem",
            risk_level="safe",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to file"},
                    "max_chars": {"type": "integer", "description": "Max characters to read"},
                },
                "required": ["path"],
            },
            handler=_read_file,
        ),
        ToolDefinition(
            name="write_file",
            description="Create, overwrite, or append to a file inside the workspace.",
            category="filesystem",
            risk_level="mutating",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to write"},
                    "content": {"type": "string", "description": "Text content to write"},
                    "append": {"type": "boolean", "description": "Append instead of overwriting"},
                },
                "required": ["path", "content"],
            },
            handler=_write_file,
        ),
        ToolDefinition(
            name="edit_file",
            description="Replace an exact snippet of text inside an existing workspace file.",
            category="filesystem",
            risk_level="mutating",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to file"},
                    "old_text": {"type": "string", "description": "Exact existing text to replace"},
                    "new_text": {"type": "string", "description": "Replacement text"},
                    "replace_all": {"type": "boolean", "description": "Replace all occurrences"},
                },
                "required": ["path", "old_text", "new_text"],
            },
            handler=_edit_file,
        ),
        ToolDefinition(
            name="search_files",
            description="Search workspace files using a regular expression.",
            category="filesystem",
            risk_level="safe",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex pattern to match"},
                    "path": {"type": "string", "description": "Subdirectory to search"},
                },
                "required": ["pattern"],
            },
            handler=_search_files,
        ),
        ToolDefinition(
            name="run_command",
            description="Execute a shell command inside the workspace and capture stdout/stderr.",
            category="system",
            risk_level="mutating",
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to run"},
                    "cwd": {"type": "string", "description": "Relative working directory"},
                    "timeout": {"type": "integer", "description": "Timeout in seconds"},
                },
                "required": ["command"],
            },
            handler=_run_command,
        ),
        ToolDefinition(
            name="fetch_webpage",
            description="Fetch a webpage URL and extract its title, readable text, and links.",
            category="web",
            risk_level="safe",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "HTTP/HTTPS URL to fetch"}
                },
                "required": ["url"],
            },
            handler=_fetch_webpage,
        ),
        ToolDefinition(
            name="web_search",
            description="Search the web for current information and return top matching links and snippets.",
            category="web",
            risk_level="safe",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "max_results": {"type": "integer", "description": "Number of results (1-12)"},
                },
                "required": ["query"],
            },
            handler=_web_search,
        ),
        ToolDefinition(
            name="http_request",
            description="Make an HTTP REST API call (GET, POST, PUT, DELETE) and parse JSON or text.",
            category="web",
            risk_level="external",
            parameters={
                "type": "object",
                "properties": {
                    "method": {"type": "string", "description": "HTTP method"},
                    "url": {"type": "string", "description": "Target endpoint URL"},
                    "headers": {"type": "object", "description": "Optional HTTP headers"},
                    "json_body": {"type": "object", "description": "Optional JSON request body"},
                },
                "required": ["url"],
            },
            handler=_http_request,
        ),
        ToolDefinition(
            name="memory_store",
            description="Save or update a persistent long-term memory entry across tasks.",
            category="memory",
            risk_level="safe",
            parameters={
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "Unique memory key"},
                    "value": {"type": "string", "description": "Fact, insight, or preference to remember"},
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Searchable tags",
                    },
                },
                "required": ["key", "value"],
            },
            handler=_memory_store,
        ),
        ToolDefinition(
            name="memory_recall",
            description="Retrieve an exact long-term memory entry by key.",
            category="memory",
            risk_level="safe",
            parameters={
                "type": "object",
                "properties": {"key": {"type": "string", "description": "Memory key"}},
                "required": ["key"],
            },
            handler=_memory_recall,
        ),
        ToolDefinition(
            name="memory_search",
            description="Search long-term memories by keyword or tag.",
            category="memory",
            risk_level="safe",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search term"},
                    "limit": {"type": "integer", "description": "Max items"},
                },
            },
            handler=_memory_search,
        ),
        ToolDefinition(
            name="schedule_task",
            description="Schedule an autonomous recurring task at a fixed interval in seconds.",
            category="scheduler",
            risk_level="mutating",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Short schedule name"},
                    "goal": {"type": "string", "description": "Autonomous goal to execute"},
                    "interval_seconds": {
                        "type": "integer",
                        "description": "Interval in seconds (minimum 10)",
                    },
                },
                "required": ["name", "goal", "interval_seconds"],
            },
            handler=_schedule_task,
        ),
        ToolDefinition(
            name="list_schedules",
            description="List configured recurring autonomous task schedules.",
            category="scheduler",
            risk_level="safe",
            parameters={"type": "object", "properties": {}},
            handler=_list_schedules,
        ),
        ToolDefinition(
            name="list_recent_runs",
            description="Inspect recent autonomous task runs and their outcomes.",
            category="scheduler",
            risk_level="safe",
            parameters={
                "type": "object",
                "properties": {"limit": {"type": "integer", "description": "Max runs to return"}},
            },
            handler=_list_recent_runs,
        ),
    ]
    for tool in tools:
        registry.register(tool)
