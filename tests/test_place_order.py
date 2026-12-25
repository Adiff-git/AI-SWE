"""Place-order proposals: multi-item payload, COD auto-execute gate, points, checkout options."""

import asyncio
import json
from collections.abc import Sequence
from typing import Literal

import httpx
import pytest

from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.schemas import ChatRequest
from ai_service.agent.service import chat, recent_user_messages
from ai_service.agent.tools.registry import ToolRegistry
from ai_service.agent.tools.shopping_actions import (
    REQUEST_AUTHORIZATION,
    REQUEST_USER_MESSAGES,
    explicit_order_intent,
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

VARIANT_A = "44444444-4444-4444-8444-444444444444"
VARIANT_B = "55555555-5555-4555-8555-555555555555"


class ScriptedLLM:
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


def _tool_call_reply(name: str, args: dict[str, object]) -> ToolLLMResponse:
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


def _final(text: str = "Xong.") -> ToolLLMResponse:
    return ToolLLMResponse(
        message=ToolAssistantMessage(role="assistant", content=text),
        finish_reason="stop",
        model="mock",
    )


ORDER_ARGS: dict[str, object] = {
    "items": [
        {
            "product_variant_id": VARIANT_A,
            "quantity": 1,
            "product_name": "Acer Nitro 5",
            "unit_price_vnd": "10000000",
        },
        {
            "product_variant_id": VARIANT_B,
            "quantity": 2,
            "product_name": "Chuột Logitech",
            "unit_price_vnd": "500000",
        },
    ],
    "payment_method_code": "COD",
    "points_to_use": 100000,
    "place_immediately": True,
}


CATALOG = {
    "Acer Nitro 5": ("p1", VARIANT_A),
    "Chuột Logitech": ("p2", VARIANT_B),
}


def _catalog_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/products":
        q = request.url.params.get("q", "")
        hits = [
            {"id": pid, "name": f"{name} bản đặc biệt", "representativeVariantId": vid}
            for name, (pid, vid) in CATALOG.items()
            if name.lower() in q.lower()
        ]
        return httpx.Response(200, json={"items": hits})
    for _name, (pid, vid) in CATALOG.items():
        if request.url.path == f"/api/products/{pid}":
            return httpx.Response(200, json={"variants": [{"id": vid}]})
    return httpx.Response(200, json={"items": []})


def _with_catalog(other):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/products"):
            return _catalog_handler(request)
        return other(request)

    return handler


def _place_order(
    message: str,
    args: dict[str, object] | None = None,
    *,
    history: list[dict[str, str]] | None = None,
    handler=None,
):
    llm = ScriptedLLM(_tool_call_reply("propose_place_order", args or ORDER_ARGS), _final())

    async def _run():
        client = httpx.AsyncClient(
            base_url="http://backend.test",
            transport=httpx.MockTransport(
                _with_catalog(handler or (lambda r: httpx.Response(200, json={"items": []})))
            ),
        )
        async with client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            request = ChatRequest(message=message, history=history or [])
            auth = REQUEST_AUTHORIZATION.set("Bearer jwt")
            msgs = REQUEST_USER_MESSAGES.set(recent_user_messages(request))
            try:
                return await chat(request, ShoppingAgent(llm, tools=registry))
            finally:
                REQUEST_USER_MESSAGES.reset(msgs)
                REQUEST_AUTHORIZATION.reset(auth)

    return asyncio.run(_run())


@pytest.mark.parametrize(
    "text",
    [
        "Đặt sản phẩm này bằng COD, tạo đơn luôn nhé",
        "chốt luôn đơn này",
        "Đặt hàng ngay giúp mình",
        "mua luôn cái laptop đó",
    ],
)
def test_explicit_order_intent_accepts_immediate_requests(text: str) -> None:
    assert explicit_order_intent((text,)) is True


@pytest.mark.parametrize(
    "text",
    [
        "Đặt hàng giúp mình",
        "Đừng đặt luôn, để mình xem lại",
        "chưa đặt ngay đâu",
        "Tư vấn laptop dưới 15 triệu",
        "",
    ],
)
def test_explicit_order_intent_rejects_other_text(text: str) -> None:
    assert explicit_order_intent((text,)) is False


def test_explicit_order_intent_only_looks_at_current_and_previous_user_turn() -> None:
    assert explicit_order_intent(("COD", "đặt luôn", "không liên quan")) is True
    assert explicit_order_intent(("COD", "xin chào", "đặt luôn")) is False


def test_place_order_carries_items_points_and_auto_executes_cod_when_asked() -> None:
    res = _place_order("Đặt luôn 2 món này bằng COD, địa chỉ mặc định, dùng 100000 điểm")
    action = res.pending_actions[0]
    assert action.action_type == "PLACE_ORDER"
    assert action.payload == {
        "items": [
            {"productVariantId": VARIANT_A, "quantity": 1},
            {"productVariantId": VARIANT_B, "quantity": 2},
        ],
        "addressId": None,
        "paymentMethodId": None,
        "paymentMethodCode": "COD",
        "pointsToUse": 100000,
        "note": None,
        "autoExecute": True,
    }
    assert "2 sản phẩm" in action.summary and "11000000" in action.summary


def test_place_order_not_auto_without_customer_asking_to_order_now() -> None:
    res = _place_order("Đặt hàng giúp mình")
    assert res.pending_actions[0].payload["autoExecute"] is False


def test_place_order_intent_can_come_from_previous_user_turn() -> None:
    history = [
        {"role": "user", "content": "đặt luôn nhé"},
        {"role": "assistant", "content": "Bạn muốn dùng bao nhiêu điểm?"},
    ]
    res = _place_order("dùng 100000 điểm, COD", history=history)
    assert res.pending_actions[0].payload["autoExecute"] is True


def test_model_claim_alone_cannot_auto_place_vnpay_or_item_less_orders() -> None:
    vnpay = _place_order("đặt luôn", {**ORDER_ARGS, "payment_method_code": "VNPAY"})
    assert vnpay.pending_actions[0].payload["autoExecute"] is False
    no_items = _place_order("đặt luôn", {k: v for k, v in ORDER_ARGS.items() if k != "items"})
    assert no_items.pending_actions[0].payload["autoExecute"] is False


def test_points_to_use_is_required_so_the_model_must_ask() -> None:
    args = {k: v for k, v in ORDER_ARGS.items() if k != "points_to_use"}
    res = _place_order("đặt luôn bằng COD", args)
    assert res.pending_actions == []


def test_place_order_applies_best_voucher_to_the_whole_order_subtotal() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/me/vouchers"
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "walletEntitlementId": 9,
                        "code": "BIG",
                        "discountType": "FIXED_AMOUNT",
                        "discountValue": 700000,
                        "minimumSubtotal": {"amount": 10500000, "currency": "VND"},
                        "enabled": True,
                    }
                ]
            },
        )

    res = _place_order("đặt hàng", {**ORDER_ARGS, "use_best_voucher": True}, handler=handler)
    payload = res.pending_actions[0].payload
    assert payload["voucher"] == {"walletEntitlementId": 9}
    assert "10300000" in res.pending_actions[0].summary


def test_get_checkout_options_returns_default_address_first_methods_points_and_shipping() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/store":
            assert request.headers["Authorization"] == "Bearer jwt"
        body = {
            "/api/me/addresses": [
                {"id": 6, "addressText": "B", "recipientName": "An", "isDefault": False},
                {"id": 5, "addressText": "A", "recipientName": "An", "isDefault": True},
            ],
            "/api/me/payment-methods": [
                {"id": 1, "code": "COD", "name": "Thanh toán khi nhận hàng"},
                {"id": 2, "code": "VNPAY", "name": "VNPAY"},
            ],
            "/api/me/points": {"balanceVnd": 8945000},
            "/api/store": {"shippingFee": 45000},
        }[request.url.path]
        return httpx.Response(200, json=body)

    async def _run():
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            token = REQUEST_AUTHORIZATION.set("Bearer jwt")
            try:
                return await registry.execute(
                    ToolCall(
                        id="x", function=ToolFunction(name="get_checkout_options", arguments="{}")
                    )
                )
            finally:
                REQUEST_AUTHORIZATION.reset(token)

    result = asyncio.run(_run())
    assert result.status == "ok"
    data = result.data.model_dump()
    assert [a["id"] for a in data["addresses"]] == [5, 6]
    assert data["addresses"][0]["is_default"] is True
    assert [m["code"] for m in data["payment_methods"]] == ["COD", "VNPAY"]
    assert data["points_balance_vnd"] == 8945000
    assert data["shipping_fee_vnd"] == 45000


def test_get_checkout_options_is_not_available_for_guests() -> None:
    async def _run():
        async with httpx.AsyncClient(
            base_url="http://backend.test",
            transport=httpx.MockTransport(lambda r: httpx.Response(401)),
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            return await registry.execute(
                ToolCall(id="x", function=ToolFunction(name="get_checkout_options", arguments="{}"))
            )

    assert asyncio.run(_run()).status == "not_available"


def test_wrong_variant_id_is_repaired_from_the_product_name() -> None:
    args = {
        **ORDER_ARGS,
        "items": [
            {
                "product_variant_id": "99999999-9999-4999-8999-999999999999",
                "quantity": 1,
                "product_name": "Acer Nitro 5",
                "unit_price_vnd": "10000000",
            }
        ],
    }
    res = _place_order("đặt luôn", args, handler=_catalog_handler)
    assert res.pending_actions[0].payload["items"] == [
        {"productVariantId": VARIANT_A, "quantity": 1}
    ]


def test_wrong_id_for_a_variant_named_product_yields_no_proposal() -> None:
    wrong = {
        **ORDER_ARGS["items"][0],  # type: ignore[index]
        "product_variant_id": "99999999-9999-4999-8999-999999999999",
        "product_name": "Acer Nitro 5 RAM 8GB",
    }
    res = _place_order("đặt luôn", {**ORDER_ARGS, "items": [wrong]}, handler=_catalog_handler)
    assert res.pending_actions == []


def test_variant_suffix_in_name_does_not_block_a_valid_order() -> None:
    item = {**ORDER_ARGS["items"][0], "product_name": "Acer Nitro 5 RAM 8GB"}  # type: ignore[index]
    res = _place_order("đặt hàng", {**ORDER_ARGS, "items": [item]}, handler=_catalog_handler)
    assert res.pending_actions[0].payload["items"] == [
        {"productVariantId": VARIANT_A, "quantity": 1}
    ]


def test_product_not_found_by_name_is_left_for_the_backend_to_judge() -> None:
    item = {**ORDER_ARGS["items"][0], "product_name": "Tên rất lạ không có"}  # type: ignore[index]
    res = _place_order("đặt hàng", {**ORDER_ARGS, "items": [item]}, handler=_catalog_handler)
    assert res.pending_actions[0].payload["items"][0]["productVariantId"] == VARIANT_A


def test_cart_reference_without_a_cart_item_sends_the_model_back_to_the_cart() -> None:
    def cart(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/me/cart":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"productName": "Sony Foldable", "variantId": VARIANT_B, "quantity": 2}
                    ]
                },
            )
        return httpx.Response(200, json={"items": []})

    only_a = {**ORDER_ARGS, "items": [ORDER_ARGS["items"][0]]}  # type: ignore[index]
    res = _place_order("đặt acer cùng với tai nghe sony trong giỏ hàng", only_a, handler=cart)
    assert res.pending_actions == []
    with_cart = _place_order(
        "đặt acer cùng với tai nghe sony trong giỏ hàng", ORDER_ARGS, handler=cart
    )
    assert len(with_cart.pending_actions) == 1
