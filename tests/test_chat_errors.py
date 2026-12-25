import asyncio
import json
from collections.abc import Iterator, Sequence
from typing import Literal

import httpx
import pytest
from fastapi.testclient import TestClient

from ai_service.agent.conversation import (
    CATALOG_NOTICE,
    PARTIAL_CATALOG_NOTICE,
    VERIFIED_CATALOG_NOTICE,
    AgentResult,
    AgentTurn,
)
from ai_service.agent.orchestrator import MAX_TOOL_ROUNDS, ShoppingAgent
from ai_service.agent.tools import Product, SearchProductsArgs, create_product_tools
from ai_service.agent.tools.provider import (
    BackendProductUnavailable,
    InvalidProductPayload,
    ProductProviderUnavailable,
    UnsupportedProductFilter,
)
from ai_service.core.config import Settings
from ai_service.integrations.llm import (
    AssistantMessage,
    LLMMessage,
    LLMResponse,
    ToolAssistantMessage,
    ToolCall,
    ToolConversationMessage,
    ToolDefinition,
    ToolFunction,
    ToolLLMResponse,
)
from ai_service.integrations.llm.client import OpenAICompatibleLLMClient
from ai_service.integrations.llm.exceptions import LLMConnectionError
from ai_service.main import app

SECRET = "synthetic-private-api-key-and-provider-payload"


@pytest.fixture
def chat_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    async def reject_network(*args: object, **kwargs: object) -> httpx.Response:
        pytest.fail("Chat error tests must use fake clients or MockTransport")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject_network)
    with TestClient(app) as client:
        yield client


class TextLLM:
    def __init__(self, *, delay: float = 0, reply: object = None) -> None:
        self.delay = delay
        self.calls = 0
        self.reply = reply

    async def complete(self, messages: Sequence[LLMMessage]) -> LLMResponse:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.reply, Exception):
            raise self.reply
        if self.reply is not None:
            return self.reply
        return LLMResponse(
            message=AssistantMessage(role="assistant", content="Advice"), model="fake"
        )


def tool_call(product_id: str, index: int = 0) -> ToolCall:
    return ToolCall(
        id=f"call-{index}",
        function=ToolFunction(
            name="get_product_details", arguments=json.dumps({"product_id": product_id})
        ),
    )


def propose(*calls: ToolCall) -> ToolLLMResponse:
    return ToolLLMResponse(
        model="fake",
        message=ToolAssistantMessage(role="assistant", tool_calls=list(calls)),
        finish_reason="tool_calls",
    )


def final_reply() -> ToolLLMResponse:
    return ToolLLMResponse(
        model="fake",
        message=ToolAssistantMessage(role="assistant", content="General advice"),
        finish_reason="stop",
    )


class ToolLLM(TextLLM):
    def __init__(self, *replies: ToolLLMResponse | Exception) -> None:
        super().__init__()
        self.replies = iter(replies)
        self.messages: list[ToolConversationMessage] = []

    async def complete_with_tools(
        self,
        messages: Sequence[ToolConversationMessage],
        tools: Sequence[ToolDefinition],
        *,
        tool_choice: Literal["auto", "none"] = "auto",
    ) -> ToolLLMResponse:
        self.calls += 1
        self.messages = list(messages)
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


class Catalog:
    source: Literal["backend"] = "backend"

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def search_products(self, arguments: SearchProductsArgs, *, limit: int) -> list[Product]:
        self.calls.append("search")
        return []

    async def get_product_details(self, product_id: str) -> Product | None:
        self.calls.append(product_id)
        failures = {
            "unavailable": BackendProductUnavailable,
            "not_available": ProductProviderUnavailable,
            "invalid": InvalidProductPayload,
            "unsupported": UnsupportedProductFilter,
            "error": RuntimeError,
        }
        if product_id in failures:
            raise failures[product_id](SECRET)
        if product_id == "timeout":
            await asyncio.sleep(1)
        if product_id == "missing":
            return None
        return Product(product_id=product_id, name="Synthetic product")


@pytest.mark.parametrize(
    "payload",
    [
        {"message": SECRET, SECRET: SECRET},
        {"message": SECRET, "history": [{"role": "system", "content": SECRET}]},
        {"message": SECRET, "history": [{"role": "user", "content": SECRET}]},
        {
            "message": SECRET,
            "history": [
                {"role": "assistant", "content": SECRET},
                {"role": "user", "content": SECRET},
            ],
        },
        {"message": {"api_key": SECRET}},
    ],
)
def test_chat_validation_does_not_echo_input(
    chat_client: TestClient, monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]
) -> None:
    llm = TextLLM()
    monkeypatch.setattr(app.state, "shopping_agent", ShoppingAgent(llm))
    response = chat_client.post("/api/v1/chat", json=payload)
    assert response.status_code == 422
    assert SECRET not in response.text
    for issue in response.json()["detail"]:
        assert set(issue) == {"loc", "type", "msg"}
        assert issue["msg"] == "Invalid chat input"
    assert llm.calls == 0


def test_chat_malformed_json_is_sanitized(chat_client: TestClient) -> None:
    response = chat_client.post(
        "/api/v1/chat",
        content='{"message":"' + SECRET,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "json_invalid"
    assert SECRET not in response.text
    assert "ctx" not in response.json()["detail"][0]


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        ("missing_key", 503),
        ("missing_url", 503),
        ("missing_model", 503),
        ("http_401", 503),
        ("http_403", 503),
        ("http_429", 503),
        ("http_500", 503),
        ("connection", 503),
        ("timeout", 503),
        ("invalid_json", 502),
        ("invalid_shape", 502),
        ("blank_reply", 502),
    ],
)
@pytest.mark.parametrize("with_tools", [False, True])
def test_chat_real_llm_adapter_failures(
    chat_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    status: int,
    with_tools: bool,
) -> None:
    values = {
        "llm_api_key": SECRET,
        "llm_base_url": "https://llm.example/v1",
        "llm_model": "synthetic",
    }
    for name, key in [("key", "llm_api_key"), ("url", "llm_base_url"), ("model", "llm_model")]:
        if failure == f"missing_{name}":
            values[key] = " "
    settings = Settings(_env_file=None, **values)
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if failure.startswith("http_"):
            return httpx.Response(int(failure.removeprefix("http_")), text=SECRET)
        if failure == "connection":
            raise httpx.ConnectError(SECRET)
        if failure == "timeout":
            raise httpx.ReadTimeout(SECRET)
        if failure == "invalid_json":
            return httpx.Response(200, text=SECRET)
        if failure == "blank_reply":
            return httpx.Response(
                200,
                json={
                    "model": "synthetic",
                    "choices": [{"message": {"role": "assistant", "content": " "}}],
                },
            )
        return httpx.Response(200, json={"private": SECRET})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        agent = ShoppingAgent(
            OpenAICompatibleLLMClient(settings, http),
            tools=create_product_tools(Catalog()) if with_tools else None,
        )
        monkeypatch.setattr(app.state, "shopping_agent", agent)
        response = chat_client.post("/api/v1/chat", json={"message": "Hello"})
        assert response.status_code == status
        assert response.json() == {
            "detail": "Invalid shopping assistance response"
            if status == 502
            else "Shopping assistance unavailable"
        }
        assert SECRET not in response.text
        assert len(calls) == (0 if failure.startswith("missing_") else 1)
    finally:
        asyncio.run(http.aclose())


@pytest.mark.parametrize("reply", [object(), LLMResponse.model_construct(message=None)])
def test_invalid_injected_llm_reply(
    chat_client: TestClient, monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    monkeypatch.setattr(app.state, "shopping_agent", ShoppingAgent(TextLLM(reply=reply)))
    response = chat_client.post("/api/v1/chat", json={"message": "Hello"})
    assert response.status_code == 502
    assert response.json() == {"detail": "Invalid shopping assistance response"}


@pytest.mark.parametrize("answer", ["", " \n\t"])
def test_blank_agent_answer_is_not_success(
    chat_client: TestClient, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    class EmptyAgent:
        async def respond(self, turn: AgentTurn) -> AgentResult:
            return AgentResult(answer=answer)

    monkeypatch.setattr(app.state, "shopping_agent", EmptyAgent())
    response = chat_client.post("/api/v1/chat", json={"message": "Hello"})
    assert response.status_code == 502
    assert response.json() == {"detail": "Invalid shopping assistance response"}


def test_agent_deadline(chat_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app.state, "shopping_agent", ShoppingAgent(TextLLM(delay=1), timeout=0.01))
    response = chat_client.post("/api/v1/chat", json={"message": "Hello"})
    assert response.status_code == 503
    assert response.json() == {"detail": "Shopping assistance unavailable"}


@pytest.mark.parametrize("with_tools", [False, True])
def test_initial_context_budget(
    chat_client: TestClient, monkeypatch: pytest.MonkeyPatch, with_tools: bool
) -> None:
    llm = ToolLLM() if with_tools else TextLLM()
    monkeypatch.setattr(
        app.state,
        "shopping_agent",
        ShoppingAgent(llm, tools=create_product_tools(Catalog()) if with_tools else None),
    )
    response = chat_client.post(
        "/api/v1/chat",
        json={
            "message": "Hello",
            "history": [
                {"role": "user", "content": "x" * 48_000},
                {"role": "assistant", "content": "Earlier reply"},
            ],
        },
    )
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid conversation input"}
    assert llm.calls == 0


@pytest.mark.parametrize("limit", ["context", "batch", "rounds"])
def test_tool_limits(chat_client: TestClient, monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    if limit == "batch":
        llm = ToolLLM(propose(*(tool_call("p1", index) for index in range(6))))
    elif limit == "rounds":
        llm = ToolLLM(*(propose(tool_call("p1", index)) for index in range(MAX_TOOL_ROUNDS + 1)))
    else:
        # Two initially valid history messages fit the raw budget but their
        # JSON-escaped characters exceed the assembled tool-context budget.
        llm = ToolLLM()
    catalog = Catalog()
    monkeypatch.setattr(
        app.state, "shopping_agent", ShoppingAgent(llm, tools=create_product_tools(catalog))
    )
    payload = {"message": "Hello"}
    if limit == "context":
        payload["history"] = [
            {"role": "user", "content": "\x01" * 22_000 + "x"},
            {"role": "assistant", "content": "Reply"},
        ]
    response = chat_client.post("/api/v1/chat", json=payload)
    assert response.status_code == 503
    assert response.json() == {"detail": "Shopping assistance unavailable"}
    assert len(catalog.calls) == (MAX_TOOL_ROUNDS if limit == "rounds" else 0)


@pytest.mark.parametrize(
    "failure", ["unavailable", "not_available", "invalid", "unsupported", "error", "timeout"]
)
@pytest.mark.parametrize("partial", [False, True])
def test_tool_failure_preserves_advisory_result(
    chat_client: TestClient, monkeypatch: pytest.MonkeyPatch, failure: str, partial: bool
) -> None:
    calls = [tool_call("p1"), tool_call(failure, 1)] if partial else [tool_call(failure)]
    llm = ToolLLM(propose(*calls), final_reply())
    monkeypatch.setattr(
        app.state,
        "shopping_agent",
        ShoppingAgent(llm, tools=create_product_tools(Catalog(), timeout=0.01)),
    )
    response = chat_client.post("/api/v1/chat", json={"message": "Help"})
    assert response.status_code == 200
    assert response.json() == {
        "answer": f"{PARTIAL_CATALOG_NOTICE if partial else CATALOG_NOTICE}\n\nGeneral advice",
        "session_id": None,
        "catalog_verified": False,
        "product_ids": ["p1"] if partial else [],
        "recommended_product_ids": ["p1"] if partial else [],
        "pending_actions": [],
        "quick_replies": [],
    }
    assert SECRET not in response.text
    outcomes = [json.loads(message.content) for message in llm.messages if message.role == "tool"]
    assert outcomes[-1]["status"] in ("error", "not_available")


@pytest.mark.parametrize("empty_search", [False, True])
def test_successful_empty_or_missing_lookup_is_verified(
    chat_client: TestClient, monkeypatch: pytest.MonkeyPatch, empty_search: bool
) -> None:
    call = (
        ToolCall(
            id="search",
            function=ToolFunction(name="search_products", arguments='{"query":"no match"}'),
        )
        if empty_search
        else tool_call("missing")
    )
    monkeypatch.setattr(
        app.state,
        "shopping_agent",
        ShoppingAgent(ToolLLM(propose(call), final_reply()), tools=create_product_tools(Catalog())),
    )
    response = chat_client.post("/api/v1/chat", json={"message": "Help"})
    assert response.status_code == 200
    assert response.json()["catalog_verified"] is True
    assert response.json()["product_ids"] == []
    assert response.json()["answer"].startswith(VERIFIED_CATALOG_NOTICE)


def test_llm_failure_after_successful_lookup_is_total_request_failure(
    chat_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = ToolLLM(propose(tool_call("p1")), LLMConnectionError(SECRET))
    monkeypatch.setattr(
        app.state, "shopping_agent", ShoppingAgent(llm, tools=create_product_tools(Catalog()))
    )
    response = chat_client.post("/api/v1/chat", json={"message": "Help"})
    assert response.status_code == 503
    assert response.json() == {"detail": "Shopping assistance unavailable"}


def test_unexpected_error_is_safe(chat_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        app.state, "shopping_agent", ShoppingAgent(TextLLM(reply=RuntimeError(SECRET)))
    )
    response = chat_client.post("/api/v1/chat", json={"message": "Hello"})
    assert response.status_code == 500
    assert response.json() == {"detail": "Shopping assistance failed"}
