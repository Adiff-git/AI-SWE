"""Chat checkout never defaults address, payment, points or voucher; cards and prices follow
what the answer actually says."""

import asyncio
import json
from decimal import Decimal
from typing import Any

import httpx

from ai_service.agent.conversation import AgentResult
from ai_service.agent.service import (
    build_chat_response,
    extract_vnd_amounts,
    find_unverified_amounts,
    select_recommended_product_ids,
)
from ai_service.agent.tools.registry import ToolRegistry
from ai_service.agent.tools.schemas import (
    CheckoutOptionsData,
    PendingActionData,
    Price,
    Product,
    ProductDetailsData,
    ProductSearchData,
    ToolResult,
)
from ai_service.agent.tools.shopping_actions import (
    REQUEST_AUTHORIZATION,
    REQUEST_USER_MESSAGES,
    register_shopping_action_tools,
)
from ai_service.integrations.llm import ToolCall, ToolFunction

VARIANT = "44444444-4444-4444-8444-444444444444"
ITEM = {
    "product_variant_id": VARIANT,
    "quantity": 1,
    "product_name": "Tên rất lạ không có",
    "unit_price_vnd": "10000000",
}
VOUCHERS = {
    "items": [
        {
            "walletEntitlementId": 9,
            "code": "DEMO_PERCENT",
            "discountType": "PERCENTAGE",
            "discountValue": 10,
            "maximumDiscount": {"amount": 300000, "currency": "VND"},
            "minimumSubtotal": {"amount": 500000, "currency": "VND"},
            "enabled": True,
        }
    ]
}
BODIES: dict[str, Any] = {
    "/api/me/addresses": [
        {"id": 5, "addressText": "1 Lê Lợi, Q1", "recipientName": "An", "isDefault": True}
    ],
    "/api/me/payment-methods": [
        {"id": 1, "code": "COD", "name": "Thanh toán khi nhận hàng"},
        {"id": 2, "code": "VNPAY", "name": "VNPAY"},
    ],
    "/api/me/points": {"balanceVnd": 50000},
    "/api/store": {"shippingFee": 30000},
    "/api/me/vouchers": VOUCHERS,
    "/api/me/cart": {
        "items": [
            {
                "id": 1,
                "productId": "p1",
                "variantId": VARIANT,
                "productName": "Asus VivoBook",
                "quantity": 2,
                "selected": False,
                "unitPrice": {"amount": 10000000, "currency": "VND"},
                "subtotal": {"amount": 20000000, "currency": "VND"},
                "availability": {"status": "IN_STOCK", "availableQuantity": 50},
            },
            {
                "id": 2,
                "productId": "p2",
                "variantId": "55555555-5555-4555-8555-555555555555",
                "productName": "Ốp lưng S8",
                "quantity": 3,
                "selected": False,
                "purchasable": False,
                "unitPrice": {"amount": 300000, "currency": "VND"},
                "availability": {"status": "OUT_OF_STOCK", "availableQuantity": 0},
            },
        ],
        "selectedSubtotal": {"amount": 0, "currency": "VND"},
    },
}


def _handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.startswith("/api/products"):
        return httpx.Response(200, json={"items": []})
    return httpx.Response(200, json=BODIES[request.url.path])


def _run_tool(name: str, args: dict[str, object], *messages: str) -> ToolResult:
    async def _go() -> ToolResult:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(_handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            auth = REQUEST_AUTHORIZATION.set("Bearer jwt")
            said = REQUEST_USER_MESSAGES.set(messages)
            try:
                return await registry.execute(
                    ToolCall(id="c1", function=ToolFunction(name=name, arguments=json.dumps(args)))
                )
            finally:
                REQUEST_USER_MESSAGES.reset(said)
                REQUEST_AUTHORIZATION.reset(auth)

    return asyncio.run(_go())


def test_order_with_nothing_chosen_asks_for_every_checkout_detail() -> None:
    result = _run_tool("propose_place_order", {"items": [ITEM]}, "Đặt hàng giúp mình")
    assert isinstance(result.data, CheckoutOptionsData)
    assert result.data.missing_choices == ["address", "payment_method", "points", "voucher"]
    assert result.data.best_voucher_code == "DEMO_PERCENT"
    assert result.data.best_voucher_discount_vnd == Decimal(300000)
    assert result.data.instruction is not None and "CHƯA đặt đơn" in result.data.instruction
    assert [a.label for a in result.data.addresses] == ["An · 1 Lê Lợi, Q1"]


def test_model_cannot_fill_in_the_default_address_or_payment_on_its_own() -> None:
    args = {
        "items": [ITEM],
        "address_id": 5,
        "payment_method_code": "COD",
        "points_to_use": 0,
        "skip_voucher": True,
    }
    # The customer only talked about points and the voucher.
    result = _run_tool("propose_place_order", args, "không dùng điểm, không cần voucher")
    assert isinstance(result.data, CheckoutOptionsData)
    assert result.data.missing_choices == ["address", "payment_method"]


def test_asking_about_vouchers_or_points_is_not_a_decision() -> None:
    args = {
        "items": [ITEM],
        "address_id": 5,
        "payment_method_code": "COD",
        "points_to_use": 0,
        "use_best_voucher": True,
    }
    result = _run_tool(
        "propose_place_order",
        args,
        "giao tới địa chỉ mặc định, COD",
        "voucher nào tốt nhất cho giỏ này? mình có bao nhiêu điểm?",
    )
    assert isinstance(result.data, CheckoutOptionsData)
    assert result.data.missing_choices == ["points", "voucher"]


def test_unknown_saved_address_id_is_rejected() -> None:
    args = {
        "items": [ITEM],
        "address_id": 77,
        "payment_method_code": "COD",
        "points_to_use": 0,
        "skip_voucher": True,
    }
    said = "giao tới địa chỉ cũ, COD, không dùng điểm, không voucher"
    result = _run_tool("propose_place_order", args, said)
    assert isinstance(result.data, CheckoutOptionsData)
    assert result.data.missing_choices == ["address"]


def test_new_address_from_chat_is_carried_for_confirmation() -> None:
    args = {
        "items": [ITEM],
        "new_address": {
            "recipient_name": "Bình",
            "recipient_phone": "0901234567",
            "address_text": "12 Nguyễn Huệ, Quận 1, TP.HCM",
        },
        "payment_method_code": "VNPAY",
        "points_to_use": 50000,
        "use_best_voucher": True,
    }
    said = (
        "giao về 12 Nguyễn Huệ, Quận 1, tên Bình 0901234567, VNPAY, dùng hết điểm, áp mã tốt nhất"
    )
    result = _run_tool("propose_place_order", args, said)
    assert isinstance(result.data, PendingActionData)
    payload = result.data.payload
    assert payload["addressId"] is None
    assert payload["newAddress"] == {
        "recipientName": "Bình",
        "recipientPhone": "0901234567",
        "addressText": "12 Nguyễn Huệ, Quận 1, TP.HCM",
    }
    assert payload["voucher"] == {"walletEntitlementId": 9}
    details = payload["details"]
    assert details["addressIsNew"] is True
    assert details["paymentMethod"] == "VNPAY"
    assert details["voucherDiscountVnd"] == "300000"
    assert details["pointsToUse"] == 50000
    assert details["estimatedTotalVnd"] == "9680000"  # incl. 30.000 shipping


def test_new_address_needs_a_valid_vietnamese_phone_number() -> None:
    args = {
        "items": [ITEM],
        "new_address": {
            "recipient_name": "Bình",
            "recipient_phone": "12345",
            "address_text": "12 Nguyễn Huệ, Quận 1",
        },
        "payment_method_code": "COD",
        "points_to_use": 0,
        "skip_voucher": True,
    }
    said = "giao về 12 Nguyễn Huệ, COD, không dùng điểm, không dùng voucher"
    result = _run_tool("propose_place_order", args, said)
    # Asked again (not a hard error) so the model can collect the missing part.
    assert isinstance(result.data, CheckoutOptionsData)
    assert result.data.missing_choices == ["address"]
    assert result.data.instruction is not None and "SĐT 10 số" in result.data.instruction


def test_cart_voucher_is_priced_on_in_stock_lines_when_nothing_is_selected() -> None:
    result = _run_tool("get_my_cart", {}, "voucher nào tốt nhất cho giỏ này?")
    data = result.data
    assert data is not None
    dumped = data.model_dump()
    assert dumped["voucher_basis"] == "purchasable_items"
    assert dumped["purchasable_subtotal_vnd"] == Decimal(20000000)
    assert dumped["recommended_voucher_code"] == "DEMO_PERCENT"
    assert dumped["recommended_discount_vnd"] == Decimal(300000)
    assert dumped["estimated_total_after_best_voucher_vnd"] == Decimal(19700000)


def _product(pid: str, name: str, amount: int = 10_000_000) -> Product:
    return Product(product_id=pid, name=name, price=Price(amount=Decimal(amount), currency="VND"))


SEARCH = ToolResult(
    tool_call_id="s1",
    name="search_products",
    status="ok",
    source="backend",
    data=ProductSearchData(
        products=[
            _product("chromebook", "2021 Newest Acer X360 Chromebook Spin 2-in-1 Convertible"),
            _product("nitro", "Acer Nitro 5 Gaming Laptop, 10th Gen Intel Core i5-10300H"),
            _product("pavilion", 'HP Pavilion Laptop, 15.6" Full HD IPS Touchscreen, i5-1035G1'),
        ]
    ),
)


def test_cards_follow_short_product_names_in_the_answer() -> None:
    details = ToolResult(
        tool_call_id="d1",
        name="get_product_details",
        status="ok",
        source="backend",
        data=ProductDetailsData(product=SEARCH.data.products[0]),  # type: ignore[union-attr]
    )
    answer = "So sánh HP Pavilion i5 và Acer Nitro 5: Pavilion có RAM 12GB, Nitro có GTX 1650 Ti."
    assert select_recommended_product_ids(answer, (SEARCH, details)) == ["pavilion", "nitro"]


def test_amounts_are_parsed_from_vietnamese_prose() -> None:
    text = "Giá 10.000.000 ₫, khoảng trên 13 triệu, phụ kiện 500k, ship 30.000đ"
    assert extract_vnd_amounts(text) == [
        Decimal(10000000),
        Decimal(30000),
        Decimal(13000000),
        Decimal(500000),
    ]


def test_invented_price_is_flagged_but_catalog_and_budget_math_are_not() -> None:
    answer = (
        "Nitro 5 giá 10.000.000 ₫, 2 máy là 20 triệu, còn dư 5 triệu; Pavilion khoảng 13 triệu."
    )
    unverified = find_unverified_amounts(answer, (SEARCH,), ("laptop dưới 15 triệu",))
    assert unverified == [Decimal(13000000)]


def test_unverified_price_gets_a_visible_warning() -> None:
    result = AgentResult(
        answer="Pavilion khoảng trên 13 triệu, Nitro 5 giá 10.000.000 ₫.",
        session_id=None,
        catalog_verified=True,
        catalog_evidence=(SEARCH,),
    )
    response = build_chat_response(result, context_texts=("laptop dưới 15 triệu",))
    assert "chưa khớp dữ liệu cửa hàng (13.000.000 ₫)" in response.answer
    clean = build_chat_response(
        AgentResult(
            answer="Nitro 5 giá 10.000.000 ₫.",
            session_id=None,
            catalog_verified=True,
            catalog_evidence=(SEARCH,),
        )
    )
    assert "⚠️" not in clean.answer


class _ScriptedLLM:
    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.seen: list[list[Any]] = []

    async def complete(self, messages: Any) -> Any:
        raise AssertionError("Tool mode expected")

    async def complete_with_tools(self, messages: Any, tools: Any, *, tool_choice: str = "auto"):
        self.seen.append(list(messages))
        return self.replies.pop(0)


def _text(content: str) -> Any:
    from ai_service.integrations.llm import ToolAssistantMessage, ToolLLMResponse

    return ToolLLMResponse(
        message=ToolAssistantMessage(role="assistant", content=content),
        finish_reason="stop",
        model="mock",
    )


def _call(name: str, args: dict[str, object]) -> Any:
    from ai_service.integrations.llm import ToolAssistantMessage, ToolLLMResponse

    return ToolLLMResponse(
        message=ToolAssistantMessage(
            role="assistant",
            tool_calls=[
                ToolCall(id="t1", function=ToolFunction(name=name, arguments=json.dumps(args)))
            ],
        ),
        finish_reason="tool_calls",
        model="mock",
    )


def test_answer_that_asks_to_confirm_without_a_card_is_sent_back_for_the_tool_call() -> None:
    from ai_service.agent.orchestrator import ACTION_CARD_RETRY_HINT, ShoppingAgent
    from ai_service.agent.schemas import ChatRequest
    from ai_service.agent.service import chat

    llm = _ScriptedLLM(
        _text("Đã đổi địa chỉ. Bạn bấm Xác nhận để đặt hàng nhé."),
        _call(
            "propose_add_to_cart",
            {"product_variant_id": VARIANT, "quantity": 1, "product_name": "Chuột HP"},
        ),
        _text("Bạn bấm Xác nhận để thêm chuột vào giỏ."),
    )
    registry = register_shopping_action_tools(ToolRegistry())
    response = asyncio.run(
        chat(ChatRequest(message="thêm chuột HP vào giỏ"), ShoppingAgent(llm, tools=registry))
    )
    assert [a.action_type for a in response.pending_actions] == ["ADD_TO_CART"]
    assert any(
        getattr(m, "role", None) == "system" and m.content == ACTION_CARD_RETRY_HINT
        for m in llm.seen[1]
    )
    assert "thêm chuột vào giỏ" in response.answer


def test_answer_without_a_confirm_cue_is_not_retried() -> None:
    from ai_service.agent.orchestrator import ShoppingAgent
    from ai_service.agent.schemas import ChatRequest
    from ai_service.agent.service import chat

    llm = _ScriptedLLM(_text("Bạn muốn giao tới địa chỉ nào?"))
    registry = register_shopping_action_tools(ToolRegistry())
    response = asyncio.run(
        chat(ChatRequest(message="đặt hàng"), ShoppingAgent(llm, tools=registry))
    )
    assert response.pending_actions == [] and len(llm.seen) == 1


def test_order_lines_are_priced_from_the_backend_cart_when_the_model_omits_prices() -> None:
    args = {
        "items": [{"product_variant_id": VARIANT, "quantity": 2, "product_name": "Asus VivoBook"}],
        "address_id": 5,
        "payment_method_code": "COD",
        "points_to_use": 0,
        "skip_voucher": True,
    }
    said = "giao tới địa chỉ mặc định, COD, không dùng điểm, không dùng voucher"
    result = _run_tool("propose_place_order", args, said)
    assert isinstance(result.data, PendingActionData)
    assert result.data.payload["details"]["subtotalVnd"] == "20000000"
    assert result.data.payload["details"]["estimatedTotalVnd"] == "20030000"


def test_unpriced_line_outside_the_cart_asks_the_model_for_the_price() -> None:
    args = {
        "items": [
            {
                "product_variant_id": "99999999-9999-4999-8999-999999999999",
                "quantity": 1,
                "product_name": "Tên rất lạ không có",
            }
        ],
        "address_id": 5,
        "payment_method_code": "COD",
        "points_to_use": 0,
        "skip_voucher": True,
    }
    result = _run_tool("propose_place_order", args, "giao tới địa chỉ mặc định, COD")
    assert isinstance(result.data, CheckoutOptionsData)
    assert result.data.instruction is not None and "thiếu đơn giá" in result.data.instruction


def test_verbal_confirmation_request_without_a_card_is_also_retried() -> None:
    from ai_service.agent.orchestrator import _promises_missing_card

    assert _promises_missing_card("Đặt 3 món, COD, đúng không? Bạn vui lòng xác nhận nhé.", [])
    assert _promises_missing_card("Nếu vậy tôi sẽ tiến hành đặt cho bạn.", [])
    assert not _promises_missing_card("Bạn muốn dùng bao nhiêu điểm?", [])


def test_saved_address_named_in_chat_is_used_even_without_an_id() -> None:
    args = {
        "items": [ITEM],
        "payment_method_code": "COD",
        "points_to_use": 0,
        "skip_voucher": True,
    }
    result = _run_tool(
        "propose_place_order",
        args,
        "Giao tới 1 Lê Lợi",
        "COD, không dùng điểm, không dùng voucher",
    )
    assert isinstance(result.data, PendingActionData)
    assert result.data.payload["addressId"] == 5
    assert result.data.payload["details"]["address"] == "An · 1 Lê Lợi, Q1"


def test_choices_from_earlier_turns_still_count() -> None:
    from ai_service.agent.schemas import ChatRequest
    from ai_service.agent.service import recent_user_messages

    history: list[dict[str, str]] = []
    for text in ["COD", *(f"tin {i}" for i in range(8))]:
        history += [{"role": "user", "content": text}, {"role": "assistant", "content": "ok"}]
    request = ChatRequest(message="giao tới nhà", history=history[-20:])
    said = recent_user_messages(request)
    assert said[0] == "giao tới nhà" and said[-1] == "COD"


def test_cart_in_stock_items_orders_the_real_purchasable_cart_lines() -> None:
    args = {
        "cart_in_stock_items": True,
        "address_id": 5,
        "payment_method_code": "COD",
        "points_to_use": 0,
        "skip_voucher": True,
    }
    said = "đặt các món còn hàng trong giỏ, giao tới địa chỉ mặc định, COD, không dùng điểm, "
    said += "không dùng voucher"
    result = _run_tool("propose_place_order", args, said)
    assert isinstance(result.data, PendingActionData)
    # The out-of-stock case is left out; ids and prices come from the cart.
    assert result.data.payload["items"] == [{"productVariantId": VARIANT, "quantity": 2}]
    assert result.data.payload["details"]["subtotalVnd"] == "20000000"


def test_saved_address_sent_as_new_is_mapped_back_to_the_saved_entry() -> None:
    args = {
        "items": [ITEM],
        "new_address": {"address_text": "1 Lê Lợi, Quận 1"},
        "payment_method_code": "COD",
        "points_to_use": 0,
        "skip_voucher": True,
    }
    said = "giao tới 1 Lê Lợi, COD, không dùng điểm, không dùng voucher"
    result = _run_tool("propose_place_order", args, said)
    assert isinstance(result.data, PendingActionData)
    assert result.data.payload["addressId"] == 5
    assert "newAddress" not in result.data.payload


def test_comparison_cards_cover_every_named_brand() -> None:
    from ai_service.agent.service import select_recommended_product_ids
    from ai_service.agent.tools.schemas import ProductSearchData

    def product(pid: str, name: str) -> dict[str, object]:
        return {"product_id": pid, "name": name}

    data = ProductSearchData.model_validate(
        {
            "products": [
                product("hp1", "HP Pavilion Laptop 15.6 i5"),
                product("hp2", "2020 HP Pavilion 15.6 2-in-1"),
                product("hp3", "HP Pavilion x360 14"),
                product("ac1", "Acer Nitro 5 Gaming Laptop"),
            ],
        },
        strict=False,
    )
    evidence = [
        ToolResult(
            tool_call_id="c1", name="search_products", status="ok", source="backend", data=data
        )
    ]
    answer = "HP Pavilion giá 10.000.000 VND; Acer Nitro 5 mạnh hơn, HP Pavilion x360 nhỏ gọn."
    picked = select_recommended_product_ids(answer, evidence)
    assert "ac1" in picked and picked[0].startswith("hp") and len(picked) == 3


def _history_request(*turns: str, message: str) -> Any:
    from ai_service.agent.schemas import ChatRequest

    roles = ["user", "assistant"] * len(turns)
    return ChatRequest(
        message=message,
        history=[{"role": r, "content": t} for r, t in zip(roles, turns, strict=False)],
    )


ASKED_PAYMENT_AND_VOUCHER = (
    "Bạn vui lòng xác nhận:\n"
    "- Phương thức thanh toán: COD hay VNPAY?\n"
    "- Có dùng voucher DEMO_PERCENT giảm 300.000 VND không?"
)


def test_bare_yes_to_the_voucher_question_counts_as_a_voucher_decision() -> None:
    from ai_service.agent.service import recent_user_messages

    request = _history_request("Đặt hàng giúp mình", ASKED_PAYMENT_AND_VOUCHER, message="có")
    said = recent_user_messages(request)
    assert said[:2] == ("có", "Đặt hàng giúp mình")  # latest-intent slices unchanged
    assert said[-1] == "dùng voucher tốt nhất"


def test_bare_yes_after_voucher_question_stops_the_repeat_and_asks_only_payment() -> None:
    from ai_service.agent.service import recent_user_messages

    request = _history_request(
        "Đặt hàng giúp mình",
        "Bạn muốn giao tới địa chỉ nào?",
        "Giao tới 1 Lê Lợi",
        ASKED_PAYMENT_AND_VOUCHER,
        message="có",
    )
    args = {"items": [ITEM], "address_id": 5, "points_to_use": 0, "use_best_voucher": True}
    result = _run_tool(
        "propose_place_order", args, *recent_user_messages(request), "không dùng điểm"
    )
    assert isinstance(result.data, CheckoutOptionsData)
    assert result.data.missing_choices == ["payment_method"]


def test_bare_no_maps_to_skipping_and_unclear_replies_are_not_guessed() -> None:
    from ai_service.agent.service import _expand_short_reply

    assert _expand_short_reply("không cần", ASKED_PAYMENT_AND_VOUCHER) == "không dùng voucher"
    assert _expand_short_reply("ok nhé", "Bạn có muốn dùng 50.000 điểm không?") == (
        "dùng tối đa điểm"
    )
    # Two yes/no questions at once: ambiguous, so nothing is assumed.
    both = "Có dùng voucher không?\nCó dùng điểm không?"
    assert _expand_short_reply("có", both) is None
    # Payment is not a yes/no question, and longer replies are left to the model.
    assert _expand_short_reply("có", "Bạn thanh toán COD hay VNPAY?") is None
    assert (
        _expand_short_reply("có chứ, nhưng giao buổi tối giúp mình", ASKED_PAYMENT_AND_VOUCHER)
        is None
    )


def test_saved_address_named_in_an_earlier_turn_is_kept_after_a_short_reply() -> None:
    args = {
        "items": [ITEM],
        "payment_method_code": "COD",
        "points_to_use": 0,
        "use_best_voucher": True,
    }
    result = _run_tool(
        "propose_place_order",
        args,
        "COD",
        "dùng voucher tốt nhất",
        "Giao tới 1 Lê Lợi, không dùng điểm",
    )
    assert isinstance(result.data, PendingActionData)
    assert result.data.payload["addressId"] == 5
