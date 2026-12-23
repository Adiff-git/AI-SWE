"""Unit tests for plan_setup_bundle and multimodal image search."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

import pytest
from pydantic import ValidationError

from ai_service.agent.conversation import AgentResult, AgentTurn
from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.prompts.builder import build_messages
from ai_service.agent.schemas import ChatRequest
from ai_service.agent.service import build_chat_response, select_recommended_product_ids
from ai_service.agent.tools.products import create_product_tools
from ai_service.agent.tools.schemas import (
    Availability,
    BundleItemPick,
    CategoryItem,
    Price,
    Product,
    ProductReviewsArgs,
    ProductReviewsData,
    SearchProductsArgs,
    SetupBundleData,
    ToolResult,
)
from ai_service.integrations.llm.schemas import (
    AssistantMessage,
    LLMMessage,
    LLMResponse,
    ToolCall,
    ToolFunction,
)


class _BundleFakeProvider:
    source = "backend"

    def __init__(self, catalog: dict[str, list[Product]]) -> None:
        self._catalog = catalog

    async def search_products(
        self, args: SearchProductsArgs, *, limit: int = 5
    ) -> Sequence[Product]:
        key = args.query.lower()
        for k, items in self._catalog.items():
            if k in key:
                return items[:limit]
        return []

    async def get_product_details(self, product_id: str) -> Product | None:
        return None

    async def list_categories(self) -> Sequence[CategoryItem]:
        return []

    async def get_product_reviews(
        self, args: ProductReviewsArgs, *, limit: int = 5
    ) -> ProductReviewsData | None:
        return None


def _make_product(pid: str, name: str, price: int, *, in_stock: bool = True) -> Product:
    return Product(
        product_id=pid,
        name=name,
        price=Price(amount=Decimal(price), currency="VND"),
        availability=Availability(
            status="in_stock" if in_stock else "out_of_stock",
            available_quantity=5 if in_stock else 0,
        ),
        representative_variant_id=f"var-{pid}",
    )


@pytest.mark.anyio
async def test_plan_setup_bundle_within_budget() -> None:
    provider = _BundleFakeProvider(
        {
            "chuột": [
                _make_product("m1", "Chuột Gaming Pro", 1_200_000),
                _make_product("m2", "Chuột Gaming Lite", 600_000),
            ],
            "bàn phím": [
                _make_product("k1", "Bàn phím Cơ RGB", 1_700_000),
                _make_product("k2", "Bàn phím Cơ Mini", 1_000_000),
            ],
            "tai nghe": [
                _make_product("h1", "Tai nghe 7.1", 900_000),
                _make_product("h2", "Tai nghe Basic", 400_000),
            ],
        }
    )
    registry = create_product_tools(provider)
    call = ToolCall(
        id="tc-bundle-1",
        function=ToolFunction(
            name="plan_setup_bundle",
            arguments=(
                '{"slots": ['
                '{"slot_name": "Chuột", "query": "chuột gaming"}, '
                '{"slot_name": "Bàn phím", "query": "bàn phím cơ"}, '
                '{"slot_name": "Tai nghe", "query": "tai nghe gaming"}'
                '], "total_budget_vnd": 3000000, "use_case": "gaming"}'
            ),
        ),
    )
    result = await registry.execute(call)
    assert result.status == "ok"
    assert isinstance(result.data, SetupBundleData)
    assert result.data.within_budget is True
    assert result.data.all_in_stock is True
    assert len(result.data.items) == 3
    assert result.data.total_price_vnd <= Decimal(3_000_000)
    # Best combo within 3M: m2(600k) + k1(1.7M) + h2(400k) = 2.7M or m1(1.2M)+k2(1M)+h2(400k)=2.6M
    # or m2(600k)+k2(1M)+h1(900k)=2.5M -> m1(1.2M)+k2(1M)+h1(900k)=3.1M (over)
    # Wait: m2(600k)+k1(1.7M)+h2(400k) = 2.7M, or m1(1.2M)+k1(1.7M)=2.9M+400k=3.3M
    assert result.data.total_price_vnd == Decimal(2_700_000)
    assert result.data.remaining_budget_vnd == Decimal(300_000)


@pytest.mark.anyio
async def test_plan_setup_bundle_over_budget_fallback_and_missing_slot() -> None:
    provider = _BundleFakeProvider(
        {
            "chuột": [_make_product("m1", "Chuột Pro", 1_500_000)],
            "bàn phím": [_make_product("k1", "Bàn phím Pro", 2_000_000)],
        }
    )
    registry = create_product_tools(provider)
    call = ToolCall(
        id="tc-bundle-2",
        function=ToolFunction(
            name="plan_setup_bundle",
            arguments=(
                '{"slots": ['
                '{"slot_name": "Chuột", "query": "chuột"}, '
                '{"slot_name": "Bàn phím", "query": "bàn phím"}, '
                '{"slot_name": "Ghế", "query": "ghế công thái học"}'
                '], "total_budget_vnd": 2000000}'
            ),
        ),
    )
    result = await registry.execute(call)
    assert result.status == "ok"
    assert isinstance(result.data, SetupBundleData)
    assert result.data.within_budget is False
    assert result.data.total_price_vnd == Decimal(3_500_000)
    assert result.data.remaining_budget_vnd == Decimal(-1_500_000)
    assert result.data.missing_slots == ["Ghế"]


def test_build_chat_response_extracts_bundle_product_ids() -> None:
    bundle = SetupBundleData(
        total_budget_vnd=Decimal(3_000_000),
        items=[
            BundleItemPick(
                slot_name="Chuột",
                product_id="101",
                variant_id="v101",
                name="Chuột Pro",
                price_vnd=Decimal(1_000_000),
            ),
            BundleItemPick(
                slot_name="Bàn phím",
                product_id="102",
                variant_id="v102",
                name="Bàn phím Pro",
                price_vnd=Decimal(1_500_000),
            ),
        ],
        total_price_vnd=Decimal(2_500_000),
        remaining_budget_vnd=Decimal(500_000),
        within_budget=True,
        all_in_stock=True,
    )
    evidence = (
        ToolResult(
            tool_call_id="tc-1",
            name="plan_setup_bundle",
            status="ok",
            source="backend",
            data=bundle,
        ),
    )
    result = AgentResult(
        answer="Gợi ý bộ setup gồm Chuột Pro và Bàn phím Pro.",
        catalog_verified=True,
        catalog_evidence=evidence,
    )
    resp = build_chat_response(result)
    assert resp.product_ids == ["101", "102"]
    assert select_recommended_product_ids(result.answer, evidence) == ["101", "102"]


def test_chat_request_image_validation() -> None:
    valid = ChatRequest(
        message="Tìm giúp mình sản phẩm giống trong ảnh",
        images=[
            "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/",
            "https://cdn.example.com/mouse.webp",
        ],
    )
    assert len(valid.images) == 2

    with pytest.raises(ValidationError):
        ChatRequest(
            message="Ảnh không hợp lệ",
            images=["http://insecure.example.com/a.jpg"],
        )

    with pytest.raises(ValidationError):
        ChatRequest(
            message="Ảnh không hợp lệ",
            images=["data:text/html;base64,PHNjcmlwdD4="],
        )

    with pytest.raises(ValidationError):
        ChatRequest(
            message="Quá 2 ảnh",
            images=[
                "https://cdn.example.com/1.jpg",
                "https://cdn.example.com/2.jpg",
                "https://cdn.example.com/3.jpg",
            ],
        )


@pytest.mark.anyio
async def test_multimodal_agent_turn_builds_vision_message_without_tripping_text_budget() -> None:
    captured: list[LLMMessage] = []

    class _FakeVisionLLM:
        async def complete(self, messages: Sequence[LLMMessage]) -> LLMResponse:
            captured.extend(messages)
            return LLMResponse(
                message=AssistantMessage(
                    role="assistant", content="Mình thấy đây là chuột gaming."
                ),
                model="gpt-4.1-mini",
                finish_reason="stop",
            )

    large_base64_img = "data:image/jpeg;base64," + ("A" * 50_000)
    turn = AgentTurn(message="Tìm mẫu chuột giống ảnh này", images=(large_base64_img,))
    msgs = build_messages(turn, with_tools=False)
    assert isinstance(msgs[-1].content, list)
    assert msgs[-1].content[0].type == "text"
    assert msgs[-1].content[1].type == "image_url"

    agent = ShoppingAgent(_FakeVisionLLM())
    result = await agent.respond(turn)
    assert "chuột gaming" in result.answer
    assert isinstance(captured[-1].content, list)


@pytest.mark.anyio
async def test_plan_setup_bundle_filters_out_ipad_keyboard_for_pc_setup() -> None:
    provider = _BundleFakeProvider(
        {
            "chuột": [_make_product("m1", "HP X3000 G3 Wireless Mouse", 1_000_000)],
            "bàn phím": [
                _make_product(
                    "k-ipad",
                    "Apple Smart Keyboard Folio (for 11-inch iPad Pro)",
                    1_000_000,
                ),
                _make_product("k-pc", "Logitech K380 Wireless Keyboard", 950_000),
            ],
            "tai nghe": [_make_product("h1", "JBL TUNE 205", 1_000_000)],
        }
    )
    registry = create_product_tools(provider)
    call = ToolCall(
        id="tc-bundle-pc",
        function=ToolFunction(
            name="plan_setup_bundle",
            arguments=(
                '{"slots": ['
                '{"slot_name": "Chuột", "query": "chuột"}, '
                '{"slot_name": "Bàn phím", "query": "bàn phím"}, '
                '{"slot_name": "Tai nghe", "query": "tai nghe"}'
                '], "total_budget_vnd": 3000000}'
            ),
        ),
    )
    result = await registry.execute(call)
    assert result.status == "ok"
    assert isinstance(result.data, SetupBundleData)
    names = [item.name for item in result.data.items]
    assert all("ipad" not in n.lower() and "folio" not in n.lower() for n in names)
    assert "Logitech K380 Wireless Keyboard" in names
