"""Stateless chat HTTP contracts; session IDs are echoed, not persisted."""

from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ai_service.agent.conversation import ConversationMessage


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    session_id: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
        | None
    ) = None
    history: list[ConversationMessage] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_history(self) -> Self:
        if len(self.history) % 2 or any(
            item.role != ("user" if index % 2 == 0 else "assistant")
            for index, item in enumerate(self.history)
        ):
            raise ValueError("History must contain completed user/assistant pairs")
        return self


class PendingAction(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    action_type: Literal["ADD_TO_CART", "APPLY_VOUCHER", "PLACE_ORDER"]
    requires_confirmation: Literal[True] = True
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    payload: dict[str, Any]


class ChatResponse(BaseModel):
    answer: str
    session_id: str | None = None
    catalog_verified: bool = False
    product_ids: list[str] = Field(default_factory=list, max_length=20)
    recommended_product_ids: list[str] = Field(default_factory=list, max_length=3)
    pending_actions: list[PendingAction] = Field(default_factory=list, max_length=3)
    quick_replies: list[str] = Field(default_factory=list, max_length=4)


class ChatErrorResponse(BaseModel):
    detail: str


class ChatValidationIssue(BaseModel):
    loc: list[str | int]
    type: str
    msg: str


class ChatValidationErrorResponse(BaseModel):
    detail: list[ChatValidationIssue]
