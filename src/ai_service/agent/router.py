import json
import logging
from collections.abc import AsyncIterator

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from ai_service.agent.exceptions import (
    AgentCapabilityError,
    AgentInputError,
    AgentLimitError,
    AgentLLMError,
    AgentReplyError,
    AgentTimeoutError,
)
from ai_service.agent.schemas import (
    ChatErrorResponse,
    ChatRequest,
    ChatResponse,
    ChatValidationErrorResponse,
)
from ai_service.agent.service import chat, recent_user_messages, stream_chat_events
from ai_service.agent.tools.shopping_actions import REQUEST_AUTHORIZATION, REQUEST_USER_MESSAGES
from ai_service.integrations.llm.exceptions import LLMResponseError

logger = logging.getLogger(__name__)
router = APIRouter(tags=["agent"])


def _map_agent_exception(exc: Exception) -> HTTPException:
    cause = exc.__cause__ or exc.__context__
    logger.warning(
        "agent failure: %s: %s (cause=%s)",
        type(exc).__name__,
        str(exc)[:120],
        type(cause).__name__ if cause else None,
    )
    if isinstance(exc, AgentInputError):
        return HTTPException(status_code=422, detail="Invalid conversation input")
    if isinstance(exc, AgentLLMError):
        if isinstance(exc.__cause__ or exc.__context__, LLMResponseError):
            return HTTPException(status_code=502, detail="Invalid shopping assistance response")
        return HTTPException(status_code=503, detail="Shopping assistance unavailable")
    if isinstance(exc, (AgentTimeoutError, AgentLimitError)):
        return HTTPException(status_code=503, detail="Shopping assistance unavailable")
    if isinstance(exc, (AgentReplyError, AgentCapabilityError)):
        return HTTPException(status_code=502, detail="Invalid shopping assistance response")
    return HTTPException(status_code=500, detail="Shopping assistance failed")


@router.post(
    "/chat",
    response_model=ChatResponse,
    responses={
        422: {"model": ChatErrorResponse | ChatValidationErrorResponse},
        502: {"model": ChatErrorResponse},
        503: {"model": ChatErrorResponse},
        500: {"model": ChatErrorResponse},
    },
)
@router.post(
    "/assistant/chat",
    response_model=ChatResponse,
    include_in_schema=False,
    responses={
        422: {"model": ChatErrorResponse | ChatValidationErrorResponse},
        502: {"model": ChatErrorResponse},
        503: {"model": ChatErrorResponse},
        500: {"model": ChatErrorResponse},
    },
)
async def chat_message(payload: ChatRequest, request: Request) -> ChatResponse:
    """Complete one turn using the application-owned shopping agent."""
    auth_token = REQUEST_AUTHORIZATION.set(request.headers.get("Authorization"))
    msg_token = REQUEST_USER_MESSAGES.set(recent_user_messages(payload))
    try:
        return await chat(payload, request.app.state.shopping_agent)
    except Exception as exc:
        raise _map_agent_exception(exc) from None
    finally:
        REQUEST_USER_MESSAGES.reset(msg_token)
        REQUEST_AUTHORIZATION.reset(auth_token)


@router.post("/chat/stream", include_in_schema=False)
@router.post("/assistant/chat/stream", include_in_schema=False)
async def chat_message_stream(payload: ChatRequest, request: Request) -> StreamingResponse:
    """Stream SSE `delta` chunks followed by a final `done` ChatResponse event."""
    auth_header = request.headers.get("Authorization")
    agent = request.app.state.shopping_agent
    raw_stream = stream_chat_events(payload, agent)

    user_messages = recent_user_messages(payload)
    init_token = REQUEST_AUTHORIZATION.set(auth_header)
    init_msg_token = REQUEST_USER_MESSAGES.set(user_messages)
    try:
        first_frame = await anext(raw_stream)
    except StopAsyncIteration:
        await raw_stream.aclose()
        raise HTTPException(
            status_code=502, detail="Invalid shopping assistance response"
        ) from None
    except Exception as exc:
        await raw_stream.aclose()
        raise _map_agent_exception(exc) from None
    finally:
        REQUEST_USER_MESSAGES.reset(init_msg_token)
        REQUEST_AUTHORIZATION.reset(init_token)

    async def event_generator() -> AsyncIterator[str]:
        yield first_frame
        stream_token = REQUEST_AUTHORIZATION.set(auth_header)
        stream_msg_token = REQUEST_USER_MESSAGES.set(user_messages)
        try:
            async for frame in raw_stream:
                yield frame
        except Exception as exc:
            mapped = _map_agent_exception(exc)
            err_payload = json.dumps({"detail": mapped.detail}, ensure_ascii=False)
            yield f"event: error\ndata: {err_payload}\n\n"
        finally:
            REQUEST_USER_MESSAGES.reset(stream_msg_token)
            REQUEST_AUTHORIZATION.reset(stream_token)
            await raw_stream.aclose()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
