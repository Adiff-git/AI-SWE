"""Full Chat API pipeline with real adapters and synthetic HTTP fixtures, not live services."""

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from ai_service import main
from ai_service.agent.conversation import (
    CATALOG_NOTICE,
    PARTIAL_CATALOG_NOTICE,
    VERIFIED_CATALOG_NOTICE,
    AgentResult,
    AgentTurn,
)
from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.schemas import ChatResponse
from ai_service.agent.tools.schemas import ProductDetailsData, ProductSearchData
from ai_service.core.config import Settings
from ai_service.integrations.backend_client import create_backend_client
from ai_service.integrations.llm import ToolCallingLLMClient, create_llm_client

PRODUCT_A = "11111111-1111-1111-1111-111111111111"
PRODUCT_B = "22222222-2222-2222-2222-222222222222"
CATEGORY = "33333333-3333-3333-3333-333333333333"
VARIANT_A = "44444444-4444-4444-4444-444444444444"
VARIANT_B = "55555555-5555-5555-5555-555555555555"
PRICE_A = 9_007_199_254_740_993  # Greater than 2**53; exact money must survive every adapter.
PRICE_B = 18_990_000
PRIVATE = "synthetic-private-backend-error"
SESSION = "pipeline-session"


def listing(product_id: str) -> dict:
    first = product_id == PRODUCT_A
    return {
        "id": product_id,
        "name": "Laptop A" if first else "Laptop B",
        "category": {"id": CATEGORY, "name": "Laptop"},
        "primaryImageUrl": None,
        "displayPrice": {"amount": PRICE_A if first else PRICE_B, "currency": "VND"},
        "representativeVariantId": VARIANT_A if first else VARIANT_B,
    }


def detail(product_id: str) -> dict:
    product = listing(product_id)
    price = product.pop("displayPrice")
    variant_id = product.pop("representativeVariantId")
    return {
        **product,
        "variants": [
            {
                "id": variant_id,
                "sku": "SYNTHETIC-A" if product_id == PRODUCT_A else "SYNTHETIC-B",
                "options": {"color": "blue" if product_id == PRODUCT_A else "red"},
                "sellingPrice": price,
                "technicalSpecifications": {
                    "schema_version": 1,
                    "values": {
                        "ram": {"value": 16 if product_id == PRODUCT_A else 32, "unit": "GB"},
                        "touchscreen": product_id == PRODUCT_B,
                    },
                },
            }
        ],
        "images": [],
    }


def completion(*, calls: list[tuple[str, dict]] | None = None, answer: str = "") -> dict:
    message: dict = {"role": "assistant", "content": None if calls else answer}
    if calls:
        message["tool_calls"] = [
            {
                "id": f"lookup-{index}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            for index, (name, arguments) in enumerate(calls)
        ]
    return {
        "model": "scripted-model",
        "choices": [{"finish_reason": "tool_calls" if calls else "stop", "message": message}],
    }


@dataclass
class Pipeline:
    client: TestClient
    backend_replies: dict[str, httpx.Response | Exception]
    llm_replies: list[dict]
    backend_requests: list[httpx.Request]
    llm_requests: list[dict]
    results: list[AgentResult]
    turns: list[AgentTurn]


@pytest.fixture
def pipeline(monkeypatch: pytest.MonkeyPatch) -> Iterator[Pipeline]:
    backend_replies: dict[str, httpx.Response | Exception] = {}
    llm_replies: list[dict] = []
    backend_requests: list[httpx.Request] = []
    llm_requests: list[dict] = []
    backend_clients: list[httpx.AsyncClient] = []
    llm_clients: list[ToolCallingLLMClient] = []
    results: list[AgentResult] = []
    turns: list[AgentTurn] = []

    async def reject_network(*args: object, **kwargs: object) -> httpx.Response:
        pytest.fail("Shopping pipeline tests must not make real network requests")

    def backend(request: httpx.Request) -> httpx.Response:
        backend_requests.append(request)
        assert request.url.host == "backend.example"
        assert request.method == "GET" and request.content == b""
        assert "Authorization" not in request.headers
        if request.url.path not in backend_replies:
            pytest.fail(f"Unscripted Backend request: {request.url.path}")
        reply = backend_replies[request.url.path]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def llm(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://llm.example/v1/chat/completions"
        llm_requests.append(json.loads(request.content))
        if not llm_replies:
            pytest.fail("Unscripted LLM call")
        return httpx.Response(200, json=llm_replies.pop(0))

    def backend_factory(settings: Settings) -> httpx.AsyncClient:
        client = create_backend_client(settings, transport=httpx.MockTransport(backend))
        backend_clients.append(client)
        return client

    @asynccontextmanager
    async def llm_factory(settings: Settings) -> AsyncIterator[ToolCallingLLMClient]:
        async with create_llm_client(settings, transport=httpx.MockTransport(llm)) as client:
            llm_clients.append(client)
            yield client

    original_respond = ShoppingAgent.respond

    async def record_result(agent: ShoppingAgent, turn: AgentTurn) -> AgentResult:
        # Spy on the real call/result, without substituting an agent or bypassing its algorithm.
        assert agent is main.app.state.shopping_agent
        turns.append(turn)
        result = await original_respond(agent, turn)
        results.append(result)
        return result

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject_network)
    monkeypatch.setattr(
        main,
        "settings",
        Settings(
            _env_file=None,
            backend_api_base_url="https://backend.example",
            llm_api_key="synthetic-key",
            llm_base_url="https://llm.example/v1",
            llm_model="scripted-model",
        ),
    )
    monkeypatch.setattr(main, "create_backend_client", backend_factory)
    monkeypatch.setattr(main, "create_llm_client", llm_factory)
    monkeypatch.setattr(ShoppingAgent, "respond", record_result)
    with TestClient(main.app) as client:
        assert not backend_requests and not llm_requests  # Startup performs no I/O.
        assert isinstance(main.app.state.shopping_agent, ShoppingAgent)
        assert main.app.state.backend_client is backend_clients[0]
        assert main.app.state.llm_client is llm_clients[0]
        yield Pipeline(
            client, backend_replies, llm_replies, backend_requests, llm_requests, results, turns
        )
    assert len(backend_clients) == len(llm_clients) == 1
    assert backend_clients[0].is_closed


@pytest.mark.parametrize(
    "scenario",
    [
        "search",
        "details",
        "compare",
        "empty_search",
        "missing",
        "unavailable",
        "timeout",
        "partial",
    ],
)
def test_complete_shopping_consultation(pipeline: Pipeline, scenario: str) -> None:
    search = scenario in ("search", "empty_search", "unavailable", "timeout")
    compare = scenario in ("compare", "partial")
    product_ids = (
        [PRODUCT_A, PRODUCT_B] if compare else [PRODUCT_B if scenario == "missing" else PRODUCT_A]
    )
    calls = (
        [("search_products", {"query": "máy tính", "category": CATEGORY})]
        if search
        else [("get_product_details", {"product_id": product_id}) for product_id in product_ids]
    )
    pipeline.backend_replies.update(
        {
            f"/api/products/{PRODUCT_A}": httpx.Response(200, json=detail(PRODUCT_A)),
            f"/api/products/{PRODUCT_B}": httpx.Response(200, json=detail(PRODUCT_B)),
            "/api/products": httpx.Response(
                200,
                json={
                    "items": []
                    if scenario == "empty_search"
                    else [listing(PRODUCT_B), listing(PRODUCT_A)],
                    "page": 0,
                    "size": 5,
                    "totalItems": 0 if scenario == "empty_search" else 2,
                    "totalPages": 0 if scenario == "empty_search" else 1,
                },
            ),
        }
    )
    if scenario == "missing":
        path = f"/api/products/{PRODUCT_B}"
        pipeline.backend_replies[path] = httpx.Response(
            404, json={"status": 404, "detail": "Product not found", "instance": path}
        )
    elif scenario in ("unavailable", "partial"):
        path = f"/api/products/{PRODUCT_B}" if compare else "/api/products"
        pipeline.backend_replies[path] = httpx.Response(503, text=PRIVATE)
    elif scenario == "timeout":
        pipeline.backend_replies["/api/products"] = httpx.ReadTimeout(PRIVATE)

    answers = {
        "search": "Tìm thấy Laptop B và Laptop A trong kết quả tra cứu.",
        "details": f"Laptop A: {PRICE_A} VND, RAM 16 GB.",
        "compare": f"Laptop A: {PRICE_A} VND, RAM 16 GB; Laptop B: {PRICE_B} VND, RAM 32 GB.",
        "empty_search": "Không có sản phẩm khớp trong kết quả tra cứu.",
        "missing": "Không tìm thấy sản phẩm đã yêu cầu.",
        "unavailable": "Chưa thể tra cứu catalog. Bạn có thể mô tả nhu cầu để nhận tư vấn chung.",
        "timeout": "Chưa thể tra cứu catalog. Bạn có thể mô tả nhu cầu để nhận tư vấn chung.",
        "partial": f"Đã tra cứu Laptop A: {PRICE_A} VND, RAM 16 GB. Chưa thể kiểm tra Laptop B.",
    }
    pipeline.llm_replies.extend([completion(calls=calls), completion(answer=answers[scenario])])
    response = pipeline.client.post(
        "/api/v1/chat", json={"message": "Tư vấn laptop giúp mình", "session_id": SESSION}
    )

    verified = scenario not in ("unavailable", "timeout", "partial")
    expected_ids = {
        "search": [PRODUCT_B, PRODUCT_A],
        "details": [PRODUCT_A],
        "compare": [PRODUCT_A, PRODUCT_B],
        "partial": [PRODUCT_A],
    }.get(scenario, [])
    notice = (
        PARTIAL_CATALOG_NOTICE
        if scenario == "partial"
        else VERIFIED_CATALOG_NOTICE
        if verified
        else CATALOG_NOTICE
    )
    assert response.status_code == 200
    assert ChatResponse.model_validate(response.json()).model_dump() == response.json()
    assert response.json() == {
        "answer": f"{notice}\n\n{answers[scenario]}",
        "session_id": SESSION,
        "catalog_verified": verified,
        "product_ids": expected_ids,
        "recommended_product_ids": expected_ids[:3],
        "pending_actions": [],
        "quick_replies": [],
    }
    assert PRIVATE not in response.text
    assert len(pipeline.results) == len(pipeline.turns) == 1
    assert pipeline.turns[0] == AgentTurn(message="Tư vấn laptop giúp mình", session_id=SESSION)
    result = pipeline.results[0]
    assert result.answer == response.json()["answer"]
    assert result.catalog_verified is verified
    evidence = result.catalog_evidence
    expected_statuses = {
        "missing": ["not_found"],
        "unavailable": ["error"],
        "timeout": ["error"],
        "partial": ["ok", "error"],
    }.get(scenario, ["ok"] * len(calls))
    assert [item.status for item in evidence] == expected_statuses
    expected_errors = {
        "unavailable": ["backend_unavailable"],
        "timeout": ["timeout"],
        "partial": [None, "backend_unavailable"],
    }.get(scenario, [None] * len(calls))
    assert [item.error_code for item in evidence] == expected_errors
    assert [item.name for item in evidence] == [name for name, _ in calls]
    assert [item.tool_call_id for item in evidence] == [f"lookup-{i}" for i in range(len(calls))]
    assert all(item.source == "backend" for item in evidence)
    assert len(pipeline.backend_requests) == len(evidence) == len(calls)
    expected_paths = ["/api/products"] if search else [f"/api/products/{id}" for id in product_ids]
    assert [request.url.path for request in pipeline.backend_requests] == expected_paths
    for request in pipeline.backend_requests:
        assert dict(request.url.params) == (
            {"q": "máy tính", "categoryId": CATEGORY, "page": "0", "size": "5"} if search else {}
        )

    assert len(pipeline.llm_requests) == 2 and pipeline.llm_replies == []
    first, final = pipeline.llm_requests
    assert [message["role"] for message in first["messages"]] == ["system", "user"]
    assert first["messages"][-1]["content"] == pipeline.turns[0].message
    for request in pipeline.llm_requests:
        assert request["stream"] is False and request["tool_choice"] == "auto"
        assert [tool["function"]["name"] for tool in request["tools"]] == [
            "search_products",
            "get_product_details",
            "list_categories",
            "get_product_reviews",
            "plan_setup_bundle",
            "get_my_cart",
            "get_my_orders",
            "find_best_voucher",
            "preview_prices_with_vouchers",
            "propose_add_to_cart",
            "propose_apply_voucher",
            "get_checkout_options",
            "propose_place_order",
            "propose_express_checkout",
        ]
    tool_messages = [message for message in final["messages"] if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in tool_messages] == [
        item.tool_call_id for item in evidence
    ]
    assert [json.loads(message["content"]) for message in tool_messages] == [
        item.model_dump(mode="json") for item in evidence
    ]
    assert PRIVATE not in json.dumps(final)

    # Check mapped data itself, not just the scripted prose. No invented fields,
    # cross-product variants, floating-point money or inferred specifications.
    for item in evidence:
        if item.status != "ok":
            assert item.data is None
            continue
        if isinstance(item.data, ProductSearchData):
            products = item.data.products
            assert [product.product_id for product in products] == expected_ids
            assert item.data.truncated is False
        else:
            assert isinstance(item.data, ProductDetailsData)
            products = [item.data.product]
        for product in products:
            first_product = product.product_id == PRODUCT_A
            assert product.product_id in expected_ids
            assert product.category == CATEGORY and product.category_name == "Laptop"
            assert product.representative_variant_id == (VARIANT_A if first_product else VARIANT_B)
            assert product.price is not None
            assert product.price.amount == Decimal(PRICE_A if first_product else PRICE_B)
            assert product.price.currency == "VND"
            assert product.price.model_dump(mode="json")["amount"] == str(
                PRICE_A if first_product else PRICE_B
            )
            assert product.primary_image_url is None and product.images == []
            assert product.availability is None
            if isinstance(item.data, ProductSearchData):
                assert product.specifications == {} and product.variants == []
            else:
                assert len(product.variants) == 1
                variant = product.variants[0]
                assert variant.variant_id == product.representative_variant_id
                assert variant.price == product.price
                assert (
                    variant.specifications
                    == product.specifications
                    == {
                        "ram": "16 GB" if first_product else "32 GB",
                        "touchscreen": "false" if first_product else "true",
                    }
                )

    # The same lifespan agent and session must not reuse lookup evidence/history.
    pipeline.llm_replies.append(completion(answer="Bạn ưu tiên kích thước màn hình nào?"))
    followup = pipeline.client.post(
        "/api/v1/chat", json={"message": "Tư vấn chung", "session_id": SESSION}
    )
    assert followup.status_code == 200
    assert followup.json() == {
        "answer": f"{CATALOG_NOTICE}\n\nBạn ưu tiên kích thước màn hình nào?",
        "session_id": SESSION,
        "catalog_verified": False,
        "product_ids": [],
        "recommended_product_ids": [],
        "pending_actions": [],
        "quick_replies": [
            "Laptop học tập / lập trình",
            "Tai nghe chống ồn",
            "Phụ kiện & sạc nhanh",
        ],
    }
    assert pipeline.turns[-1].history == ()
    assert pipeline.results[-1].catalog_evidence == ()
    assert len(pipeline.backend_requests) == len(calls)
    assert len(pipeline.llm_requests) == 3 and pipeline.llm_replies == []
    assert [message["role"] for message in pipeline.llm_requests[-1]["messages"]] == [
        "system",
        "user",
    ]


def test_c02_select_recommended_product_ids_prioritizes_details_and_mentions() -> None:
    from ai_service.agent.service import select_recommended_product_ids
    from ai_service.agent.tools.schemas import (
        Product,
        ProductDetailsData,
        ProductSearchData,
        ToolResult,
    )

    search_products = [
        Product(product_id=f"p{i}", name=f"Laptop Model Alpha {i}") for i in range(1, 6)
    ]
    evidence = (
        ToolResult(
            tool_call_id="s1",
            name="search_products",
            status="ok",
            source="backend",
            data=ProductSearchData(products=search_products),
        ),
        ToolResult(
            tool_call_id="d1",
            name="get_product_details",
            status="ok",
            source="backend",
            data=ProductDetailsData(product=search_products[3]),
        ),
        ToolResult(
            tool_call_id="d2",
            name="get_product_details",
            status="ok",
            source="backend",
            data=ProductDetailsData(product=search_products[1]),
        ),
        ToolResult(
            tool_call_id="f1",
            name="search_products",
            status="ok",
            source="fake",
            data=ProductSearchData(products=[Product(product_id="fake-id", name="Fake Laptop")]),
        ),
    )
    # p2 is inspected and mentioned; p4 is inspected only; p5 is search-only and mentioned.
    # Only what the answer names becomes a card, inspected ones first.
    answer = "Bạn nên xem Laptop Model Alpha 2 và Laptop Model Alpha 5."
    recommended = select_recommended_product_ids(answer, evidence)
    assert recommended == ["p2", "p5"]
    # Nothing named: fall back to the products the agent inspected.
    assert select_recommended_product_ids("Mình tư vấn như trên.", evidence) == ["p2", "p4"]
    assert "fake-id" not in recommended

    # Unverified / failed / missing lookups never produce recommended IDs.
    empty = select_recommended_product_ids(
        "p1 Fake Laptop",
        (
            ToolResult(
                tool_call_id="e1",
                name="search_products",
                status="error",
                source="backend",
                error_code="timeout",
            ),
            ToolResult(
                tool_call_id="m1",
                name="get_product_details",
                status="not_found",
                source="backend",
            ),
        ),
    )
    assert empty == []
