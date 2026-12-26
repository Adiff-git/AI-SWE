"""Map stateless chat input and request-local agent evidence to HTTP DTOs."""

import json
import re
import unicodedata
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal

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


_NAME_TOKEN_RE = re.compile(r"[0-9a-zà-ỹđ]+(?:-[0-9a-zà-ỹđ]+)*")
# Words too generic to tell two catalog products apart.
_GENERIC_NAME_TOKENS = frozenset(
    {
        "laptop",
        "notebook",
        "computer",
        "inch",
        "with",
        "for",
        "the",
        "and",
        "new",
        "newest",
        "gaming",
        "wireless",
        "display",
        "hd",
        "fhd",
        "ips",
        "gen",
        "intel",
        "core",
        "ram",
        "ssd",
        "gb",
        "tb",
        "processor",
        "touch",
        "screen",
        "full",
        "pc",
        "edition",
        "version",
        "model",
        "series",
        "pro",
        "plus",
        "mini",
        "max",
    }
)


def _name_tokens(text: str) -> list[str]:
    return [
        token
        for token in _NAME_TOKEN_RE.findall(text.lower())
        if token not in _GENERIC_NAME_TOKENS and not token.isdigit() and len(token) >= 2
    ]


def _mention_score(
    answer_lower: str, answer_tokens: frozenset[str], product_id: str, name: str
) -> int:
    """How strongly the answer names this product: 100 for an exact id/name, else the number of
    its first distinctive name tokens found (brand + model, e.g. "HP Pavilion i5" for a long
    catalog title). Below 2 means not mentioned."""
    if product_id.lower() in answer_lower:
        return 100
    cleaned = name.strip().lower()
    if not cleaned:
        return 0
    if cleaned in answer_lower or (len(cleaned) >= 24 and cleaned[:24] in answer_lower):
        return 100
    head = _name_tokens(cleaned)[:4]
    if not head or head[0] not in answer_tokens:
        return 0
    return sum(1 for token in head if token in answer_tokens)


def _answer_mentions_product(answer_lower: str, product_id: str, name: str) -> bool:
    tokens = frozenset(_name_tokens(answer_lower))
    return _mention_score(answer_lower, tokens, product_id, name) >= 2


def select_recommended_product_ids(
    answer: str, evidence: Sequence[ToolResult], *, limit: int = 3
) -> list[str]:
    """Select up to `limit` unique validated Backend product IDs in priority order.

    Products the answer actually names come first (strongest match first); when the answer names
    at least one product, unnamed ones are left out so the cards match the text.
    """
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
    answer_tokens = frozenset(_name_tokens(answer_lower))
    scored = {
        product_id: _mention_score(answer_lower, answer_tokens, product_id, name)
        for product_id, (_, name, _) in candidates.items()
    }
    mentioned = [product_id for product_id, score in scored.items() if score >= 2]
    if mentioned:

        def position(product_id: str) -> int:
            name = candidates[product_id][1].lower()
            head = _name_tokens(name)[:2]
            spots = [answer_lower.find(token) for token in (product_id.lower(), name, *head)]
            found = [spot for spot in spots if spot >= 0]
            return min(found) if found else len(answer_lower)

        mentioned.sort(
            key=lambda pid: (
                scored[pid] < 100,  # exact name/id first; token matches then by position
                position(pid),
                -scored[pid],
                not candidates[pid][0],
                candidates[pid][2],
            )
        )
        # One card per named brand first, so "HP vs Acer" never shows three HP cards.
        firsts: list[str] = []
        rest: list[str] = []
        brands: set[str] = set()
        for pid in mentioned:
            tokens = _name_tokens(candidates[pid][1].lower())
            brand = tokens[0] if tokens else pid
            (rest if brand in brands else firsts).append(pid)
            brands.add(brand)
        return [*firsts, *rest][:limit]
    inspected = sorted(
        (pid for pid, (is_detail, _, _) in candidates.items() if is_detail),
        key=lambda pid: candidates[pid][2],
    )
    return inspected[:limit]


_VND_AMOUNT_RE = re.compile(
    r"(\d{1,3}(?:[.,]\d{3})+|\d+)\s*(?:₫|đ\b|vnd\b|vnđ\b|đồng\b)", re.IGNORECASE
)
_SCALED_AMOUNT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(triệu|tr\b|nghìn|ngàn|k\b)", re.IGNORECASE)
_MIN_PRICE_VND = 10_000
_PRICE_TOLERANCE = Decimal("0.02")
UNVERIFIED_PRICE_NOTICE = (
    "⚠️ Lưu ý: một số mức giá trong câu trả lời chưa khớp dữ liệu cửa hàng ({amounts}). "
    "Vui lòng xem giá chính xác trên thẻ sản phẩm hoặc trang chi tiết."
)


def extract_vnd_amounts(text: str) -> list[Decimal]:
    """Money amounts written in Vietnamese prose ("10.000.000 ₫", "13 triệu", "500k")."""
    amounts: list[Decimal] = []
    for match in _VND_AMOUNT_RE.finditer(text):
        digits = re.sub(r"[.,]", "", match.group(1))
        amounts.append(Decimal(digits))
    for match in _SCALED_AMOUNT_RE.finditer(text):
        value = Decimal(match.group(1).replace(",", "."))
        unit = match.group(2).lower()
        amounts.append(value * (Decimal(1_000_000) if unit in ("triệu", "tr") else Decimal(1000)))
    return [amount for amount in amounts if amount >= _MIN_PRICE_VND]


def _evidence_amounts(value: object, out: set[Decimal]) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _evidence_amounts(item, out)
    elif isinstance(value, list):
        for item in value:
            _evidence_amounts(item, out)
    elif isinstance(value, bool):
        return
    elif isinstance(value, int | float):
        if value >= _MIN_PRICE_VND:
            out.add(Decimal(str(value)))
    elif isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+)?", value):
        amount = Decimal(value)
        if amount >= _MIN_PRICE_VND:
            out.add(amount)


def find_unverified_amounts(
    answer: str, evidence: Sequence[ToolResult], context_texts: Sequence[str] = ()
) -> list[Decimal]:
    """Amounts in the answer that no tool result, customer budget or earlier turn supports.

    Allowed: any amount in this turn's tool data, amounts the conversation already contained,
    small multiples of those (quantity × unit price) and budget minus a known amount (money
    left over). Everything else is likely an estimate the model invented.
    """
    claimed = extract_vnd_amounts(answer)
    if not claimed:
        return []
    known: set[Decimal] = set()
    for item in evidence:
        if item.status == "ok" and item.data is not None:
            _evidence_amounts(item.data.model_dump(mode="json"), known)
    context: set[Decimal] = set()
    for text in context_texts:
        context.update(extract_vnd_amounts(text))
    base = known | context
    allowed = set(base)
    for amount in base:
        allowed.update(amount * k for k in range(2, 11))
    for budget in context:
        allowed.update(budget - amount for amount in known if amount < budget)

    def supported(amount: Decimal) -> bool:
        return any(abs(amount - ok) <= ok * _PRICE_TOLERANCE for ok in allowed if ok > 0)

    unverified: list[Decimal] = []
    for amount in claimed:
        if not supported(amount) and amount not in unverified:
            unverified.append(amount)
    return unverified


def _format_vnd(amount: Decimal) -> str:
    return f"{int(amount):,}".replace(",", ".") + " ₫"


def build_chat_response(result: AgentResult, *, context_texts: Sequence[str] = ()) -> ChatResponse:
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
    # Backend shows the first few ids as cards: only fall back to every looked-up product when
    # nothing was recommended, so cards never show products the answer did not talk about.
    ordered_product_ids = recommended or list(product_ids)
    quick_replies = extract_quick_replies(result.answer)
    answer = result.answer
    unverified = find_unverified_amounts(answer, result.catalog_evidence, context_texts)
    if unverified:
        amounts = ", ".join(_format_vnd(amount) for amount in unverified[:3])
        answer = f"{answer}\n\n{UNVERIFIED_PRICE_NOTICE.format(amounts=amounts)}"
    if not quick_replies and not result.catalog_verified and "?" in result.answer:
        quick_replies = [
            "Laptop học tập / lập trình",
            "Tai nghe chống ồn",
            "Phụ kiện & sạc nhanh",
        ]
    return ChatResponse(
        answer=answer,
        session_id=result.session_id,
        catalog_verified=result.catalog_verified,
        product_ids=ordered_product_ids,
        recommended_product_ids=recommended,
        pending_actions=pending_actions,
        quick_replies=quick_replies,
    )


_YES_WORDS = frozenset(
    {
        "có",
        "co",
        "ok",
        "oke",
        "okay",
        "ừ",
        "ừm",
        "uh",
        "vâng",
        "dạ",
        "đồng",
        "được",
        "đc",
        "dc",
        "yes",
        "dùng",
        "áp",
        "chốt",
        "muốn",
        "luôn",
    }
)
_NO_WORDS = frozenset({"không", "khong", "ko", "k", "thôi", "no", "khỏi", "bỏ", "chưa"})
_SHORT_REPLY_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
_ASKED_VOUCHER_RE = re.compile(r"voucher|mã giảm|giảm giá|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b", re.I)
_ASKED_POINTS_RE = re.compile(r"\bđiểm\b", re.I)


def _short_reply_kind(text: str) -> str | None:
    """'có', 'ok nhé', 'không cần' -> 'yes' / 'no'; anything longer or unclear -> None."""
    words = _SHORT_REPLY_WORD_RE.findall(unicodedata.normalize("NFC", text).lower())
    if not words or len(words) > 4:
        return None
    if words[0] in _NO_WORDS or "không" in words[1:2]:
        return "no"
    if words[0] in _YES_WORDS:
        return "yes"
    return None


def _yes_no_question_topic(assistant_text: str) -> str | None:
    """The single yes/no checkout choice the assistant just asked about, if exactly one."""
    questions = [
        part for part in re.split(r"(?<=\?)|\n", assistant_text) if part.strip().endswith("?")
    ]
    topics = {
        topic
        for part in questions
        for topic, pattern in (("voucher", _ASKED_VOUCHER_RE), ("points", _ASKED_POINTS_RE))
        if pattern.search(part)
    }
    return topics.pop() if len(topics) == 1 else None


def _expand_short_reply(reply: str, assistant_text: str) -> str | None:
    """Turn a bare 'có'/'không' into the checkout decision it answers ('dùng voucher', ...)."""
    kind = _short_reply_kind(reply)
    topic = _yes_no_question_topic(assistant_text) if kind else None
    if topic == "voucher":
        return "dùng voucher tốt nhất" if kind == "yes" else "không dùng voucher"
    if topic == "points":
        return "dùng tối đa điểm" if kind == "yes" else "không dùng điểm"
    return None


def recent_user_messages(request: ChatRequest) -> tuple[str, ...]:
    """Newest-first customer-authored text: this message, then every earlier user turn sent.

    Checkout choices (address, payment, points, voucher) are often given over several turns;
    gates that need only the latest intent slice the first one or two entries. A bare "có" or
    "không" answering the assistant's single yes/no question (voucher or points) is spelled out
    as that decision and appended at the end, so those slices are unaffected.
    """
    turns = [*request.history, None]
    replies: list[str] = []
    expanded: list[str] = []
    for index, item in enumerate(turns):
        text = request.message if item is None else item.content
        if item is not None and item.role != "user":
            continue
        replies.append(text)
        previous = turns[index - 1] if index > 0 else None
        if previous is not None and previous.role == "assistant":
            decision = _expand_short_reply(text, previous.content)
            if decision is not None:
                expanded.append(decision)
    return (*reversed(replies), *reversed(expanded))


def _context_texts(request: ChatRequest) -> tuple[str, ...]:
    """Earlier conversation text whose amounts the answer may legitimately repeat."""
    return (request.message, *(item.content for item in request.history))


async def chat(request: ChatRequest, agent: ShoppingAgent) -> ChatResponse:
    result = await agent.respond(
        AgentTurn(
            message=request.message,
            session_id=request.session_id,
            history=tuple(request.history),
            images=tuple(request.images),
        )
    )
    return build_chat_response(result, context_texts=_context_texts(request))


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
            response = build_chat_response(item, context_texts=_context_texts(request))
            yield f"event: done\ndata: {response.model_dump_json()}\n\n"
