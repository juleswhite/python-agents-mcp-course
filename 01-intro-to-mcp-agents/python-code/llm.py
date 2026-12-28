"""
LLM Abstraction Layer - Tutorial 02

Provides a unified interface for different LLM providers.
Supports OpenAI, Anthropic (Claude), and Google (Gemini).
"""

import os
import json
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx


# === Types ===

@dataclass
class ToolCall:
    """A tool call made by the LLM."""
    name: str
    arguments: dict[str, Any]
    # Links a tool result back to the call that produced it
    id: str = field(default_factory=lambda: f"call_{uuid.uuid4().hex[:12]}")
    # Gemini 3 models return a "thoughtSignature" with function calls that
    # must be sent back unchanged in the conversation history
    thought_signature: str | None = None


@dataclass
class Message:
    """
    A message in the conversation.

    - "system" / "user": plain text in `content`
    - "assistant": optional text in `content`, plus any `tool_calls` it made
    - "tool": the result of one tool call, in `content`, linked by `tool_call_id`
    """
    role: Literal["user", "assistant", "system", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None


@dataclass
class Tool:
    """A tool definition for the LLM."""
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class LLMResponse:
    """Response from the LLM."""
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLMProvider(ABC):
    """Abstract base class for LLM providers."""

    @abstractmethod
    async def chat(self, messages: list[Message], tools: list[Tool] | None = None) -> LLMResponse:
        """Send messages to the LLM and get a response."""
        pass


# === Providers ===

class AnthropicProvider(LLMProvider):
    """Anthropic Claude provider."""

    def __init__(self, api_key: str, model: str = "claude-sonnet-4-20250514"):
        self.api_key = api_key
        self.model = model

    @staticmethod
    def _to_anthropic_messages(messages: list[Message]) -> list[dict[str, Any]]:
        """Convert our messages to Anthropic's format (tool_use / tool_result blocks)."""
        result: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "system":
                continue
            if m.role == "assistant":
                blocks: list[dict[str, Any]] = []
                if m.content:
                    blocks.append({"type": "text", "text": m.content})
                for tc in m.tool_calls:
                    blocks.append({
                        "type": "tool_use",
                        "id": tc.id,
                        "name": tc.name,
                        "input": tc.arguments,
                    })
                result.append({"role": "assistant", "content": blocks})
            elif m.role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": m.tool_call_id,
                    "content": m.content,
                }
                # All results for one assistant turn go in a single user message
                prev = result[-1] if result else None
                if prev and prev["role"] == "user" and isinstance(prev["content"], list):
                    prev["content"].append(block)
                else:
                    result.append({"role": "user", "content": [block]})
            else:
                result.append({"role": "user", "content": m.content})
        return result

    async def chat(self, messages: list[Message], tools: list[Tool] | None = None) -> LLMResponse:
        system_message = next((m for m in messages if m.role == "system"), None)

        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": 4096,
            "messages": self._to_anthropic_messages(messages),
        }

        if system_message:
            body["system"] = system_message.content

        if tools:
            body["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                }
                for t in tools
            ]

        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                },
                json=body,
                timeout=60.0,
            )

            if response.status_code != 200:
                raise Exception(f"Anthropic API error: {response.status_code} - {response.text}")

            data = response.json()

        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        for block in data["content"]:
            if block["type"] == "text":
                text_parts.append(block["text"])
            elif block["type"] == "tool_use":
                tool_calls.append(ToolCall(
                    name=block["name"],
                    arguments=block["input"],
                    id=block["id"],
                ))

        content = "\n".join(text_parts) if text_parts else None
        return LLMResponse(content=content, tool_calls=tool_calls)


class OpenAIProvider(LLMProvider):
    """OpenAI provider."""

    def __init__(self, api_key: str, model: str = "gpt-4o"):
        self.api_key = api_key
        self.model = model

    @staticmethod
    def _to_openai_messages(messages: list[Message]) -> list[dict[str, Any]]:
        """Convert our messages to OpenAI's format (tool_calls / role "tool")."""
        result: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "assistant" and m.tool_calls:
                result.append({
                    "role": "assistant",
                    "content": m.content or None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments),
                            },
                        }
                        for tc in m.tool_calls
                    ],
                })
            elif m.role == "tool":
                result.append({
                    "role": "tool",
                    "tool_call_id": m.tool_call_id,
                    "content": m.content,
                })
            else:
                result.append({"role": m.role, "content": m.content})
        return result

    async def chat(self, messages: list[Message], tools: list[Tool] | None = None) -> LLMResponse:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": self._to_openai_messages(messages),
        }

        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in tools
            ]

        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
                json=body,
                timeout=60.0,
            )

            if response.status_code != 200:
                raise Exception(f"OpenAI API error: {response.status_code} - {response.text}")

            data = response.json()

        choice = data["choices"][0]
        message = choice["message"]

        tool_calls: list[ToolCall] = []
        if message.get("tool_calls"):
            for tc in message["tool_calls"]:
                tool_calls.append(ToolCall(
                    name=tc["function"]["name"],
                    arguments=json.loads(tc["function"]["arguments"]),
                    id=tc["id"],
                ))

        return LLMResponse(
            content=message.get("content"),
            tool_calls=tool_calls,
        )


class GeminiProvider(LLMProvider):
    """Google Gemini provider."""

    def __init__(self, api_key: str, model: str = "gemini-1.5-flash"):
        self.api_key = api_key
        self.model = model

    @staticmethod
    def _to_gemini_contents(messages: list[Message]) -> list[dict[str, Any]]:
        """Convert our messages to Gemini's format (functionCall / functionResponse parts)."""
        contents: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "system":
                continue
            if m.role == "assistant":
                parts: list[dict[str, Any]] = []
                if m.content:
                    parts.append({"text": m.content})
                for tc in m.tool_calls:
                    part: dict[str, Any] = {
                        "functionCall": {"name": tc.name, "args": tc.arguments},
                    }
                    if tc.thought_signature:
                        part["thoughtSignature"] = tc.thought_signature
                    parts.append(part)
                contents.append({"role": "model", "parts": parts})
            elif m.role == "tool":
                part = {
                    "functionResponse": {
                        "name": m.tool_name,
                        "response": {"result": m.content},
                    },
                }
                # All responses for one model turn go in a single user turn
                prev = contents[-1] if contents else None
                if prev and prev["role"] == "user" and "functionResponse" in prev["parts"][0]:
                    prev["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
            else:
                contents.append({"role": "user", "parts": [{"text": m.content}]})
        return contents

    async def chat(self, messages: list[Message], tools: list[Tool] | None = None) -> LLMResponse:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"

        contents = self._to_gemini_contents(messages)

        system_instruction = next((m for m in messages if m.role == "system"), None)

        body: dict[str, Any] = {
            "contents": contents,
        }

        if system_instruction:
            body["systemInstruction"] = {"parts": [{"text": system_instruction.content}]}

        if tools:
            body["tools"] = [{
                "functionDeclarations": [
                    {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    }
                    for t in tools
                ],
            }]

        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                headers={"Content-Type": "application/json"},
                json=body,
                timeout=60.0,
            )

            if response.status_code != 200:
                raise Exception(f"Gemini API error: {response.status_code} - {response.text}")

            data = response.json()

        candidate = data["candidates"][0]
        parts = candidate["content"]["parts"]

        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        for part in parts:
            if "text" in part:
                text_parts.append(part["text"])
            elif "functionCall" in part:
                tool_calls.append(ToolCall(
                    name=part["functionCall"]["name"],
                    arguments=part["functionCall"].get("args", {}),
                    thought_signature=part.get("thoughtSignature"),
                ))

        content = "\n".join(text_parts) if text_parts else None
        return LLMResponse(content=content, tool_calls=tool_calls)


# === Factory ===

def create_llm_from_env() -> LLMProvider:
    """Create an LLM provider based on environment variables."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        print("Using Anthropic Claude")
        return AnthropicProvider(os.environ["ANTHROPIC_API_KEY"])
    if os.environ.get("OPENAI_API_KEY"):
        print("Using OpenAI")
        return OpenAIProvider(os.environ["OPENAI_API_KEY"])
    if os.environ.get("GEMINI_API_KEY"):
        print("Using Google Gemini")
        return GeminiProvider(os.environ["GEMINI_API_KEY"])
    raise Exception(
        "No API key found. Set ANTHROPIC_API_KEY, OPENAI_API_KEY, or GEMINI_API_KEY"
    )
