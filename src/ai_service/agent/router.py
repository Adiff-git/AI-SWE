from fastapi import APIRouter, HTTPException, Request

from ai_service.agent.exceptions import (
    AgentCapabilityError,
    AgentInputError,
    AgentLimitError,
    AgentLLMError,
    AgentReplyError,
    AgentTimeoutError,
)
from ai_service.agent.schemas import ChatRequest, ChatResponse
from ai_service.agent.service import chat

router = APIRouter(tags=["agent"])


@router.post("/chat", response_model=ChatResponse)
async def chat_message(payload: ChatRequest, request: Request) -> ChatResponse:
    """Complete one turn using the application-owned shopping agent."""
    try:
        return await chat(payload, request.app.state.shopping_agent)
    except AgentInputError:
        raise HTTPException(status_code=422, detail="Invalid conversation input") from None
    except (AgentTimeoutError, AgentLimitError, AgentLLMError):
        raise HTTPException(status_code=503, detail="Shopping assistance unavailable") from None
    except (AgentReplyError, AgentCapabilityError):
        raise HTTPException(
            status_code=502, detail="Invalid shopping assistance response"
        ) from None
