"""Bounded text/tool turns with caller-owned history and read-only tool evidence."""

import asyncio
import json
import logging
import math
import re
from collections.abc import AsyncIterator
from typing import cast

from pydantic import ValidationError

from ai_service.agent.conversation import (
    CATALOG_NOTICE,
    PARTIAL_CATALOG_NOTICE,
    VERIFIED_CATALOG_NOTICE,
    AgentResult,
    AgentTurn,
)
from ai_service.agent.exceptions import (
    AgentCapabilityError,
    AgentInputError,
    AgentLimitError,
    AgentLLMError,
    AgentReplyError,
    AgentTimeoutError,
)
from ai_service.agent.followup import (
    extract_history_product_references,
    format_untrusted_followup_hint,
    has_followup_reference_cue,
)
from ai_service.agent.prompts import build_messages
from ai_service.agent.tools import ToolRegistry
from ai_service.agent.tools.schemas import (
    ExpressCheckoutProposalData,
    PendingActionData,
    ToolResult,
)
from ai_service.integrations.llm import (
    AssistantMessage,
    LLMClient,
    LLMError,
    LLMMessage,
    LLMResponse,
    StreamingToolCallingLLMClient,
    ToolCallingLLMClient,
    ToolConversationMessage,
    ToolLLMResponse,
    ToolResultMessage,
)

MAX_INPUT_CHARS = 48_000
MAX_TOOL_CONTEXT_CHARS = 120_000
MAX_REPLY_CHARS = 8_000
logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 7
MAX_TOOL_CALLS = 16
MAX_CALLS_PER_REPLY = 5

# "Bấm Xác nhận" in an answer promises a confirmation card; only propose_* tools create one.
_CONFIRM_CUE_RE = re.compile(
    r"(?:bấm|nhấn|chọn|click)\s+(?:vào\s+)?(?:nút\s+)?[\"'“]?(?:xác nhận|đặt hàng)"
    r"|(?:vui lòng|hãy|bạn|giúp mình)\s+xác nhận"
    r"|tiến hành đặt",
    re.IGNORECASE,
)
ACTION_CARD_RETRY_HINT = (
    "[Kiểm tra hệ thống] Câu trả lời vừa rồi bảo khách bấm xác nhận nhưng lượt này CHƯA tạo thẻ "
    "hành động nào nên khách không có gì để bấm. Gọi ngay tool propose_* phù hợp (ví dụ "
    "propose_place_order với đầy đủ thông tin mới nhất khách đã chọn, kể cả khi khách vừa đổi "
    "địa chỉ/thanh toán/điểm/voucher) rồi mới trả lời. Nếu còn thiếu thông tin thì hỏi khách và "
    "không nhắc bấm xác nhận."
)


def _promises_missing_card(content: str | None, evidence: list[ToolResult]) -> bool:
    """True when the answer tells the customer to confirm but no proposal card exists."""
    if not content or not _CONFIRM_CUE_RE.search(content):
        return False
    return not any(
        item.status == "ok"
        and isinstance(item.data, PendingActionData | ExpressCheckoutProposalData)
        for item in evidence
    )


def _message_text_len(message: LLMMessage) -> int:
    if isinstance(message.content, str):
        return len(message.content)
    return sum(len(part.text) for part in message.content if part.type == "text")


def _context_budget_dump(message: ToolConversationMessage) -> dict[str, object]:
    dumped = message.model_dump()
    content = dumped.get("content")
    if isinstance(content, list):
        dumped["content"] = [
            part
            if part.get("type") != "image_url"
            else {"type": "image_url", "image_url": {"url": "<image>", "detail": "low"}}
            for part in content
        ]
    return dumped


def _append_followup_hint(message: LLMMessage, hint: str) -> LLMMessage:
    if isinstance(message.content, str):
        return LLMMessage(role="user", content=f"{message.content}\n\n{hint}")
    updated_parts = list(message.content)
    if updated_parts and updated_parts[0].type == "text":
        first = updated_parts[0]
        updated_parts[0] = first.model_copy(update={"text": f"{first.text}\n\n{hint}"})
    return LLMMessage(role="user", content=updated_parts)


class ShoppingAgent:
    """One text request, or at most two tool rounds followed by a final text turn."""

    def __init__(
        self, llm: LLMClient, *, tools: ToolRegistry | None = None, timeout: float = 30
    ) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Agent timeout must be positive and finite.")
        if tools is not None and tools.names() and not isinstance(llm, ToolCallingLLMClient):
            raise AgentCapabilityError("The injected LLM does not support tool calling.")
        self._llm = llm
        self._tools = tools
        self._timeout = timeout

    async def respond(self, turn: AgentTurn) -> AgentResult:
        with_tools = self._tools is not None and bool(self._tools.names())
        messages = build_messages(turn, with_tools=with_tools)
        if sum(_message_text_len(message) for message in messages) > MAX_INPUT_CHARS:
            raise AgentInputError("Conversation exceeds the input character budget.")

        try:
            async with asyncio.timeout(self._timeout):
                if with_tools:
                    return await self._respond_with_tools(turn, list(messages))
                reply = await self._llm.complete(messages)
        except TimeoutError:
            raise AgentTimeoutError("Agent turn exceeded its deadline.") from None
        except LLMError:
            raise AgentLLMError("The LLM could not complete this agent turn.") from None

        # Validate even injected implementations that bypass SWE-65's HTTP adapter.
        reply_message = getattr(reply, "message", None)
        if not isinstance(reply, LLMResponse) or not isinstance(reply_message, AssistantMessage):
            raise AgentReplyError("The LLM returned an invalid assistant reply.")
        try:
            validated = LLMResponse.model_validate(
                {
                    "message": {
                        "role": getattr(reply_message, "role", None),
                        "content": getattr(reply_message, "content", None),
                    },
                    "model": getattr(reply, "model", None),
                    "finish_reason": getattr(reply, "finish_reason", None),
                }
            )
        except ValidationError:
            raise AgentReplyError("The LLM returned an invalid assistant reply.") from None

        if validated.finish_reason in ("tool_calls", "function_call"):
            raise AgentCapabilityError("The LLM requested unsupported tool execution.")
        if validated.finish_reason not in (None, "stop"):
            raise AgentReplyError("The LLM did not finish a complete text answer.")
        if len(validated.message.content) > MAX_REPLY_CHARS:
            raise AgentReplyError("The LLM reply exceeds the output character budget.")

        return AgentResult(
            answer=f"{CATALOG_NOTICE}\n\n{validated.message.content}",
            session_id=turn.session_id,
        )

    async def _respond_with_tools(
        self, turn: AgentTurn, messages: list[ToolConversationMessage]
    ) -> AgentResult:
        registry = cast(ToolRegistry, self._tools)
        llm = cast(ToolCallingLLMClient, self._llm)
        definitions = registry.definitions()
        if turn.history and has_followup_reference_cue(turn.message):
            refs = extract_history_product_references(turn.history)
            if refs:
                hint = format_untrusted_followup_hint(refs)
                candidate_messages = [
                    *messages[:-1],
                    _append_followup_hint(cast(LLMMessage, messages[-1]), hint),
                ]
                candidate_context = {
                    "messages": [_context_budget_dump(message) for message in candidate_messages],
                    "tools": [definition.model_dump() for definition in definitions],
                }
                if len(json.dumps(candidate_context, ensure_ascii=False)) <= MAX_TOOL_CONTEXT_CHARS:
                    messages = candidate_messages
        seen_ids: set[str] = set()
        evidence: list[ToolResult] = []
        card_retry_used = False
        for round_index in range(MAX_TOOL_ROUNDS + 1):
            # Count structured IDs, arguments and schemas as well as text in tool mode.
            context = {
                "messages": [_context_budget_dump(message) for message in messages],
                "tools": [definition.model_dump() for definition in definitions],
            }
            if len(json.dumps(context, ensure_ascii=False)) > MAX_TOOL_CONTEXT_CHARS:
                raise AgentLimitError("Tool conversation exceeds the context budget.")
            final = round_index == MAX_TOOL_ROUNDS or len(seen_ids) >= MAX_TOOL_CALLS
            reply = await llm.complete_with_tools(
                messages, definitions, tool_choice="none" if final else "auto"
            )
            if not isinstance(reply, ToolLLMResponse):
                raise AgentReplyError("The LLM returned an invalid tool reply.")
            try:
                validated = ToolLLMResponse.model_validate(reply.model_dump(warnings=False))
            except ValueError:
                raise AgentReplyError("The LLM returned an invalid tool reply.") from None
            calls = validated.message.tool_calls
            if not calls:
                if validated.finish_reason not in (None, "stop"):
                    raise AgentReplyError("The LLM did not finish a complete text answer.")
                if (
                    not final
                    and not card_retry_used
                    and _promises_missing_card(validated.message.content, evidence)
                ):
                    card_retry_used = True
                    logger.info("answer promised a confirmation card without one; retrying")
                    # Plain assistant text: an empty tool_calls list is rejected by providers.
                    messages.append(
                        LLMMessage(role="assistant", content=validated.message.content or "")
                    )
                    messages.append(LLMMessage(role="system", content=ACTION_CARD_RETRY_HINT))
                    continue
                verified = bool(evidence) and all(
                    item.source == "backend" and item.status in ("ok", "not_found")
                    for item in evidence
                )
                has_backend = any(
                    item.source == "backend" and item.status in ("ok", "not_found")
                    for item in evidence
                )
                notice = (
                    VERIFIED_CATALOG_NOTICE
                    if verified
                    else PARTIAL_CATALOG_NOTICE
                    if has_backend
                    else CATALOG_NOTICE
                )
                return AgentResult(
                    answer=f"{notice}\n\n{validated.message.content}",
                    session_id=turn.session_id,
                    catalog_verified=verified,
                    catalog_evidence=tuple(evidence),
                )
            if validated.finish_reason != "tool_calls":
                raise AgentReplyError("The LLM returned inconsistent tool calls.")
            if final or len(calls) > MAX_CALLS_PER_REPLY:
                raise AgentLimitError("The LLM exceeded the tool call budget.")
            if len(seen_ids) + len(calls) > MAX_TOOL_CALLS:
                if not evidence:
                    raise AgentLimitError("The LLM exceeded the tool call budget.")
                # Gracefully synthesize a final answer from gathered evidence
                # instead of failing with 503.
                final_reply = await llm.complete_with_tools(
                    messages, definitions, tool_choice="none"
                )
                if not isinstance(final_reply, ToolLLMResponse):
                    raise AgentReplyError("The LLM returned an invalid tool reply.")
                try:
                    validated_final = ToolLLMResponse.model_validate(
                        final_reply.model_dump(warnings=False)
                    )
                except ValueError:
                    raise AgentReplyError("The LLM returned an invalid tool reply.") from None
                if validated_final.message.tool_calls:
                    raise AgentLimitError("The LLM exceeded the tool call budget.")
                if validated_final.finish_reason not in (None, "stop"):
                    raise AgentReplyError("The LLM did not finish a complete text answer.")
                verified = bool(evidence) and all(
                    item.source == "backend" and item.status in ("ok", "not_found")
                    for item in evidence
                )
                has_backend = any(
                    item.source == "backend" and item.status in ("ok", "not_found")
                    for item in evidence
                )
                notice = (
                    VERIFIED_CATALOG_NOTICE
                    if verified
                    else PARTIAL_CATALOG_NOTICE
                    if has_backend
                    else CATALOG_NOTICE
                )
                return AgentResult(
                    answer=f"{notice}\n\n{validated_final.message.content}",
                    session_id=turn.session_id,
                    catalog_verified=verified,
                    catalog_evidence=tuple(evidence),
                )
            if any(call.id in seen_ids for call in calls):
                raise AgentReplyError("The LLM repeated a tool call ID.")
            seen_ids.update(call.id for call in calls)
            messages.append(validated.message)
            for call in calls:
                result = await registry.execute(call)
                logger.info(
                    "tool %s -> %s%s",
                    result.name,
                    result.status,
                    f" ({result.error_code})" if result.error_code else "",
                )
                evidence.append(result)
                messages.append(
                    ToolResultMessage(tool_call_id=call.id, content=result.model_dump_json())
                )
        raise AgentLimitError("The LLM exceeded the tool round budget.")

    async def respond_stream(self, turn: AgentTurn) -> AsyncIterator[str | AgentResult]:
        """Yield progressive text deltas followed by the final validated AgentResult."""
        if type(self).respond is not ShoppingAgent.respond or not isinstance(
            self._llm, StreamingToolCallingLLMClient
        ):
            result = await self.respond(turn)
            yield result.answer
            yield result
            return

        with_tools = self._tools is not None and bool(self._tools.names())
        messages = build_messages(turn, with_tools=with_tools)
        if sum(_message_text_len(message) for message in messages) > MAX_INPUT_CHARS:
            raise AgentInputError("Conversation exceeds the input character budget.")

        try:
            async with asyncio.timeout(self._timeout):
                if with_tools:
                    async for item in self._respond_with_tools_stream(turn, list(messages)):
                        yield item
                    return

                emitted_notice = False
                validated_reply: LLMResponse | None = None
                async for item in self._llm.stream_complete(messages):
                    if isinstance(item, str):
                        if not emitted_notice:
                            emitted_notice = True
                            yield f"{CATALOG_NOTICE}\n\n"
                        yield item
                    else:
                        validated_reply = item
        except TimeoutError:
            raise AgentTimeoutError("Agent turn exceeded its deadline.") from None
        except LLMError:
            raise AgentLLMError("The LLM could not complete this agent turn.") from None

        if validated_reply is None:
            raise AgentReplyError("The LLM returned an invalid assistant reply.")
        if validated_reply.finish_reason in ("tool_calls", "function_call"):
            raise AgentCapabilityError("The LLM requested unsupported tool execution.")
        if validated_reply.finish_reason not in (None, "stop"):
            raise AgentReplyError("The LLM did not finish a complete text answer.")
        if len(validated_reply.message.content) > MAX_REPLY_CHARS:
            raise AgentReplyError("The LLM reply exceeds the output character budget.")

        yield AgentResult(
            answer=f"{CATALOG_NOTICE}\n\n{validated_reply.message.content}",
            session_id=turn.session_id,
        )

    async def _respond_with_tools_stream(
        self, turn: AgentTurn, messages: list[ToolConversationMessage]
    ) -> AsyncIterator[str | AgentResult]:
        registry = cast(ToolRegistry, self._tools)
        llm = cast(StreamingToolCallingLLMClient, self._llm)
        definitions = registry.definitions()
        if turn.history and has_followup_reference_cue(turn.message):
            refs = extract_history_product_references(turn.history)
            if refs:
                hint = format_untrusted_followup_hint(refs)
                candidate_messages = [
                    *messages[:-1],
                    _append_followup_hint(cast(LLMMessage, messages[-1]), hint),
                ]
                candidate_context = {
                    "messages": [_context_budget_dump(message) for message in candidate_messages],
                    "tools": [definition.model_dump() for definition in definitions],
                }
                if len(json.dumps(candidate_context, ensure_ascii=False)) <= MAX_TOOL_CONTEXT_CHARS:
                    messages = candidate_messages

        seen_ids: set[str] = set()
        evidence: list[ToolResult] = []
        card_retry_used = False
        for round_index in range(MAX_TOOL_ROUNDS + 1):
            context = {
                "messages": [_context_budget_dump(message) for message in messages],
                "tools": [definition.model_dump() for definition in definitions],
            }
            if len(json.dumps(context, ensure_ascii=False)) > MAX_TOOL_CONTEXT_CHARS:
                raise AgentLimitError("Tool conversation exceeds the context budget.")
            final = round_index == MAX_TOOL_ROUNDS

            verified = bool(evidence) and all(
                item.source == "backend" and item.status in ("ok", "not_found") for item in evidence
            )
            has_backend = any(
                item.source == "backend" and item.status in ("ok", "not_found") for item in evidence
            )
            notice = (
                VERIFIED_CATALOG_NOTICE
                if verified
                else PARTIAL_CATALOG_NOTICE
                if has_backend
                else CATALOG_NOTICE
            )

            emitted_notice = False
            validated: ToolLLMResponse | None = None
            async for item in llm.stream_with_tools(
                messages, definitions, tool_choice="none" if final else "auto"
            ):
                if isinstance(item, str):
                    if not emitted_notice:
                        emitted_notice = True
                        yield f"{notice}\n\n"
                    yield item
                else:
                    validated = item

            if validated is None:
                raise AgentReplyError("The LLM returned an invalid tool reply.")
            calls = validated.message.tool_calls
            if not calls:
                if validated.finish_reason not in (None, "stop"):
                    raise AgentReplyError("The LLM did not finish a complete text answer.")
                if (
                    not final
                    and not card_retry_used
                    and _promises_missing_card(validated.message.content, evidence)
                ):
                    # The streamed draft is superseded by the final `done` answer.
                    card_retry_used = True
                    logger.info("answer promised a confirmation card without one; retrying")
                    # Plain assistant text: an empty tool_calls list is rejected by providers.
                    messages.append(
                        LLMMessage(role="assistant", content=validated.message.content or "")
                    )
                    messages.append(LLMMessage(role="system", content=ACTION_CARD_RETRY_HINT))
                    yield "\n\n"
                    continue
                content = validated.message.content or ""
                yield AgentResult(
                    answer=f"{notice}\n\n{content}",
                    session_id=turn.session_id,
                    catalog_verified=verified,
                    catalog_evidence=tuple(evidence),
                )
                return
            if validated.finish_reason != "tool_calls":
                raise AgentReplyError("The LLM returned inconsistent tool calls.")
            if final or len(calls) > MAX_CALLS_PER_REPLY:
                raise AgentLimitError("The LLM exceeded the tool call budget.")
            if len(seen_ids) + len(calls) > MAX_TOOL_CALLS:
                if not evidence:
                    raise AgentLimitError("The LLM exceeded the tool call budget.")
                # Gracefully synthesize a final answer from gathered evidence
                # instead of failing with 503.
                final_reply = await llm.complete_with_tools(
                    messages, definitions, tool_choice="none"
                )
                if not isinstance(final_reply, ToolLLMResponse):
                    raise AgentReplyError("The LLM returned an invalid tool reply.")
                try:
                    validated_final = ToolLLMResponse.model_validate(
                        final_reply.model_dump(warnings=False)
                    )
                except ValueError:
                    raise AgentReplyError("The LLM returned an invalid tool reply.") from None
                if validated_final.message.tool_calls:
                    raise AgentLimitError("The LLM exceeded the tool call budget.")
                if validated_final.finish_reason not in (None, "stop"):
                    raise AgentReplyError("The LLM did not finish a complete text answer.")
                verified = bool(evidence) and all(
                    item.source == "backend" and item.status in ("ok", "not_found")
                    for item in evidence
                )
                has_backend = any(
                    item.source == "backend" and item.status in ("ok", "not_found")
                    for item in evidence
                )
                notice = (
                    VERIFIED_CATALOG_NOTICE
                    if verified
                    else PARTIAL_CATALOG_NOTICE
                    if has_backend
                    else CATALOG_NOTICE
                )
                final_answer = f"{notice}\n\n{validated_final.message.content}"
                yield final_answer
                yield AgentResult(
                    answer=final_answer,
                    session_id=turn.session_id,
                    catalog_verified=verified,
                    catalog_evidence=tuple(evidence),
                )
                return
            if any(call.id in seen_ids for call in calls):
                raise AgentReplyError("The LLM repeated a tool call ID.")
            seen_ids.update(call.id for call in calls)
            messages.append(validated.message)
            for call in calls:
                result = await registry.execute(call)
                logger.info(
                    "tool %s -> %s%s",
                    result.name,
                    result.status,
                    f" ({result.error_code})" if result.error_code else "",
                )
                evidence.append(result)
                messages.append(
                    ToolResultMessage(tool_call_id=call.id, content=result.model_dump_json())
                )
        raise AgentLimitError("The LLM exceeded the tool round budget.")
