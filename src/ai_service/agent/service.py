"""Map stateless chat input and request-local agent evidence to HTTP DTOs."""

import json
import re
from collections.abc import AsyncIterator, Sequence

from ai_service.agent.conversation import AgentResult, AgentTurn
from ai_service.agent.exceptions import AgentReplyError
from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.schemas import ChatRequest, ChatResponse, PendingAction
from ai_service.agent.tools.schemas import (
    ExpressCheckoutProposalData,
    PendingActionData,
    ProductDetailsData,
    ProductSearchData,
    SetupBundleData,
    ToolResult,
)

MAX_QUICK_REPLIES = 4
MAX_QUICK_REPLY_CHARS = 80
_QUICK_REPLY_LINE_RE = re.compile(
    r"(?:^|(?<=[.?!…])\s+)(?:[-*]\s*)?(?:\*\*)?"
    r"(?:gợi ý chọn nhanh|lựa chọn nhanh)(?:\*\*)?\s*:\s*(.+)$"
    r"|(?:^|\s+)\[\[?\s*QUICK_REPLIES\s*:\s*(.+?)\s*\]?\]$",
    re.IGNORECASE,
)


def extract_quick_replies(answer: str) -> list[str]:
    """Extract up to 4 concise quick-reply options from the trailing suggestion line."""
    for raw_line in reversed(answer.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        match = _QUICK_REPLY_LINE_RE.search(line)
        if not match:
            break
        payload = match.group(1) or match.group(2) or ""
        options: list[str] = []
        seen: set[str] = set()
        for part in payload.split("|"):
            cleaned = part.strip().strip("[]").strip("\"'“”").strip()
            if cleaned.startswith("**") and cleaned.endswith("**") and len(cleaned) > 4:
                cleaned = cleaned[2:-2].strip()
            if not cleaned or len(cleaned) > MAX_QUICK_REPLY_CHARS:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                options.append(cleaned)
            if len(options) >= MAX_QUICK_REPLIES:
                break
        return options
    return []


def _answer_mentions_product(answer_lower: str, product_id: str, name: str) -> bool:
    if product_id.lower() in answer_lower:
        return True
    cleaned = name.strip().lower()
    if not cleaned:
        return False
    if cleaned in answer_lower:
        return True
    if len(cleaned) >= 24 and cleaned[:24] in answer_lower:
        return True
    return False


def select_recommended_product_ids(
    answer: str, evidence: Sequence[ToolResult], *, limit: int = 3
) -> list[str]:
    """Select up to `limit` unique validated Backend product IDs in priority order."""
    candidates: dict[str, tuple[bool, str, int]] = {}
    order = 0
    for item in evidence:
        if item.source != "backend" or item.status != "ok":
            continue
        if item.name == "search_products" and isinstance(item.data, ProductSearchData):
            products = item.data.products
            is_detail = False
        elif item.name == "get_product_details" and isinstance(item.data, ProductDetailsData):
            products = [item.data.product]
            is_detail = True
        elif item.name == "plan_setup_bundle" and isinstance(item.data, SetupBundleData):
            products = item.data.items
            is_detail = True
        else:
            continue
        for product in products:
            existing = candidates.get(product.product_id)
            if existing is None:
                candidates[product.product_id] = (is_detail, product.name, order)
                order += 1
            elif is_detail and not existing[0]:
                candidates[product.product_id] = (True, product.name or existing[1], existing[2])

    answer_lower = answer.lower()

    def rank(item: tuple[str, tuple[bool, str, int]]) -> tuple[int, int]:
        product_id, (is_detail, name, first_order) = item
        mentioned = _answer_mentions_product(answer_lower, product_id, name)
        if is_detail and mentioned:
            tier = 0
        elif is_detail:
            tier = 1
        elif mentioned:
            tier = 2
        else:
            tier = 3
        return (tier, first_order)

    ordered = [
        (product_id, meta)
        for product_id, meta in sorted(candidates.items(), key=rank)
        if rank((product_id, meta))[0] < 3
    ]
    return [product_id for product_id, _ in ordered[:limit]]


def build_chat_response(result: AgentResult) -> ChatResponse:
    if not result.answer.strip():
        raise AgentReplyError("The agent returned an empty answer.")
    product_ids: dict[str, None] = {}
    for evidence in result.catalog_evidence:
        if evidence.source != "backend" or evidence.status != "ok":
            continue
        if evidence.name == "search_products" and isinstance(evidence.data, ProductSearchData):
            products = evidence.data.products
        elif evidence.name == "get_product_details" and isinstance(
            evidence.data, ProductDetailsData
        ):
            products = [evidence.data.product]
        elif evidence.name == "plan_setup_bundle" and isinstance(evidence.data, SetupBundleData):
            products = evidence.data.items
        else:
            continue
        for product in products:
            product_ids[product.product_id] = None
    pending_actions: list[PendingAction] = []
    for evidence in result.catalog_evidence:
        if evidence.status != "ok":
            continue
        raw_actions: Sequence[PendingActionData] = ()
        if isinstance(evidence.data, PendingActionData):
            raw_actions = (evidence.data,)
        elif isinstance(evidence.data, ExpressCheckoutProposalData):
            raw_actions = evidence.data.actions
        for action in raw_actions:
            if len(pending_actions) >= 3:
                break
            pending_actions.append(
                PendingAction(
                    action_type=action.action_type,
                    requires_confirmation=True,
                    summary=action.summary,
                    payload=action.payload,
                )
            )
    recommended = select_recommended_product_ids(result.answer, result.catalog_evidence)
    ordered_product_ids = list(dict.fromkeys([*recommended, *product_ids]))
    quick_replies = extract_quick_replies(result.answer)
    if not quick_replies and not result.catalog_verified and "?" in result.answer:
        quick_replies = [
            "Laptop học tập / lập trình",
            "Tai nghe chống ồn",
            "Phụ kiện & sạc nhanh",
        ]
    return ChatResponse(
        answer=result.answer,
        session_id=result.session_id,
        catalog_verified=result.catalog_verified,
        product_ids=ordered_product_ids,
        recommended_product_ids=recommended,
        pending_actions=pending_actions,
        quick_replies=quick_replies,
    )


def recent_user_messages(request: ChatRequest) -> tuple[str, ...]:
    """Newest-first customer-authored text: this message, then the previous user turn."""
    previous = [item.content for item in request.history if item.role == "user"][-1:]
    return (request.message, *previous)


async def chat(request: ChatRequest, agent: ShoppingAgent) -> ChatResponse:
    result = await agent.respond(
        AgentTurn(
            message=request.message,
            session_id=request.session_id,
            history=tuple(request.history),
            images=tuple(request.images),
        )
    )
    return build_chat_response(result)


async def stream_chat_events(request: ChatRequest, agent: ShoppingAgent) -> AsyncIterator[str]:
    """Yield RFC 8895 SSE frames (`delta` chunks followed by a final `done` ChatResponse)."""
    turn = AgentTurn(
        message=request.message,
        session_id=request.session_id,
        history=tuple(request.history),
        images=tuple(request.images),
    )
    async for item in agent.respond_stream(turn):
        if isinstance(item, str):
            if item:
                payload = json.dumps({"delta": item}, ensure_ascii=False)
                yield f"event: delta\ndata: {payload}\n\n"
        else:
            response = build_chat_response(item)
            yield f"event: done\ndata: {response.model_dump_json()}\n\n"
