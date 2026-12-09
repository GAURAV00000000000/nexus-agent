"""Unified multi-provider LLM client with native tool calling and demo fallback."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from nexus.config import NexusConfig
from nexus.models import ToolCall, new_id


@dataclass
class LLMResponse:
    """Normalized LLM response across providers."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


DEFAULT_MODELS = {
    "gemini": "gemini-3.8-flash",
    "openai": "gpt-6.2-sol",
    "anthropic": "claude-sonnet-5-5",
    "ollama": "llama3.1",
    "demo": "nexus-demo-planner-v1",
}


def resolve_provider(config: NexusConfig) -> tuple[str, str]:
    """Select active provider and model from config."""
    pref = (config.provider or "auto").lower()
    if pref != "auto":
        return pref, config.model or DEFAULT_MODELS.get(pref, "")

    if config.gemini_api_key:
        return "gemini", config.model or DEFAULT_MODELS["gemini"]
    if config.openai_api_key:
        return "openai", config.model or DEFAULT_MODELS["openai"]
    if config.anthropic_api_key:
        return "anthropic", config.model or DEFAULT_MODELS["anthropic"]
    return "demo", config.model or DEFAULT_MODELS["demo"]


class BaseLLMClient:
    """Interface for all LLM providers."""

    provider_name: str = "base"
    model_name: str = ""

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str = "",
        temperature: float = 0.2,
    ) -> LLMResponse:
        raise NotImplementedError


class OpenAICompatClient(BaseLLMClient):
    """OpenAI and OpenAI-compatible Chat Completions API client."""

    def __init__(self, api_key: str, base_url: str, model: str) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.provider_name = "openai"
        self.model_name = model

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str = "",
        temperature: float = 0.2,
    ) -> LLMResponse:
        payload_msgs: list[dict[str, Any]] = []
        if system_prompt:
            payload_msgs.append({"role": "system", "content": system_prompt})

        for m in messages:
            role = m["role"]
            if role == "tool":
                payload_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": m.get("tool_call_id", "call_0"),
                        "content": str(m.get("content", "")),
                    }
                )
            elif role == "assistant" and m.get("tool_calls"):
                payload_msgs.append(
                    {
                        "role": "assistant",
                        "content": m.get("content") or None,
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": json.dumps(tc.get("arguments", {})),
                                },
                            }
                            for tc in m["tool_calls"]
                        ],
                    }
                )
            else:
                payload_msgs.append({"role": role, "content": str(m.get("content", ""))})

        body: dict[str, Any] = {
            "model": self.model_name,
            "messages": payload_msgs,
            "temperature": temperature,
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["parameters"],
                    },
                }
                for t in tools
            ]
            body["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions", headers=headers, json=body
            )
            resp.raise_for_status()
            data = resp.json()

        choice = data["choices"][0]["message"]
        calls: list[ToolCall] = []
        for tc in choice.get("tool_calls") or []:
            fn = tc.get("function", {})
            raw_args = fn.get("arguments", "{}")
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                parsed_args = {}
            calls.append(
                ToolCall(
                    id=tc.get("id") or new_id("tc"),
                    name=fn.get("name", ""),
                    arguments=parsed_args or {},
                )
            )

        return LLMResponse(
            text=choice.get("content") or "",
            tool_calls=calls,
            provider=self.provider_name,
            model=self.model_name,
            raw=data,
        )


class GeminiClient(BaseLLMClient):
    """Google Gemini API client using REST generateContent with function calling."""

    def __init__(self, api_key: str, model: str) -> None:
        self.api_key = api_key
        self.provider_name = "gemini"
        self.model_name = model

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str = "",
        temperature: float = 0.2,
    ) -> LLMResponse:
        contents: list[dict[str, Any]] = []
        for m in messages:
            role = m["role"]
            if role == "user":
                contents.append({"role": "user", "parts": [{"text": str(m.get("content", ""))}]})
            elif role == "assistant":
                parts: list[dict[str, Any]] = []
                if m.get("content"):
                    parts.append({"text": str(m["content"])})
                for tc in m.get("tool_calls") or []:
                    parts.append(
                        {
                            "functionCall": {
                                "name": tc["name"],
                                "args": tc.get("arguments", {}),
                            }
                        }
                    )
                if parts:
                    contents.append({"role": "model", "parts": parts})
            elif role == "tool":
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": m.get("tool_name", "tool"),
                                    "response": {"result": str(m.get("content", ""))},
                                }
                            }
                        ],
                    }
                )

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature},
        }
        if system_prompt:
            body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        if tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"],
                            "description": t["description"],
                            "parameters": _sanitize_gemini_schema(t["parameters"]),
                        }
                        for t in tools
                    ]
                }
            ]

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model_name}:generateContent"
        )
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                url,
                json=body,
                headers={"x-goog-api-key": self.api_key},
            )
            resp.raise_for_status()
            data = resp.json()

        candidates = data.get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for part in parts:
            if "text" in part:
                text_parts.append(part["text"])
            elif "functionCall" in part:
                fc = part["functionCall"]
                calls.append(
                    ToolCall(
                        id=new_id("tc"),
                        name=fc.get("name", ""),
                        arguments=fc.get("args") or {},
                    )
                )

        return LLMResponse(
            text="\n".join(text_parts).strip(),
            tool_calls=calls,
            provider=self.provider_name,
            model=self.model_name,
            raw=data,
        )


def _sanitize_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Strip JSON schema fields unsupported by Gemini functionDeclarations."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    cleaned: dict[str, Any] = {}
    allowed_keys = {"type", "description", "properties", "required", "items", "enum"}
    for k, v in schema.items():
        if k not in allowed_keys:
            continue
        if k == "properties" and isinstance(v, dict):
            cleaned[k] = {pk: _sanitize_gemini_schema(pv) for pk, pv in v.items()}
        elif k == "items" and isinstance(v, dict):
            cleaned[k] = _sanitize_gemini_schema(v)
        else:
            cleaned[k] = v
    return cleaned


class AnthropicClient(BaseLLMClient):
    """Anthropic Messages API client with native tool use."""

    def __init__(self, api_key: str, model: str) -> None:
        self.api_key = api_key
        self.provider_name = "anthropic"
        self.model_name = model

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str = "",
        temperature: float = 0.2,
    ) -> LLMResponse:
        conv: list[dict[str, Any]] = []
        for m in messages:
            role = m["role"]
            if role == "tool":
                conv.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": m.get("tool_call_id", "tc_0"),
                                "content": str(m.get("content", "")),
                            }
                        ],
                    }
                )
            elif role == "assistant" and m.get("tool_calls"):
                blocks: list[dict[str, Any]] = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": str(m["content"])})
                for tc in m["tool_calls"]:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc["id"],
                            "name": tc["name"],
                            "input": tc.get("arguments", {}),
                        }
                    )
                conv.append({"role": "assistant", "content": blocks})
            else:
                conv.append({"role": role, "content": str(m.get("content", ""))})

        body: dict[str, Any] = {
            "model": self.model_name,
            "max_tokens": 4096,
            "messages": conv,
        }
        if system_prompt:
            body["system"] = system_prompt
        if tools:
            body["tools"] = [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "input_schema": t["parameters"],
                }
                for t in tools
            ]

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages", headers=headers, json=body
            )
            resp.raise_for_status()
            data = resp.json()

        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in data.get("content", []):
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                calls.append(
                    ToolCall(
                        id=block.get("id") or new_id("tc"),
                        name=block.get("name", ""),
                        arguments=block.get("input") or {},
                    )
                )

        return LLMResponse(
            text="\n".join(text_parts).strip(),
            tool_calls=calls,
            provider=self.provider_name,
            model=self.model_name,
            raw=data,
        )


class OllamaClient(BaseLLMClient):
    """Local Ollama chat API client."""

    def __init__(self, base_url: str, model: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.provider_name = "ollama"
        self.model_name = model

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str = "",
        temperature: float = 0.2,
    ) -> LLMResponse:
        conv: list[dict[str, Any]] = []
        if system_prompt:
            conv.append({"role": "system", "content": system_prompt})
        for m in messages:
            conv.append({"role": m["role"], "content": str(m.get("content", ""))})

        body: dict[str, Any] = {
            "model": self.model_name,
            "messages": conv,
            "stream": False,
            "options": {"temperature": temperature},
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["parameters"],
                    },
                }
                for t in tools
            ]

        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(f"{self.base_url}/api/chat", json=body)
            resp.raise_for_status()
            data = resp.json()

        msg = data.get("message", {})
        calls: list[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {})
            calls.append(
                ToolCall(
                    id=new_id("tc"),
                    name=fn.get("name", ""),
                    arguments=fn.get("arguments") or {},
                )
            )
        return LLMResponse(
            text=msg.get("content") or "",
            tool_calls=calls,
            provider=self.provider_name,
            model=self.model_name,
            raw=data,
        )


class DemoLLMClient(BaseLLMClient):
    """Offline heuristic planner/executor used when no external LLM API key is configured.

    Executes real tools on the workspace/web/memory and demonstrates multi-step planning,
    decision-making, error recovery, and dynamic adaptation out-of-the-box.
    """

    def __init__(self, model: str = "nexus-demo-planner-v1") -> None:
        self.provider_name = "demo"
        self.model_name = model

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

        tool_names = {t["name"] for t in (tools or [])}

        # 1. Planning prompt detection
        if "PLANNING_REQUEST" in last_user:
            goal_match = re.search(r"GOAL:\s*(.+)", last_user)
            goal = goal_match.group(1).strip() if goal_match else last_user
            steps = self._build_demo_plan(goal, tool_names)
            return LLMResponse(
                text=json.dumps({"steps": steps}),
                provider=self.provider_name,
                model=self.model_name,
            )

        # 2. Replanning prompt detection
        if "REPLAN_REQUEST" in last_user:
            steps = [
                {
                    "title": "Inspect current workspace state",
                    "description": "Re-verify available files and environment after the obstacle.",
                    "suggested_tool": "list_directory",
                    "fallback_strategy": "Proceed with partial summary if workspace is empty.",
                },
                {
                    "title": "Produce adapted deliverable",
                    "description": "Write an updated output or record findings in persistent memory.",
                    "suggested_tool": "write_file",
                    "fallback_strategy": "Store findings in memory_store.",
                },
            ]
            return LLMResponse(
                text=json.dumps(
                    {
                        "adaptation_reason": "Obstacle detected; switched to workspace inspection and resilient fallback path.",
                        "steps": steps,
                    }
                ),
                provider=self.provider_name,
                model=self.model_name,
            )

        # 3. Step execution heuristics based on tool history
        tool_results = [m for m in messages if m["role"] == "tool"]
        called_tools = [m.get("tool_name") for m in tool_results]
        raw_first = str(messages[0].get("content", "")) if messages else last_user
        extracted = re.search(r"Execute this goal autonomously:\s*(.+)", raw_first)
        goal_text = extracted.group(1).strip() if extracted else raw_first

        # Check if goal asks to read a specific missing file first (demonstrates adaptation)
        file_match = re.search(r"read\s+([A-Za-z0-9_.\-/]+)", goal_text, re.IGNORECASE)
        if not tool_results:
            if file_match and "read_file" in tool_names:
                return LLMResponse(
                    text="Inspecting the requested target file first.",
                    tool_calls=[
                        ToolCall(
                            id=new_id("tc"),
                            name="read_file",
                            arguments={"path": file_match.group(1)},
                        )
                    ],
                    provider=self.provider_name,
                    model=self.model_name,
                )
            if "http" in goal_text.lower() and "fetch_webpage" in tool_names:
                url_match = re.search(r"https?://\S+", goal_text)
                if url_match:
                    return LLMResponse(
                        text="Fetching the target URL to gather live information.",
                        tool_calls=[
                            ToolCall(
                                id=new_id("tc"),
                                name="fetch_webpage",
                                arguments={"url": url_match.group(0).rstrip(".,)")},
                            )
                        ],
                        provider=self.provider_name,
                        model=self.model_name,
                    )
            if "list_directory" in tool_names:
                return LLMResponse(
                    text="Surveying the workspace directory to understand current state.",
                    tool_calls=[
                        ToolCall(id=new_id("tc"), name="list_directory", arguments={"path": "."})
                    ],
                    provider=self.provider_name,
                    model=self.model_name,
                )

        # If last tool failed, adapt by listing directory or searching memory
        if tool_results:
            last_res_raw = str(tool_results[-1].get("content", ""))
            if '"ok": false' in last_res_raw.lower() and "list_directory" not in called_tools:
                if "list_directory" in tool_names:
                    return LLMResponse(
                        text="Previous action failed; adapting by listing the workspace to locate alternatives.",
                        tool_calls=[
                            ToolCall(
                                id=new_id("tc"), name="list_directory", arguments={"path": "."}
                            )
                        ],
                        provider=self.provider_name,
                        model=self.model_name,
                    )

        # Write report if requested and not yet written
        report_match = re.search(
            r"(?:write|save|create)\s+(?:a\s+)?(?:summary\s+|report\s+)?(?:to\s+)?([A-Za-z0-9_.\-/]+\.(?:md|txt|json))",
            goal_text,
            re.IGNORECASE,
        )
        if report_match and "write_file" in tool_names and "write_file" not in called_tools:
            target = report_match.group(1)
            obs_snippet = str(tool_results[-1].get("content", ""))[:600] if tool_results else "No prior outputs."
            content = (
                f"# Autonomous Task Report\n\n"
                f"**Goal:** {goal_text}\n\n"
                f"## Observations\n\n```\n{obs_snippet}\n```\n\n"
                f"Generated by NexusAgent (`{self.model_name}`).\n"
            )
            return LLMResponse(
                text=f"Writing deliverable to `{target}`.",
                tool_calls=[
                    ToolCall(
                        id=new_id("tc"),
                        name="write_file",
                        arguments={"path": target, "content": content},
                    )
                ],
                provider=self.provider_name,
                model=self.model_name,
            )

        # Save summary to memory if not yet stored
        if "memory_store" in tool_names and "memory_store" not in called_tools:
            return LLMResponse(
                text="Persisting task outcome to long-term memory for future recall.",
                tool_calls=[
                    ToolCall(
                        id=new_id("tc"),
                        name="memory_store",
                        arguments={
                            "key": f"task:{re.sub(r'[^a-z0-9]+', '_', goal_text.lower())[:36].strip('_')}",
                            "value": f"Completed goal '{goal_text[:120]}' using tools: {', '.join(str(t) for t in called_tools)}",
                            "tags": ["autonomous_run", "demo"],
                        },
                    )
                ],
                provider=self.provider_name,
                model=self.model_name,
            )

        summary = (
            f"Task completed in Demo/Offline Reasoning Mode (`{self.model_name}`).\n\n"
            f"- **Goal**: {goal_text}\n"
            f"- **Tools executed**: {', '.join(str(t) for t in called_tools) or 'none'}\n"
            f"- **Next step**: Add a Gemini, OpenAI, Anthropic, or Ollama key in Settings for full general-purpose LLM reasoning."
        )
        return LLMResponse(text=summary, provider=self.provider_name, model=self.model_name)

    @staticmethod
    def _build_demo_plan(goal: str, tool_names: set[str]) -> list[dict[str, str]]:
        steps = [
            {
                "title": "Inspect workspace and context",
                "description": f"Examine relevant files or URLs for: {goal[:100]}",
                "suggested_tool": "list_directory" if "list_directory" in tool_names else "",
                "fallback_strategy": "Search long-term memory if filesystem access fails.",
            },
            {
                "title": "Execute core task actions",
                "description": "Perform required file, web, or command operations.",
                "suggested_tool": "write_file" if "write_file" in tool_names else "",
                "fallback_strategy": "Adapt plan and use alternative tools on errors.",
            },
            {
                "title": "Persist memory and verify result",
                "description": "Store key findings in memory and confirm completion criteria.",
                "suggested_tool": "memory_store" if "memory_store" in tool_names else "",
                "fallback_strategy": "Return structured summary directly.",
            },
        ]
        return steps


def build_llm_client(config: NexusConfig) -> BaseLLMClient:
    """Instantiate the active LLM client based on resolved provider."""
    provider, model = resolve_provider(config)
    if provider == "gemini" and config.gemini_api_key:
        return GeminiClient(api_key=config.gemini_api_key, model=model)
    if provider == "openai" and config.openai_api_key:
        return OpenAICompatClient(
            api_key=config.openai_api_key, base_url=config.openai_base_url, model=model
        )
    if provider == "anthropic" and config.anthropic_api_key:
        return AnthropicClient(api_key=config.anthropic_api_key, model=model)
    if provider == "ollama":
        return OllamaClient(base_url=config.ollama_base_url, model=model)
    return DemoLLMClient(model=model or DEFAULT_MODELS["demo"])
