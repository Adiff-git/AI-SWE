"""Tests for the read-only get_my_orders tool."""

import asyncio
import json
from decimal import Decimal

import httpx

from ai_service.agent.tools.registry import ToolRegistry
from ai_service.agent.tools.shopping_actions import (
    REQUEST_AUTHORIZATION,
    register_shopping_action_tools,
)
from ai_service.integrations.llm import ToolCall, ToolFunction


def _order(idx: int, status: str = "SHIPPING") -> dict:
    return {
        "id": idx,
        "orderNumber": f"ORD-{idx}",
        "placedAt": "2026-12-10T08:00:00.000000Z",
        "status": status,
        "payableTotal": {"amount": 9730000, "currency": "VND"},
        "itemCount": 4,
        "itemPreview": [
            {
                "id": 1,
                "productNameSnapshot": "Acer Nitro 5\x00 Gaming",
                "variantSkuSnapshot": "NITRO5",
                "variantOptionsSnapshot": {"color": "Black"},
                "quantity": 1,
                "primaryImageUrl": None,
            },
            {"id": 2, "productNameSnapshot": "", "quantity": 1},
        ],
        "remainingItemCount": 1,
        "voucherDiscount": {"amount": 300000, "currency": "VND"},
        "voucher": {"voucherId": 9, "code": "DEMO_PERCENT", "title": "x"},
        "recipientPhoneSnapshot": "0912345678",
    }


def _call(args: dict | str, call_id: str = "o1") -> ToolCall:
    raw = args if isinstance(args, str) else json.dumps(args)
    return ToolCall(id=call_id, function=ToolFunction(name="get_my_orders", arguments=raw))


def test_get_my_orders_maps_summary_filters_status_and_hides_private_fields() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/me/orders"
        assert request.headers.get("Authorization") == "Bearer order-jwt"
        seen.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "items": [_order(i) for i in range(1, 4)],
                "page": 0,
                "size": 3,
                "totalItems": 7,
                "totalPages": 3,
            },
        )

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            tok = REQUEST_AUTHORIZATION.set("Bearer order-jwt")
            try:
                res = await registry.execute(_call({"status": "SHIPPING", "limit": 3}))
            finally:
                REQUEST_AUTHORIZATION.reset(tok)
        assert res.status == "ok" and res.data is not None
        assert seen == [{"page": "0", "size": "3", "sort": "placedAt,desc", "status": "SHIPPING"}]
        data = res.data
        assert data.status_filter == "SHIPPING"
        assert data.total_orders == 7 and data.truncated is True
        first = data.orders[0]
        assert first.order_number == "ORD-1"
        assert first.payable_total_vnd == Decimal("9730000")
        assert first.voucher_code == "DEMO_PERCENT"
        assert first.voucher_discount_vnd == Decimal("300000")
        assert len(first.item_preview) == 1
        assert "\x00" not in first.item_preview[0].product_name
        assert "0912345678" not in res.model_dump_json()

    asyncio.run(_run())


def test_get_my_orders_rejects_bad_args_and_handles_auth_and_backend_errors() -> None:
    mode = {"status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        if mode["status"] == 401:
            return httpx.Response(401, json={"detail": "x"})
        if mode["status"] == 500:
            return httpx.Response(500, json={"detail": "x"})
        return httpx.Response(200, content=b"<html>")

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        ) as client:
            registry = register_shopping_action_tools(ToolRegistry(), backend_client=client)
            guest = await registry.execute(_call({}))
            assert guest.status == "not_available"

            tok = REQUEST_AUTHORIZATION.set("Bearer t")
            try:
                for bad in ({"status": "shipping"}, {"limit": 50}, {"customer_id": 1}):
                    res = await registry.execute(_call(bad))
                    assert res.status == "error" and res.error_code == "invalid_arguments"

                bad_json = await registry.execute(_call({}))
                assert bad_json.error_code == "invalid_result"

                mode["status"] = 401
                assert (await registry.execute(_call({}))).status == "not_available"

                mode["status"] = 500
                err = await registry.execute(_call({}))
                assert err.error_code == "backend_unavailable"
            finally:
                REQUEST_AUTHORIZATION.reset(tok)

    asyncio.run(_run())
