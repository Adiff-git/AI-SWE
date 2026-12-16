"""Tests for SSE streaming chat (`POST /api/v1/chat/stream`)."""

import json

import httpx
from fastapi.testclient import TestClient

from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.tools.registry import ToolRegistry
from ai_service.agent.tools.shopping_actions import register_shopping_action_tools
from ai_service.core.config import Settings
from ai_service.integrations.llm import OpenAICompatibleLLMClient
from ai_service.main import app


def _parse_sse_frames(body: str) -> list[tuple[str, dict]]:
    frames: list[tuple[str, dict]] = []
    for block in body.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data_payload = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_payload = line[5:].strip()
        frames.append((event_name, json.loads(data_payload)))
    return frames


def test_chat_stream_executes_fragmented_tool_calls_and_streams_deltas(monkeypatch) -> None:
    llm_round = {"count": 0}
    seen_backend_auth: list[str | None] = []

    def backend_handler(request: httpx.Request) -> httpx.Response:
        seen_backend_auth.append(request.headers.get("Authorization"))
        if request.url.path == "/api/me/cart":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": 1,
                            "productId": "11111111-1111-4111-8111-111111111111",
                            "variantId": "22222222-2222-4222-8222-222222222222",
                            "productName": "Acer Nitro 5",
                            "sku": "NITRO5",
                            "options": {},
                            "unitPrice": {"amount": 10000000, "currency": "VND"},
                            "quantity": 1,
                            "selected": True,
                            "purchasable": True,
                            "availabilityReason": None,
                            "subtotal": {"amount": 10000000, "currency": "VND"},
                            "availability": {"availableQuantity": 5, "status": "IN_STOCK"},
                        }
                    ],
                    "totalItemCount": 1,
                    "selectedItemCount": 1,
                    "selectedTotalQuantity": 1,
                    "selectedSubtotal": {"amount": 10000000, "currency": "VND"},
                    "finalTotal": {"amount": 10000000, "currency": "VND"},
                    "voucherDiscount": {"amount": 0, "currency": "VND"},
                    "voucher": None,
                    "voucherSelectionClearedReason": None,
                },
            )
        return httpx.Response(200, json={"items": []})

    def _sse(delta: dict, finish_reason: str | None = None) -> str:
        obj = {
            "model": "gpt-4.1-mini",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        return f"data: {json.dumps(obj, ensure_ascii=False)}"

    def llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["stream"] is True
        llm_round["count"] += 1
        if llm_round["count"] == 1:
            sse_lines = [
                _sse(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "tc-1",
                                "type": "function",
                                "function": {"name": "get_my_", "arguments": '{"include'},
                            }
                        ],
                    }
                ),
                _sse(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {
                                    "name": "cart",
                                    "arguments": '_best_voucher": false}',
                                },
                            }
                        ]
                    },
                    finish_reason="tool_calls",
                ),
                "data: [DONE]",
            ]
        else:
            sse_lines = [
                _sse({"role": "assistant", "content": "Giỏ hàng đang có "}),
                _sse({"content": "1x Acer Nitro 5.\n"}),
                _sse(
                    {"content": "Gợi ý chọn nhanh: Đặt hàng ngay | Xem thêm"},
                    finish_reason="stop",
                ),
                "data: [DONE]",
            ]
        raw = "\n\n".join(sse_lines) + "\n\n"
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=raw.encode("utf-8"),
        )

    settings = Settings(
        llm_api_key="sk-test-secret",
        llm_base_url="https://llm.test/v1",
        llm_model="gpt-4.1-mini",
    )
    backend_http = httpx.AsyncClient(
        base_url="http://backend.test", transport=httpx.MockTransport(backend_handler)
    )
    llm_http = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))
    try:
        tools = register_shopping_action_tools(ToolRegistry(), backend_client=backend_http)
        agent = ShoppingAgent(OpenAICompatibleLLMClient(settings, llm_http), tools=tools)
        with TestClient(app) as client:
            monkeypatch.setattr(app.state, "shopping_agent", agent)
            res = client.post(
                "/api/v1/chat/stream",
                headers={"Authorization": "Bearer stream-user-jwt"},
                json={"message": "Xem giỏ hàng của tôi", "session_id": "sse-1"},
            )
            assert res.status_code == 200
            assert res.headers["content-type"].startswith("text/event-stream")
            frames = _parse_sse_frames(res.text)
    finally:
        import asyncio

        asyncio.run(backend_http.aclose())
        asyncio.run(llm_http.aclose())

    assert seen_backend_auth == ["Bearer stream-user-jwt"]
    delta_chunks = [payload["delta"] for event, payload in frames if event == "delta"]
    assert len(delta_chunks) >= 3
    assert "Acer Nitro 5" in "".join(delta_chunks)

    done_events = [payload for event, payload in frames if event == "done"]
    assert len(done_events) == 1
    done = done_events[0]
    assert done["session_id"] == "sse-1"
    assert done["catalog_verified"] is True
    assert done["quick_replies"] == ["Đặt hàng ngay", "Xem thêm"]
    assert done["answer"] == "".join(delta_chunks)


def test_chat_stream_preserves_422_and_503_preflight_errors(monkeypatch) -> None:
    def failing_llm(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "secret-provider-detail"})

    settings = Settings(
        llm_api_key="sk-test-secret",
        llm_base_url="https://llm.test/v1",
        llm_model="gpt-4.1-mini",
    )
    llm_http = httpx.AsyncClient(transport=httpx.MockTransport(failing_llm))
    try:
        agent = ShoppingAgent(OpenAICompatibleLLMClient(settings, llm_http))
        with TestClient(app) as client:
            monkeypatch.setattr(app.state, "shopping_agent", agent)
            bad = client.post("/api/v1/chat/stream", json={"message": "   ", "extra": 1})
            assert bad.status_code == 422
            assert "secret" not in bad.text

            unavail = client.post("/api/v1/chat/stream", json={"message": "Xin chào"})
            assert unavail.status_code == 503
            assert unavail.json() == {"detail": "Shopping assistance unavailable"}
    finally:
        import asyncio

        asyncio.run(llm_http.aclose())
