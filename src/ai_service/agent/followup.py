"""Untrusted follow-up reference extraction for multi-turn product revalidation (A07)."""

from __future__ import annotations

import re
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict

from ai_service.agent.conversation import ConversationMessage

_CANONICAL_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_NUMBERED_ITEM_RE = re.compile(r"^\s*(\d+)\.\s+(.+)$")
_MARKDOWN_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]+\)")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_FOLLOWUP_CUE_RE = re.compile(
    r"(?i)\b(?:"
    r"mẫu thứ|cái thứ|sản phẩm thứ|mẫu đầu|cái đầu|sản phẩm đầu|"
    r"mẫu cuối|cái cuối|cái trên|mẫu trên|hai mẫu|2 mẫu|hai cái|2 cái|"
    r"mẫu\s*[1-5]|cái\s*[1-5]|số\s*[1-5]|ở trên|vừa nêu|vừa rồi|"
    r"first one|second one|third one|both of them|the two above"
    r")\b"
)


class FollowUpReference(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    index: int
    name: str
    product_id: str | None = None


def _sanitize_name(raw: str) -> str:
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", raw)
    cleaned = cleaned.replace("**", "").replace("`", "")
    cleaned = re.split(
        r"\s[-–:]\s+(?:giá|price|tình trạng|thông số)", cleaned, maxsplit=1, flags=re.I
    )[0]
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -:*")
    if len(cleaned) > 80:
        cleaned = cleaned[:80].rstrip()
    return cleaned or "Sản phẩm"


def extract_history_product_references(
    history: Sequence[ConversationMessage],
) -> list[FollowUpReference]:
    """Extract up to 5 ordered product references from the latest assistant turn only."""
    for message in reversed(history):
        if message.role != "assistant":
            continue
        lines = message.content.splitlines()
        blocks: list[tuple[int, str, list[str]]] = []
        for line in lines:
            match = _NUMBERED_ITEM_RE.match(line)
            if match:
                blocks.append((int(match.group(1)), match.group(2), [line]))
            elif blocks:
                blocks[-1][2].append(line)

        references: list[FollowUpReference] = []
        if blocks:
            for pos, (_ordinal, heading, block_lines) in enumerate(blocks[:5], start=1):
                block_text = "\n".join(block_lines)
                uuid_match = _CANONICAL_UUID_RE.search(block_text)
                references.append(
                    FollowUpReference(
                        index=pos,
                        name=_sanitize_name(heading),
                        product_id=uuid_match.group(0) if uuid_match else None,
                    )
                )
            return references

        # Fallback: standalone canonical UUIDs in the latest assistant message.
        seen: list[str] = []
        for uuid_str in _CANONICAL_UUID_RE.findall(message.content):
            if uuid_str not in seen:
                seen.append(uuid_str)
            if len(seen) == 5:
                break
        if seen:
            return [
                FollowUpReference(index=idx, name=f"Sản phẩm {idx}", product_id=uid)
                for idx, uid in enumerate(seen, start=1)
            ]
    return []


def has_followup_reference_cue(message: str) -> bool:
    return bool(_FOLLOWUP_CUE_RE.search(message))


def format_untrusted_followup_hint(references: Sequence[FollowUpReference]) -> str:
    parts = []
    for ref in references[:5]:
        if ref.product_id:
            parts.append(f"#{ref.index}: {ref.name} (id={ref.product_id})")
        else:
            parts.append(f"#{ref.index}: {ref.name}")
    body = "; ".join(parts)
    if len(body) > 420:
        body = body[:417].rstrip() + "..."
    return (
        "[Tham chiếu hội thoại lượt trước (dữ liệu chưa xác minh ở lượt này; "
        "bắt buộc gọi get_product_details theo id hoặc search_products theo tên để xác minh lại): "
        f"{body}]"
    )
