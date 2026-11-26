"""Map stateless chat input and request-local agent evidence to HTTP DTOs."""

from ai_service.agent.conversation import AgentTurn
from ai_service.agent.exceptions import AgentReplyError
from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.schemas import ChatRequest, ChatResponse
from ai_service.agent.tools.schemas import ProductDetailsData, ProductSearchData


async def chat(request: ChatRequest, agent: ShoppingAgent) -> ChatResponse:
    result = await agent.respond(
        AgentTurn(
            message=request.message,
            session_id=request.session_id,
            history=tuple(request.history),
        )
    )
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
        else:
            continue
        for product in products:
            product_ids[product.product_id] = None
    return ChatResponse(
        answer=result.answer,
        session_id=result.session_id,
        catalog_verified=result.catalog_verified,
        product_ids=list(product_ids),
    )
