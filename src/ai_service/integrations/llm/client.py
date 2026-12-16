"""Async Chat Completions adapter and its explicitly owned HTTP connection pool."""

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, Literal, Protocol, runtime_checkable

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ai_service.core.config import Settings
from ai_service.integrations.llm.exceptions import (
    LLMConfigurationError,
    LLMConnectionError,
    LLMProviderError,
    LLMResponseError,
    LLMTimeoutError,
)
from ai_service.integrations.llm.schemas import (
    AssistantMessage,
    LLMMessage,
    LLMResponse,
    ToolAssistantMessage,
    ToolCall,
    ToolConversationMessage,
    ToolDefinition,
    ToolFunction,
    ToolLLMResponse,
)


class LLMClient(Protocol):
    async def complete(self, messages: Sequence[LLMMessage]) -> LLMResponse:
        """Return a validated assistant response for a text conversation."""
        ...


@runtime_checkable
class ToolCallingLLMClient(LLMClient, Protocol):
    async def complete_with_tools(
        self,
        messages: Sequence[ToolConversationMessage],
        tools: Sequence[ToolDefinition],
        *,
        tool_choice: Literal["auto", "none"] = "auto",
    ) -> ToolLLMResponse:
        """Return text or proposed calls; application code owns dispatch."""
        ...


@runtime_checkable
class StreamingToolCallingLLMClient(ToolCallingLLMClient, Protocol):
    def stream_complete(self, messages: Sequence[LLMMessage]) -> AsyncIterator[str | LLMResponse]:
        """Yield progressive text deltas followed by the validated LLMResponse."""
        ...

    def stream_with_tools(
        self,
        messages: Sequence[ToolConversationMessage],
        tools: Sequence[ToolDefinition],
        *,
        tool_choice: Literal["auto", "none"] = "auto",
    ) -> AsyncIterator[str | ToolLLMResponse]:
        """Yield progressive text deltas (if text turn) followed by validated ToolLLMResponse."""
        ...


class _Choice(BaseModel):
    model_config = ConfigDict(strict=True)

    message: AssistantMessage
    finish_reason: str | None = None


class _Completion(BaseModel):
    model_config = ConfigDict(strict=True)

    model: str = Field(min_length=1)
    choices: list[_Choice] = Field(min_length=1)


class _ToolChoice(BaseModel):
    model_config = ConfigDict(strict=True)

    message: ToolAssistantMessage
    finish_reason: str | None = None


class _ToolCompletion(BaseModel):
    model_config = ConfigDict(strict=True)

    model: str = Field(min_length=1)
    choices: list[_ToolChoice] = Field(min_length=1)


class OpenAICompatibleLLMClient:
    """Use a caller-owned HTTP client; construction performs no network I/O."""

    def __init__(self, settings: Settings, http_client: httpx.AsyncClient) -> None:
        self._settings = settings
        self._http_client = http_client

    async def complete(self, messages: Sequence[LLMMessage]) -> LLMResponse:
        response = await self._post(messages)
        try:
            completion = _Completion.model_validate(response.json())
        except ValueError:
            raise LLMResponseError("LLM provider returned an invalid chat completion.") from None
        choice = completion.choices[0]
        return LLMResponse(
            message=choice.message, model=completion.model, finish_reason=choice.finish_reason
        )

    async def complete_with_tools(
        self,
        messages: Sequence[ToolConversationMessage],
        tools: Sequence[ToolDefinition],
        *,
        tool_choice: Literal["auto", "none"] = "auto",
    ) -> ToolLLMResponse:
        if not tools or len({tool.name for tool in tools}) != len(tools):
            raise ValueError("Tool definitions must be nonempty and uniquely named.")
        if tool_choice not in ("auto", "none"):
            raise ValueError("Unsupported tool choice.")
        response = await self._post(
            messages,
            {
                "tools": [{"type": "function", "function": tool.model_dump()} for tool in tools],
                "tool_choice": tool_choice,
                "parallel_tool_calls": False,
            },
        )
        try:
            if len(response.content) > 65_536:
                raise ValueError("Oversized tool completion")
            completion = _ToolCompletion.model_validate(response.json())
        except (ValueError, RecursionError):
            raise LLMResponseError("LLM provider returned an invalid tool completion.") from None
        choice = completion.choices[0]
        return ToolLLMResponse(
            message=choice.message, model=completion.model, finish_reason=choice.finish_reason
        )

    async def stream_complete(
        self, messages: Sequence[LLMMessage]
    ) -> AsyncIterator[str | LLMResponse]:
        content_parts: list[str] = []
        model_name = self._settings.llm_model or ""
        finish_reason: str | None = None
        async for chunk in self._iter_sse_chunks(messages, stream=True):
            if isinstance(chunk.get("model"), str) and chunk["model"]:
                model_name = chunk["model"]
            choices = chunk.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason") is not None:
                if not isinstance(choice["finish_reason"], str):
                    raise LLMResponseError("LLM provider returned an invalid finish_reason.")
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            piece = delta.get("content")
            if isinstance(piece, str) and piece:
                content_parts.append(piece)
                yield piece
        full_text = "".join(content_parts)
        try:
            validated = LLMResponse.model_validate(
                {
                    "message": {"role": "assistant", "content": full_text},
                    "model": model_name,
                    "finish_reason": finish_reason,
                }
            )
        except ValueError:
            raise LLMResponseError(
                "LLM provider returned an invalid streamed completion."
            ) from None
        yield validated

    async def stream_with_tools(
        self,
        messages: Sequence[ToolConversationMessage],
        tools: Sequence[ToolDefinition],
        *,
        tool_choice: Literal["auto", "none"] = "auto",
    ) -> AsyncIterator[str | ToolLLMResponse]:
        if not tools or len({tool.name for tool in tools}) != len(tools):
            raise ValueError("Tool definitions must be nonempty and uniquely named.")
        if tool_choice not in ("auto", "none"):
            raise ValueError("Unsupported tool choice.")
        extra: dict[str, object] = {
            "tools": [{"type": "function", "function": tool.model_dump()} for tool in tools],
            "tool_choice": tool_choice,
            "parallel_tool_calls": False,
        }
        content_parts: list[str] = []
        content_len = 0
        tool_builders: dict[int, dict[str, str]] = {}
        model_name = self._settings.llm_model or ""
        finish_reason: str | None = None

        async for chunk in self._iter_sse_chunks(messages, extra=extra, stream=True):
            if isinstance(chunk.get("model"), str) and chunk["model"]:
                model_name = chunk["model"]
            choices = chunk.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason") is not None:
                if not isinstance(choice["finish_reason"], str):
                    raise LLMResponseError("LLM provider returned an invalid finish_reason.")
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            raw_tcs = delta.get("tool_calls")
            if isinstance(raw_tcs, list):
                for entry in raw_tcs:
                    if not isinstance(entry, dict):
                        continue
                    idx = entry.get("index", 0)
                    if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx >= 16:
                        raise LLMResponseError("LLM provider returned invalid tool call index.")
                    slot = tool_builders.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if isinstance(entry.get("id"), str) and entry["id"]:
                        slot["id"] += entry["id"]
                    fn = entry.get("function")
                    if isinstance(fn, dict):
                        if isinstance(fn.get("name"), str) and fn["name"]:
                            slot["name"] += fn["name"]
                        if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                            slot["arguments"] += fn["arguments"]
                            if len(slot["arguments"].encode("utf-8")) > 4096:
                                raise LLMResponseError("Tool arguments exceed byte budget.")
            piece = delta.get("content")
            if isinstance(piece, str) and piece and not tool_builders:
                content_len += len(piece)
                if content_len > 8000:
                    raise LLMResponseError("Streamed assistant reply exceeds character budget.")
                content_parts.append(piece)
                yield piece

        built_calls: list[ToolCall] = []
        try:
            for idx in sorted(tool_builders):
                slot = tool_builders[idx]
                built_calls.append(
                    ToolCall(
                        id=slot["id"],
                        function=ToolFunction(name=slot["name"], arguments=slot["arguments"]),
                    )
                )
            full_text = "".join(content_parts) if content_parts else None
            validated = ToolLLMResponse(
                message=ToolAssistantMessage(
                    role="assistant",
                    content=full_text,
                    tool_calls=built_calls,
                ),
                model=model_name,
                finish_reason=finish_reason,
            )
        except ValueError:
            raise LLMResponseError(
                "LLM provider returned an invalid streamed tool reply."
            ) from None
        yield validated

    def _prepare_request(
        self,
        messages: Sequence[ToolConversationMessage],
        extra: dict[str, object] | None = None,
        *,
        stream: bool = False,
    ) -> tuple[str, str, dict[str, object]]:
        settings = self._settings
        key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else ""
        missing = []
        if not key.strip():
            missing.append("LLM_API_KEY")
        if settings.llm_base_url is None:
            missing.append("LLM_BASE_URL")
        if not settings.llm_model:
            missing.append("LLM_MODEL")
        if missing:
            raise LLMConfigurationError(f"Missing LLM configuration: {', '.join(missing)}.")
        if not messages:
            raise ValueError("At least one conversation message is required.")

        payload: dict[str, object] = {
            "model": settings.llm_model,
            "messages": [message.model_dump() for message in messages],
            "stream": stream,
        }
        if extra:
            payload.update(extra)
        url = f"{str(settings.llm_base_url).rstrip('/')}/chat/completions"
        return url, key, payload

    async def _iter_sse_chunks(
        self,
        messages: Sequence[ToolConversationMessage],
        extra: dict[str, object] | None = None,
        *,
        stream: bool = True,
    ) -> AsyncIterator[dict[str, Any]]:
        url, key, payload = self._prepare_request(messages, extra, stream=stream)
        total_bytes = 0
        saw_data = False
        try:
            async with self._http_client.stream(
                "POST",
                url,
                headers={"Authorization": f"Bearer {key}", "Accept": "text/event-stream"},
                json=payload,
                timeout=self._settings.llm_timeout,
                follow_redirects=False,
            ) as response:
                response.raise_for_status()
                async for raw_line in response.aiter_lines():
                    total_bytes += len(raw_line.encode("utf-8")) + 1
                    if total_bytes > 131_072:
                        raise LLMResponseError("Oversized streamed LLM completion.")
                    line = raw_line.strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    saw_data = True
                    try:
                        parsed = json.loads(data_str)
                    except ValueError:
                        raise LLMResponseError("Malformed SSE JSON from LLM provider.") from None
                    if not isinstance(parsed, dict):
                        raise LLMResponseError("Invalid SSE payload from LLM provider.")
                    yield parsed
        except httpx.TimeoutException:
            raise LLMTimeoutError("LLM request timed out.") from None
        except httpx.HTTPStatusError as exc:
            raise LLMProviderError(exc.response.status_code) from None
        except httpx.RequestError:
            raise LLMConnectionError("LLM request failed due to a network error.") from None
        if not saw_data:
            raise LLMResponseError("Empty SSE stream from LLM provider.")

    async def _post(
        self,
        messages: Sequence[ToolConversationMessage],
        extra: dict[str, object] | None = None,
    ) -> httpx.Response:
        settings = self._settings
        key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else ""
        missing = []
        if not key.strip():
            missing.append("LLM_API_KEY")
        if settings.llm_base_url is None:
            missing.append("LLM_BASE_URL")
        if not settings.llm_model:
            missing.append("LLM_MODEL")
        if missing:
            raise LLMConfigurationError(f"Missing LLM configuration: {', '.join(missing)}.")
        if not messages:
            raise ValueError("At least one conversation message is required.")

        payload: dict[str, object] = {
            "model": settings.llm_model,
            "messages": [message.model_dump() for message in messages],
            "stream": False,
        }
        if extra:
            payload.update(extra)
        url = f"{str(settings.llm_base_url).rstrip('/')}/chat/completions"
        try:
            response = await self._http_client.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                json=payload,
                timeout=settings.llm_timeout,
                follow_redirects=False,
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            raise LLMTimeoutError("LLM request timed out.") from None
        except httpx.HTTPStatusError as exc:
            raise LLMProviderError(exc.response.status_code) from None
        except httpx.RequestError:
            raise LLMConnectionError("LLM request failed due to a network error.") from None

        return response


@asynccontextmanager
async def create_llm_client(
    settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
) -> AsyncIterator[ToolCallingLLMClient]:
    """Own a reusable pool, closing it on exit even when an invocation fails."""
    async with httpx.AsyncClient(
        timeout=settings.llm_timeout, follow_redirects=False, transport=transport
    ) as http_client:
        yield OpenAICompatibleLLMClient(settings, http_client)
