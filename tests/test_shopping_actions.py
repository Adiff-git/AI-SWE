"""Tests for voucher evaluation and confirmation-gated shopping action proposals."""

import asyncio
import json
from collections.abc import Sequence
from decimal import Decimal
from typing import Literal

from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.schemas import ChatRequest
from ai_service.agent.service import chat
from ai_service.agent.tools.registry import ToolRegistry
from ai_service.agent.tools.schemas import (
    FindBestVoucherArgs,
    PreviewPricesWithVouchersArgs,
    VoucherCandidate,
    VoucherPricePreviewTarget,
)
from ai_service.agent.tools.shopping_actions import (
    evaluate_voucher_prices,
    evaluate_vouchers,
    register_shopping_action_tools,
)
from ai_service.integrations.llm import (
    LLMMessage,
    LLMResponse,
    ToolAssistantMessage,
    ToolCall,
    ToolConversationMessage,
    ToolDefinition,
    ToolFunction,
    ToolLLMResponse,
)


class ScriptedActionLLM:
    def __init__(self, *replies: ToolLLMResponse) -> None:
        self.replies = list(replies)

    async def complete(self, messages: Sequence[LLMMessage]) -> LLMResponse:
        raise AssertionError("Tool mode expected")

    async def complete_with_tools(
        self,
        messages: Sequence[ToolConversationMessage],
        tools: Sequence[ToolDefinition],
        *,
        tool_choice: Literal["auto", "none"] = "auto",
    ) -> ToolLLMResponse:
        return self.replies.pop(0)


def test_evaluate_vouchers_picks_highest_eligible_discount() -> None:
    result = evaluate_vouchers(
        FindBestVoucherArgs(
            cart_subtotal_vnd=Decimal("10000000"),
            vouchers=[
                VoucherCandidate(
                    code="EXPIRED50",
                    discount_type="PERCENTAGE",
                    discount_value=Decimal("50"),
                    expired=True,
                ),
                VoucherCandidate(
                    code="MIN20M",
                    discount_type="FIXED",
                    discount_value=Decimal("2000000"),
                    min_order_vnd=Decimal("20000000"),
                ),
                VoucherCandidate(
                    code="SAVE10PCT",
                    wallet_entitlement_id=12,
                    discount_type="PERCENTAGE",
                    discount_value=Decimal("10"),
                    max_discount_vnd=Decimal("600000"),
                ),
                VoucherCandidate(
                    code="FLAT800K",
                    wallet_entitlement_id=15,
                    discount_type="FIXED",
                    discount_value=Decimal("800000"),
                ),
            ],
        )
    )
    assert result.best_code == "FLAT800K"
    assert result.best_wallet_entitlement_id == 15
    assert result.max_discount_vnd == Decimal("800000")
    assert [e.eligible for e in result.evaluations] == [False, False, True, True]


def test_shopping_action_proposals_require_confirmation_and_project_to_chat_response() -> None:
    registry = register_shopping_action_tools(ToolRegistry())
    variant_id = "44444444-4444-4444-4444-444444444444"
    llm = ScriptedActionLLM(
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        function=ToolFunction(
                            name="propose_add_to_cart",
                            arguments=json.dumps(
                                {
                                    "product_variant_id": variant_id,
                                    "quantity": 1,
                                    "product_name": "Acer X360",
                                }
                            ),
                        ),
                    ),
                    ToolCall(
                        id="c2",
                        function=ToolFunction(
                            name="propose_apply_voucher",
                            arguments=json.dumps(
                                {
                                    "code": "FLAT800K",
                                    "estimated_discount_vnd": "800000",
                                }
                            ),
                        ),
                    ),
                ],
            ),
            finish_reason="tool_calls",
            model="mock",
        ),
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                tool_calls=[
                    ToolCall(
                        id="c3",
                        function=ToolFunction(
                            name="propose_place_order",
                            arguments=json.dumps(
                                {
                                    "address_id": 7,
                                    "payment_method_id": 2,
                                    "points_to_use": 0,
                                    "note": "Giao giờ hành chính",
                                    "estimated_total_vnd": "9230000",
                                }
                            ),
                        ),
                    )
                ],
            ),
            finish_reason="tool_calls",
            model="mock",
        ),
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                content="Vui lòng bấm xác nhận để thêm giỏ hàng, áp mã FLAT800K và đặt hàng.",
            ),
            finish_reason="stop",
            model="mock",
        ),
    )

    res = asyncio.run(
        chat(
            ChatRequest(message="Mua giúp tôi Acer X360 và áp mã giảm nhiều nhất"),
            ShoppingAgent(llm, tools=registry),
        )
    )
    assert len(res.pending_actions) == 3
    assert [a.action_type for a in res.pending_actions] == [
        "ADD_TO_CART",
        "APPLY_VOUCHER",
        "PLACE_ORDER",
    ]
    assert all(a.requires_confirmation is True for a in res.pending_actions)
    assert res.pending_actions[0].payload == {"productVariantId": variant_id, "quantity": 1}
    assert res.pending_actions[1].payload == {"code": "FLAT800K"}
    assert res.pending_actions[2].payload == {
        "items": [],
        "addressId": 7,
        "paymentMethodId": 2,
        "paymentMethodCode": None,
        "pointsToUse": 0,
        "note": "Giao giờ hành chính",
        "details": {
            "address": None,
            "addressIsNew": False,
            "paymentMethod": "phương thức thanh toán đã chọn",
            "pointsToUse": 0,
            "voucher": None,
            "voucherDiscountVnd": None,
            "subtotalVnd": None,
            "shippingFeeVnd": None,
            "estimatedTotalVnd": "9230000",
        },
        "autoExecute": False,
    }


def test_propose_apply_voucher_rejects_ambiguous_target() -> None:
    registry = register_shopping_action_tools(ToolRegistry())
    res = asyncio.run(
        registry.execute(
            ToolCall(
                id="bad",
                function=ToolFunction(
                    name="propose_apply_voucher",
                    arguments=json.dumps({"code": "A", "wallet_entitlement_id": 1}),
                ),
            )
        )
    )
    assert res.status == "error"
    assert res.error_code == "invalid_arguments"


def test_find_best_voucher_fetches_backend_me_vouchers_with_token() -> None:
    import httpx

    from ai_service.agent.tools.shopping_actions import REQUEST_AUTHORIZATION

    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("Authorization")))
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "walletEntitlementId": 1,
                        "code": "SALE10",
                        "discountType": "PERCENTAGE",
                        "discountValue": 10,
                        "minimumSubtotal": {"amount": 2000000, "currency": "VND"},
                        "maximumDiscount": {"amount": 600000, "currency": "VND"},
                        "enabled": True,
                    },
                    {
                        "walletEntitlementId": 2,
                        "code": "GIAM700K",
                        "discountType": "FIXED_AMOUNT",
                        "discountValue": 700000,
                        "minimumSubtotal": {"amount": 4000000, "currency": "VND"},
                        "maximumDiscount": None,
                        "enabled": True,
                    },
                    {
                        "walletEntitlementId": 3,
                        "code": "EXPIRED50",
                        "discountType": "PERCENTAGE",
                        "discountValue": 50,
                        "minimumSubtotal": {"amount": 0, "currency": "VND"},
                        "validUntil": "2020-01-01T00:00:00Z",
                        "enabled": True,
                    },
                ]
            },
        )

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            tok = REQUEST_AUTHORIZATION.set("Bearer secret-token")
            try:
                res = await registry.execute(
                    ToolCall(
                        id="v1",
                        function=ToolFunction(
                            name="find_best_voucher",
                            arguments=json.dumps({"cart_subtotal_vnd": 5000000}),
                        ),
                    )
                )
            finally:
                REQUEST_AUTHORIZATION.reset(tok)
            assert res.status == "ok"
            assert res.data is not None
            assert res.data.best_code == "GIAM700K"
            assert res.data.best_wallet_entitlement_id == 2
            assert res.data.max_discount_vnd == Decimal("700000")
            assert seen == [("/api/me/vouchers", "Bearer secret-token")]

    asyncio.run(_run())


def test_find_best_voucher_guest_handles_401_gracefully() -> None:
    import httpx

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(401, json={"detail": "Authentication failed"})

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            res = await registry.execute(
                ToolCall(
                    id="v2",
                    function=ToolFunction(
                        name="find_best_voucher",
                        arguments=json.dumps({"cart_subtotal_vnd": 5000000}),
                    ),
                )
            )
            assert res.status == "not_available"
            assert seen == ["/api/vouchers"]

    asyncio.run(_run())


def test_evaluate_voucher_prices_computes_per_product_discounts_and_budget_fit() -> None:
    preview = evaluate_voucher_prices(
        PreviewPricesWithVouchersArgs(
            budget_vnd=Decimal("15000000"),
            items=[
                VoucherPricePreviewTarget(
                    product_id="p-1",
                    product_name="Acer Chromebook",
                    unit_price_vnd=Decimal("11000000"),
                ),
                VoucherPricePreviewTarget(
                    product_id="p-2",
                    product_name="ASUS Vivobook 15",
                    unit_price_vnd=Decimal("16500000"),
                ),
                VoucherPricePreviewTarget(
                    product_id="p-3",
                    product_name="Lenovo Legion 5",
                    unit_price_vnd=Decimal("19000000"),
                ),
            ],
            vouchers=[
                VoucherCandidate(
                    code="SAVE10",
                    wallet_entitlement_id=10,
                    discount_type="PERCENTAGE",
                    discount_value=Decimal("10"),
                    min_order_vnd=Decimal("5000000"),
                    max_discount_vnd=Decimal("600000"),
                ),
                VoucherCandidate(
                    code="GIAM2TR",
                    wallet_entitlement_id=20,
                    discount_type="FIXED",
                    discount_value=Decimal("2000000"),
                    min_order_vnd=Decimal("15000000"),
                ),
            ],
        )
    )
    assert preview.available_voucher_count == 2
    assert preview.budget_vnd == Decimal("15000000")
    assert [(i.best_voucher_code, i.final_price_vnd, i.within_budget) for i in preview.items] == [
        ("SAVE10", Decimal("10400000"), True),
        ("GIAM2TR", Decimal("14500000"), True),
        ("GIAM2TR", Decimal("17000000"), False),
    ]


def test_preview_prices_with_vouchers_fetches_backend_once_and_handles_empty_wallet() -> None:
    import httpx

    from ai_service.agent.tools.shopping_actions import REQUEST_AUTHORIZATION

    calls: list[tuple[str, str | None]] = []
    wallet_items: list[dict[str, object]] = [
        {
            "walletEntitlementId": 9,
            "code": "ITSTUDENT1M5",
            "discountType": "FIXED_AMOUNT",
            "discountValue": 1500000,
            "minimumSubtotal": {"amount": 14000000, "currency": "VND"},
            "enabled": True,
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.headers.get("Authorization")))
        return httpx.Response(200, json={"items": wallet_items})

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            tok = REQUEST_AUTHORIZATION.set("Bearer user-jwt")
            try:
                res = await registry.execute(
                    ToolCall(
                        id="pv-1",
                        function=ToolFunction(
                            name="preview_prices_with_vouchers",
                            arguments=json.dumps(
                                {
                                    "budget_vnd": "15000000",
                                    "items": [
                                        {
                                            "product_id": "p-a",
                                            "product_name": "Laptop A",
                                            "unit_price_vnd": "13500000",
                                        },
                                        {
                                            "product_id": "p-b",
                                            "product_name": "Laptop B",
                                            "unit_price_vnd": "16000000",
                                        },
                                    ],
                                }
                            ),
                        ),
                    )
                )
                assert res.status == "ok"
                assert len(calls) == 1
                assert calls[0] == ("/api/me/vouchers", "Bearer user-jwt")
                assert res.data is not None
                assert [
                    (item.best_voucher_code, item.final_price_vnd, item.within_budget)
                    for item in res.data.items
                ] == [
                    (None, Decimal("13500000"), True),
                    ("ITSTUDENT1M5", Decimal("14500000"), True),
                ]

                wallet_items.clear()
                empty_res = await registry.execute(
                    ToolCall(
                        id="pv-empty",
                        function=ToolFunction(
                            name="preview_prices_with_vouchers",
                            arguments=json.dumps(
                                {
                                    "items": [
                                        {
                                            "product_id": "p-a",
                                            "unit_price_vnd": "13500000",
                                        }
                                    ]
                                }
                            ),
                        ),
                    )
                )
                assert empty_res.status == "ok"
                assert empty_res.data is not None
                assert empty_res.data.available_voucher_count == 0
                assert empty_res.data.items[0].discount_vnd == Decimal(0)
            finally:
                REQUEST_AUTHORIZATION.reset(tok)

    asyncio.run(_run())


def test_preview_prices_with_vouchers_rejects_empty_or_oversized_item_list() -> None:
    registry = register_shopping_action_tools(ToolRegistry())
    empty_call = asyncio.run(
        registry.execute(
            ToolCall(
                id="bad-empty",
                function=ToolFunction(
                    name="preview_prices_with_vouchers",
                    arguments=json.dumps({"items": []}),
                ),
            )
        )
    )
    assert empty_call.status == "error"
    assert empty_call.error_code == "invalid_arguments"

    too_many = [{"product_id": f"p-{idx}", "unit_price_vnd": "1000000"} for idx in range(6)]
    oversized_call = asyncio.run(
        registry.execute(
            ToolCall(
                id="bad-many",
                function=ToolFunction(
                    name="preview_prices_with_vouchers",
                    arguments=json.dumps({"items": too_many}),
                ),
            )
        )
    )
    assert oversized_call.status == "error"
    assert oversized_call.error_code == "invalid_arguments"


def test_consultation_flow_searches_catalog_and_previews_voucher_prices_in_two_rounds() -> None:
    import httpx

    from ai_service.agent.tools import BackendProductProvider, create_product_tools
    from ai_service.agent.tools.shopping_actions import REQUEST_AUTHORIZATION

    prod_1 = "11111111-1111-4111-8111-111111111111"
    prod_2 = "22222222-2222-4222-8222-222222222222"
    cat_id = "33333333-3333-4333-8333-333333333333"
    var_1 = "aaaaaaaa-1111-4111-8111-111111111111"
    var_2 = "bbbbbbbb-2222-4222-8222-222222222222"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/products":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": prod_1,
                            "name": "Acer Swift 3 Office Laptop",
                            "category": {"id": cat_id, "name": "Laptops"},
                            "primaryImageUrl": None,
                            "representativeVariantId": var_1,
                            "displayPrice": {"amount": 13500000, "currency": "VND"},
                            "availability": {"status": "IN_STOCK", "availableQuantity": 5},
                        },
                        {
                            "id": prod_2,
                            "name": "ASUS Vivobook 15 OLED Coding Laptop",
                            "category": {"id": cat_id, "name": "Laptops"},
                            "primaryImageUrl": None,
                            "representativeVariantId": var_2,
                            "displayPrice": {"amount": 16500000, "currency": "VND"},
                            "availability": {"status": "IN_STOCK", "availableQuantity": 3},
                        },
                    ],
                    "page": 0,
                    "size": 5,
                    "totalItems": 2,
                    "totalPages": 1,
                },
            )
        if request.url.path == "/api/me/vouchers":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "walletEntitlementId": 5,
                            "code": "LAPTOP2M",
                            "discountType": "FIXED_AMOUNT",
                            "discountValue": 2000000,
                            "minimumSubtotal": {"amount": 15000000, "currency": "VND"},
                            "enabled": True,
                        },
                        {
                            "walletEntitlementId": 6,
                            "code": "TECH500K",
                            "discountType": "FIXED_AMOUNT",
                            "discountValue": 500000,
                            "minimumSubtotal": {"amount": 10000000, "currency": "VND"},
                            "enabled": True,
                        },
                    ]
                },
            )
        return httpx.Response(404)

    llm = ScriptedActionLLM(
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                tool_calls=[
                    ToolCall(
                        id="r1-search",
                        function=ToolFunction(
                            name="search_products",
                            arguments=json.dumps(
                                {
                                    "query": "laptop",
                                    "max_price": "18000000",
                                    "currency": "VND",
                                }
                            ),
                        ),
                    )
                ],
            ),
            finish_reason="tool_calls",
            model="mock",
        ),
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                tool_calls=[
                    ToolCall(
                        id="r2-preview",
                        function=ToolFunction(
                            name="preview_prices_with_vouchers",
                            arguments=json.dumps(
                                {
                                    "budget_vnd": "15000000",
                                    "items": [
                                        {
                                            "product_id": prod_1,
                                            "product_name": "Acer Swift 3 Office Laptop",
                                            "unit_price_vnd": "13500000",
                                        },
                                        {
                                            "product_id": prod_2,
                                            "product_name": "ASUS Vivobook 15 OLED Coding Laptop",
                                            "unit_price_vnd": "16500000",
                                        },
                                    ],
                                }
                            ),
                        ),
                    )
                ],
            ),
            finish_reason="tool_calls",
            model="mock",
        ),
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                content=(
                    "Với nhu cầu học lập trình và ngân sách 15 triệu:\n"
                    "- **ASUS Vivobook 15 OLED Coding Laptop**: giá gốc 16,500,000 VND, "
                    "áp mã **LAPTOP2M** giảm 2,000,000 VND còn **14,500,000 VND** "
                    "(vừa ngân sách).\n"
                    "- **Acer Swift 3 Office Laptop**: giá gốc 13,500,000 VND, "
                    "áp mã **TECH500K** giảm 500,000 VND còn **13,000,000 VND**.\n"
                    "Gợi ý chọn nhanh: [Ưu tiên RAM 16GB] | [Mỏng nhẹ pin lâu] | "
                    "[Thêm mẫu ASUS vào giỏ]"
                ),
            ),
            finish_reason="stop",
            model="mock",
        ),
    )

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            tools = create_product_tools(BackendProductProvider(client))
            register_shopping_action_tools(tools, backend_client=client)
            tok = REQUEST_AUTHORIZATION.set("Bearer student-jwt")
            try:
                response = await chat(
                    ChatRequest(
                        message=(
                            "Tôi muốn mua laptop học lập trình tầm 15 triệu, tư vấn giúp tôi "
                            "và tính xem áp voucher vào còn bao nhiêu?"
                        )
                    ),
                    ShoppingAgent(llm, tools=tools),
                )
            finally:
                REQUEST_AUTHORIZATION.reset(tok)
            assert response.catalog_verified is True
            # Cards follow the order the answer presents them (ASUS first).
            assert response.product_ids == [prod_2, prod_1]
            assert set(response.recommended_product_ids) == {prod_1, prod_2}
            assert "14,500,000 VND" in response.answer
            assert "⚠️" not in response.answer  # every amount comes from tool data
            assert response.pending_actions == []
            assert response.quick_replies == [
                "Ưu tiên RAM 16GB",
                "Mỏng nhẹ pin lâu",
                "Thêm mẫu ASUS vào giỏ",
            ]

    asyncio.run(_run())


def test_get_my_cart_reads_items_recommends_better_voucher_and_resolves_entitlement_id() -> None:
    import httpx

    from ai_service.agent.tools.shopping_actions import REQUEST_AUTHORIZATION

    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        assert request.headers.get("Authorization") == "Bearer cart-jwt"
        if request.url.path == "/api/me/cart":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": 401,
                            "productId": "11111111-1111-4111-8111-111111111111",
                            "variantId": "22222222-2222-4222-8222-222222222222",
                            "productName": "Acer Nitro 5\x00 " + ("Gaming " * 40),
                            "sku": "NITRO5-BLK",
                            "options": {"color": "Black", "ram": "16GB"},
                            "primaryImageUrl": None,
                            "unitPrice": {"amount": 10000000, "currency": "VND"},
                            "quantity": 1,
                            "selected": True,
                            "purchasable": True,
                            "availabilityReason": None,
                            "subtotal": {"amount": 10000000, "currency": "VND"},
                            "availability": {"availableQuantity": 8, "status": "IN_STOCK"},
                        }
                    ],
                    "totalItemCount": 1,
                    "selectedItemCount": 1,
                    "selectedTotalQuantity": 1,
                    "selectedSubtotal": {"amount": 10000000, "currency": "VND"},
                    "finalTotal": {"amount": 9900000, "currency": "VND"},
                    "voucherDiscount": {"amount": 100000, "currency": "VND"},
                    "voucher": {
                        "walletEntitlementId": 11,
                        "voucherId": 1,
                        "code": "SMALL100K",
                        "title": "100k off",
                        "discountType": "FIXED_AMOUNT",
                        "discountValue": 100000,
                        "maximumDiscount": None,
                        "calculationBase": {"amount": 10000000, "currency": "VND"},
                        "appliedDiscount": {"amount": 100000, "currency": "VND"},
                    },
                    "voucherSelectionClearedReason": None,
                },
            )
        if request.url.path == "/api/me/vouchers":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "walletEntitlementId": 11,
                            "code": "SMALL100K",
                            "discountType": "FIXED_AMOUNT",
                            "discountValue": 100000,
                            "minimumSubtotal": {"amount": 500000, "currency": "VND"},
                            "enabled": True,
                        },
                        {
                            "walletEntitlementId": 77,
                            "code": "BIGSAVE1M",
                            "discountType": "FIXED_AMOUNT",
                            "discountValue": 1000000,
                            "minimumSubtotal": {"amount": 8000000, "currency": "VND"},
                            "enabled": True,
                        },
                    ]
                },
            )
        return httpx.Response(404)

    llm = ScriptedActionLLM(
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                tool_calls=[
                    ToolCall(
                        id="cart-1",
                        function=ToolFunction(name="get_my_cart", arguments="{}"),
                    )
                ],
            ),
            finish_reason="tool_calls",
            model="mock",
        ),
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                tool_calls=[
                    ToolCall(
                        id="apply-1",
                        function=ToolFunction(
                            name="propose_apply_voucher",
                            arguments=json.dumps(
                                {"code": "BIGSAVE1M", "estimated_discount_vnd": "1000000"}
                            ),
                        ),
                    ),
                    ToolCall(
                        id="order-1",
                        function=ToolFunction(
                            name="propose_place_order",
                            arguments=json.dumps(
                                {"estimated_total_vnd": "9000000", "points_to_use": 0}
                            ),
                        ),
                    ),
                ],
            ),
            finish_reason="tool_calls",
            model="mock",
        ),
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                content=(
                    "Giỏ hàng đang có 1x Acer Nitro 5 (10,000,000 VND), hiện áp mã SMALL100K. "
                    "Bạn có mã BIGSAVE1M giảm 1,000,000 VND tốt hơn (còn 9,000,000 VND). "
                    "Vui lòng xác nhận bên dưới."
                ),
            ),
            finish_reason="stop",
            model="mock",
        ),
    )

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            tok = REQUEST_AUTHORIZATION.set("Bearer cart-jwt")
            try:
                direct = await registry.execute(
                    ToolCall(
                        id="direct-cart",
                        function=ToolFunction(name="get_my_cart", arguments="{}"),
                    )
                )
                assert direct.status == "ok"
                assert direct.data is not None
                assert len(direct.data.items) == 1
                assert len(direct.data.items[0].product_name) <= 200
                assert "\x00" not in direct.data.items[0].product_name
                assert direct.data.applied_voucher_code == "SMALL100K"
                assert direct.data.recommended_voucher_code == "BIGSAVE1M"
                assert direct.data.recommended_wallet_entitlement_id == 77
                assert direct.data.recommended_discount_vnd == Decimal("1000000")
                assert direct.data.estimated_total_after_best_voucher_vnd == Decimal("9000000")

                res = await chat(
                    ChatRequest(
                        message="Xem giỏ hàng của tôi, đổi sang voucher giảm nhiều nhất và đặt hàng"
                    ),
                    ShoppingAgent(llm, tools=registry),
                )
                assert res.catalog_verified is True
                assert len(res.pending_actions) == 2
                assert res.pending_actions[0].action_type == "APPLY_VOUCHER"
                assert res.pending_actions[0].payload == {"walletEntitlementId": 77}
                assert res.pending_actions[1].action_type == "PLACE_ORDER"
            finally:
                REQUEST_AUTHORIZATION.reset(tok)
        assert "/api/me/cart" in seen_paths

    asyncio.run(_run())


def test_get_my_cart_truncates_large_carts_and_handles_auth_arg_and_backend_errors() -> None:
    import httpx

    from ai_service.agent.tools.shopping_actions import REQUEST_AUTHORIZATION

    mode = {"status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        if mode["status"] == 401:
            return httpx.Response(401, json={"detail": "Unauthorized"})
        if mode["status"] == 500:
            return httpx.Response(500, json={"detail": "Internal error"})
        if mode["status"] == 202:
            return httpx.Response(200, content=b"not-json")
        many_items = [
            {
                "id": idx + 1,
                "productId": f"11111111-1111-4111-8111-{idx:012d}",
                "variantId": f"22222222-2222-4222-8222-{idx:012d}",
                "productName": f"Item {idx}",
                "sku": f"SKU-{idx}",
                "options": {},
                "unitPrice": {"amount": 100000, "currency": "VND"},
                "quantity": 1,
                "selected": True,
                "purchasable": True,
                "availabilityReason": None,
                "subtotal": {"amount": 100000, "currency": "VND"},
                "availability": {"availableQuantity": 5, "status": "IN_STOCK"},
            }
            for idx in range(12)
        ]
        return httpx.Response(
            200,
            json={
                "items": many_items,
                "totalItemCount": 12,
                "selectedItemCount": 12,
                "selectedTotalQuantity": 12,
                "selectedSubtotal": {"amount": 1200000, "currency": "VND"},
                "finalTotal": {"amount": 1200000, "currency": "VND"},
                "voucherDiscount": {"amount": 0, "currency": "VND"},
                "voucher": None,
                "voucherSelectionClearedReason": None,
            },
        )

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)

            # 1. Guest (no token) -> not_available
            guest_res = await registry.execute(
                ToolCall(id="g1", function=ToolFunction(name="get_my_cart", arguments="{}"))
            )
            assert guest_res.status == "not_available"

            tok = REQUEST_AUTHORIZATION.set("Bearer token")
            try:
                # 2. Rejects spoofed user_id extra argument
                bad_arg = await registry.execute(
                    ToolCall(
                        id="g2",
                        function=ToolFunction(
                            name="get_my_cart", arguments=json.dumps({"user_id": "999"})
                        ),
                    )
                )
                assert bad_arg.status == "error"
                assert bad_arg.error_code == "invalid_arguments"

                # 3. Truncates >10 cart items safely within 8 KiB budget
                trunc_res = await registry.execute(
                    ToolCall(
                        id="g3",
                        function=ToolFunction(
                            name="get_my_cart",
                            arguments=json.dumps({"include_best_voucher": False}),
                        ),
                    )
                )
                assert trunc_res.status == "ok"
                assert trunc_res.data is not None
                assert len(trunc_res.data.items) == 10
                assert trunc_res.data.items_truncated is True
                assert trunc_res.data.total_item_count == 12

                # 4. Backend 401 -> not_available
                mode["status"] = 401
                unauth_res = await registry.execute(
                    ToolCall(id="g4", function=ToolFunction(name="get_my_cart", arguments="{}"))
                )
                assert unauth_res.status == "not_available"

                # 5. Backend 500 -> backend_unavailable
                mode["status"] = 500
                err_res = await registry.execute(
                    ToolCall(id="g5", function=ToolFunction(name="get_my_cart", arguments="{}"))
                )
                assert err_res.status == "error"
                assert err_res.error_code == "backend_unavailable"

                # 6. Invalid Backend JSON -> invalid_result
                mode["status"] = 202
                bad_json_res = await registry.execute(
                    ToolCall(id="g6", function=ToolFunction(name="get_my_cart", arguments="{}"))
                )
                assert bad_json_res.status == "error"
                assert bad_json_res.error_code == "invalid_result"
            finally:
                REQUEST_AUTHORIZATION.reset(tok)

    asyncio.run(_run())


def test_voucher_gap_optimizer_and_cart_health_warnings() -> None:
    import httpx

    from ai_service.agent.tools.shopping_actions import REQUEST_AUTHORIZATION

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/me/cart":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": 1,
                            "productId": "11111111-1111-4111-8111-111111111111",
                            "variantId": "22222222-2222-4222-8222-222222222222",
                            "productName": "ASUS Vivobook 15",
                            "sku": "VIVO-15",
                            "options": {"ram": "16GB"},
                            "unitPrice": {"amount": 14200000, "currency": "VND"},
                            "quantity": 1,
                            "selected": True,
                            "purchasable": True,
                            "availabilityReason": None,
                            "subtotal": {"amount": 14200000, "currency": "VND"},
                            "availability": {"availableQuantity": 2, "status": "IN_STOCK"},
                        },
                        {
                            "id": 2,
                            "productId": "33333333-3333-4333-8333-333333333333",
                            "variantId": "44444444-4444-4444-8444-444444444444",
                            "productName": "Logitech MX Master 3S",
                            "sku": "MX-BLK",
                            "options": {"color": "Black"},
                            "unitPrice": {"amount": 2200000, "currency": "VND"},
                            "quantity": 1,
                            "selected": True,
                            "purchasable": False,
                            "availabilityReason": "PRODUCT_UNAVAILABLE",
                            "subtotal": None,
                            "availability": {"availableQuantity": 0, "status": "OUT_OF_STOCK"},
                        },
                        {
                            "id": 3,
                            "productId": "55555555-5555-4555-8555-555555555555",
                            "variantId": "66666666-6666-4666-8666-666666666666",
                            "productName": "Anker USB-C Cable",
                            "sku": "ANK-C",
                            "options": {},
                            "unitPrice": {"amount": 250000, "currency": "VND"},
                            "quantity": 4,
                            "selected": True,
                            "purchasable": False,
                            "availabilityReason": "INSUFFICIENT_STOCK",
                            "subtotal": None,
                            "availability": {"availableQuantity": 1, "status": "IN_STOCK"},
                        },
                    ],
                    "totalItemCount": 3,
                    "selectedItemCount": 3,
                    "selectedTotalQuantity": 6,
                    "selectedSubtotal": {"amount": 14200000, "currency": "VND"},
                    "finalTotal": {"amount": 14200000, "currency": "VND"},
                    "voucherDiscount": {"amount": 0, "currency": "VND"},
                    "voucher": None,
                    "voucherSelectionClearedReason": "MINIMUM_SUBTOTAL_NOT_MET",
                },
            )
        if request.url.path == "/api/me/vouchers":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "walletEntitlementId": 10,
                            "code": "NOW500K",
                            "discountType": "FIXED_AMOUNT",
                            "discountValue": 500000,
                            "minimumSubtotal": {"amount": 10000000, "currency": "VND"},
                            "enabled": True,
                        },
                        {
                            "walletEntitlementId": 20,
                            "code": "GIAM2TR",
                            "discountType": "FIXED_AMOUNT",
                            "discountValue": 2000000,
                            "minimumSubtotal": {"amount": 15000000, "currency": "VND"},
                            "enabled": True,
                        },
                        {
                            "walletEntitlementId": 21,
                            "code": "WORSE400K",
                            "discountType": "FIXED_AMOUNT",
                            "discountValue": 400000,
                            "minimumSubtotal": {"amount": 16000000, "currency": "VND"},
                            "enabled": True,
                        },
                        {
                            "walletEntitlementId": 22,
                            "code": "VIP3TR",
                            "discountType": "FIXED_AMOUNT",
                            "discountValue": 3000000,
                            "minimumSubtotal": {"amount": 20000000, "currency": "VND"},
                            "enabled": True,
                        },
                    ]
                },
            )
        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            tok = REQUEST_AUTHORIZATION.set("Bearer health-jwt")
            try:
                res = await registry.execute(
                    ToolCall(id="hc1", function=ToolFunction(name="get_my_cart", arguments="{}"))
                )
            finally:
                REQUEST_AUTHORIZATION.reset(tok)

        assert res.status == "ok" and res.data is not None
        data = res.data
        assert data.items[0].low_stock is True
        assert data.items[0].available_quantity == 2
        assert data.items[1].low_stock is False
        assert data.recommended_voucher_code == "NOW500K"
        assert data.recommended_discount_vnd == Decimal("500000")
        assert [
            (h.code, h.missing_amount_vnd, h.extra_savings_vnd) for h in data.next_tier_vouchers
        ] == [
            ("GIAM2TR", Decimal("800000"), Decimal("1500000")),
            ("VIP3TR", Decimal("5800000"), Decimal("2500000")),
        ]
        assert len(data.cart_warnings) == 4
        assert any("sắp hết hàng (chỉ còn 2" in w for w in data.cart_warnings)
        assert any("PRODUCT_UNAVAILABLE" in w for w in data.cart_warnings)
        assert any("chọn 4 nhưng kho chỉ còn 1" in w for w in data.cart_warnings)
        assert any("MINIMUM_SUBTOTAL_NOT_MET" in w for w in data.cart_warnings)

    asyncio.run(_run())


def test_extract_quick_replies_supports_inline_suffix_after_question() -> None:
    from ai_service.agent.service import extract_quick_replies

    inline = (
        "Bạn muốn tôi hỗ trợ thêm điều gì không? "
        "Gợi ý chọn nhanh: Tìm sạc 8 cổng khác | Mua chuột Logitech | Kiểm tra voucher"
    )
    assert extract_quick_replies(inline) == [
        "Tìm sạc 8 cổng khác",
        "Mua chuột Logitech",
        "Kiểm tra voucher",
    ]


def test_propose_express_checkout_bundles_add_voucher_and_order_in_one_call() -> None:
    import httpx

    from ai_service.agent.tools.shopping_actions import REQUEST_AUTHORIZATION

    variant_id = "44444444-4444-4444-8444-444444444444"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/me/vouchers"
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "walletEntitlementId": 66,
                        "code": "EXPRESS1M",
                        "discountType": "FIXED_AMOUNT",
                        "discountValue": 1000000,
                        "minimumSubtotal": {"amount": 5000000, "currency": "VND"},
                        "enabled": True,
                    }
                ]
            },
        )

    llm = ScriptedActionLLM(
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                tool_calls=[
                    ToolCall(
                        id="exp-1",
                        function=ToolFunction(
                            name="propose_express_checkout",
                            arguments=json.dumps(
                                {
                                    "product_variant_id": variant_id,
                                    "quantity": 1,
                                    "product_name": "Acer Nitro 5",
                                    "unit_price_vnd": "10000000",
                                    "note": "Giao nhanh",
                                }
                            ),
                        ),
                    )
                ],
            ),
            finish_reason="tool_calls",
            model="mock",
        ),
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                content="Đã chuẩn bị trọn gói mua nhanh Acer Nitro 5 còn 9,000,000 VND.",
            ),
            finish_reason="stop",
            model="mock",
        ),
    )

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            tok = REQUEST_AUTHORIZATION.set("Bearer express-jwt")
            try:
                res = await chat(
                    ChatRequest(message="Mua luôn Acer Nitro 5 đến bước thanh toán giúp tôi"),
                    ShoppingAgent(llm, tools=registry),
                )
            finally:
                REQUEST_AUTHORIZATION.reset(tok)

        assert res.catalog_verified is True
        assert [a.action_type for a in res.pending_actions] == [
            "ADD_TO_CART",
            "APPLY_VOUCHER",
            "PLACE_ORDER",
        ]
        assert res.pending_actions[0].payload == {"productVariantId": variant_id, "quantity": 1}
        assert res.pending_actions[1].payload == {"walletEntitlementId": 66}
        assert "9000000 VND" in res.pending_actions[2].summary
        assert res.pending_actions[2].payload["items"] == [
            {"productVariantId": variant_id, "quantity": 1}
        ]
        assert res.pending_actions[2].payload["voucher"] == {"walletEntitlementId": 66}

    asyncio.run(_run())
