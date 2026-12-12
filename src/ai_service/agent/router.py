from fastapi import APIRouter, HTTPException, Request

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
from ai_service.agent.service import chat
from ai_service.agent.tools.shopping_actions import REQUEST_AUTHORIZATION
from ai_service.integrations.llm.exceptions import LLMResponseError

router = APIRouter(tags=["agent"])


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
    try:
        return await chat(payload, request.app.state.shopping_agent)
    except AgentInputError:
        raise HTTPException(status_code=422, detail="Invalid conversation input") from None
    except AgentLLMError as exc:
        # The unchanged orchestrator wraps LLM failures with `from None`, which
        # hides the traceback chain but preserves the typed exception context.
        if isinstance(exc.__cause__ or exc.__context__, LLMResponseError):
            raise HTTPException(
                status_code=502, detail="Invalid shopping assistance response"
            ) from None
        raise HTTPException(status_code=503, detail="Shopping assistance unavailable") from None
    except (AgentTimeoutError, AgentLimitError):
        raise HTTPException(status_code=503, detail="Shopping assistance unavailable") from None
    except (AgentReplyError, AgentCapabilityError):
        raise HTTPException(
            status_code=502, detail="Invalid shopping assistance response"
        ) from None
    except Exception:
        raise HTTPException(status_code=500, detail="Shopping assistance failed") from None
    finally:
        REQUEST_AUTHORIZATION.reset(auth_token)
