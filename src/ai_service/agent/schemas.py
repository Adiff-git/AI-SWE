"""Stateless chat HTTP contracts; session IDs are echoed, not persisted."""

import re
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from ai_service.agent.conversation import ConversationMessage

_DATA_IMAGE_RE = re.compile(r"^data:image/(?:jpeg|jpg|png|webp);base64,[A-Za-z0-9+/=]+$")
_HTTPS_IMAGE_RE = re.compile(r"^https://[^\s\x00-\x1f\x7f]+$")
MAX_IMAGE_DATA_URL_CHARS = 2_800_000
MAX_IMAGE_HTTPS_URL_CHARS = 2048


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    session_id: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
        | None
    ) = None
    history: list[ConversationMessage] = Field(default_factory=list, max_length=20)
    images: list[str] = Field(default_factory=list, max_length=2)

    @field_validator("images")
    @classmethod
    def validate_images(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in value:
            item = raw.strip()
            if _DATA_IMAGE_RE.match(item):
                if len(item) > MAX_IMAGE_DATA_URL_CHARS:
                    raise ValueError("Image data URL exceeds maximum size")
                cleaned.append(item)
            elif _HTTPS_IMAGE_RE.match(item):
                if len(item) > MAX_IMAGE_HTTPS_URL_CHARS:
                    raise ValueError("Image URL exceeds maximum length")
                cleaned.append(item)
            else:
                raise ValueError(
                    "Each image must be a base64 data:image/(jpeg|png|webp) URL or https:// URL"
                )
        return cleaned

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
