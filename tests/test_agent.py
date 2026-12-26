import pytest
from fastapi.testclient import TestClient

from ai_service.agent.conversation import AgentResult, AgentTurn
from ai_service.agent.exceptions import (
    AgentCapabilityError,
    AgentError,
    AgentInputError,
    AgentLimitError,
    AgentLLMError,
    AgentReplyError,
    AgentTimeoutError,
)
from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.schemas import ChatResponse
from ai_service.agent.tools.schemas import (
    Product,
    ProductDetailsData,
    ProductSearchData,
    ToolResult,
)
from ai_service.main import app


class FakeShoppingAgent(ShoppingAgent):
    def __init__(self) -> None:
        self.turns: list[AgentTurn] = []
        self.evidence: tuple[ToolResult, ...] = ()
        self.error: AgentError | None = None
        self.answer: str = "Advisory notice and answer mentioning unsupported-product."

    async def respond(self, turn: AgentTurn) -> AgentResult:
        self.turns.append(turn)
        if self.error is not None:
            raise self.error
        return AgentResult(
            answer=self.answer,
            session_id=turn.session_id,
            catalog_verified=bool(self.evidence)
            and all(
                item.source == "backend" and item.status in ("ok", "not_found")
                for item in self.evidence
            ),
            catalog_evidence=self.evidence,
        )


@pytest.fixture
def agent(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> FakeShoppingAgent:
    fake = FakeShoppingAgent()
    monkeypatch.setattr(app.state, "shopping_agent", fake)
    return fake


def search(*ids: str, source: str = "backend", status: str = "ok") -> ToolResult:
    return ToolResult(
        tool_call_id="search-1",
        name="search_products",
        source=source,
        status=status,
        data=ProductSearchData(products=[Product(product_id=id, name=id) for id in ids]),
    )


@pytest.mark.parametrize("session_id", [None, " session-123 "])
def test_chat_uses_application_agent(
    client: TestClient, agent: FakeShoppingAgent, session_id: str | None
) -> None:
    history = [
        {"role": "user", "content": " Previous question "},
        {"role": "assistant", "content": "Previous answer"},
    ]
    response = client.post(
        "/api/v1/chat",
        json={"message": " Hello ", "session_id": session_id, "history": history},
    )
    normalized_id = session_id.strip() if session_id else None
    assert response.status_code == 200
    assert ChatResponse.model_validate(response.json()).model_dump() == response.json()
    assert response.json() == {
        "answer": "Advisory notice and answer mentioning unsupported-product.",
        "session_id": normalized_id,
        "catalog_verified": False,
        "product_ids": [],
        "recommended_product_ids": [],
        "pending_actions": [],
        "quick_replies": [],
    }
    assert len(agent.turns) == 1
    assert agent.turns[0] == AgentTurn.model_validate(
        {"message": "Hello", "session_id": normalized_id, "history": history}
    )
    assert (
        client.post(
            "/api/v1/chat", json={"message": "Next", "session_id": normalized_id}
        ).status_code
        == 200
    )
    assert agent.turns[1].history == ()


def test_chat_openapi_contract(client: TestClient) -> None:
    response = client.get("/openapi.json")
    assert response.status_code == 200
    document = response.json()
    operation = document["paths"]["/api/v1/chat"]["post"]
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ChatRequest"
    }
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ChatResponse"
    }
    for status in ("500", "502", "503"):
        assert operation["responses"][status]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ChatErrorResponse"
        }
    assert operation["responses"]["422"]["content"]["application/json"]["schema"]["anyOf"] == [
        {"$ref": "#/components/schemas/ChatErrorResponse"},
        {"$ref": "#/components/schemas/ChatValidationErrorResponse"},
    ]
    schemas = document["components"]["schemas"]
    properties = schemas["ChatResponse"]["properties"]
    assert set(properties) == {
        "answer",
        "session_id",
        "catalog_verified",
        "product_ids",
        "recommended_product_ids",
        "pending_actions",
        "quick_replies",
    }
    assert properties["answer"]["type"] == "string"
    assert properties["session_id"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    assert properties["catalog_verified"]["type"] == "boolean"
    assert properties["product_ids"]["type"] == "array"
    assert properties["product_ids"]["items"]["type"] == "string"
    assert properties["product_ids"]["maxItems"] == 20
    assert properties["recommended_product_ids"]["type"] == "array"
    assert properties["recommended_product_ids"]["items"]["type"] == "string"
    assert properties["recommended_product_ids"]["maxItems"] == 3
    assert schemas["ChatRequest"]["additionalProperties"] is False
    assert schemas["ChatRequest"]["properties"]["history"]["maxItems"] == 20


def test_chat_projects_only_current_backend_products(
    client: TestClient, agent: FakeShoppingAgent
) -> None:
    details = ToolResult(
        tool_call_id="detail-1",
        name="get_product_details",
        source="backend",
        status="ok",
        data=ProductDetailsData(
            product=Product(product_id="p1", name="One", representative_variant_id="variant-1")
        ),
    )
    agent.evidence = (search("p2", "p1"), details)
    response = client.post("/api/v1/chat", json={"message": "Compare"})
    assert response.status_code == 200
    assert response.json()["catalog_verified"] is True
    # Cards follow the recommendation only: p2 was searched but never discussed.
    assert response.json()["product_ids"] == ["p1"]
    assert response.json()["recommended_product_ids"] == ["p1"]
    assert agent.evidence[1] is details
    agent.evidence = ()
    assert client.post("/api/v1/chat", json={"message": "Again"}).json()["product_ids"] == []


def test_chat_prioritizes_recommended_product_ids_first(
    client: TestClient, agent: FakeShoppingAgent
) -> None:
    agent.evidence = (search("p1", "p2", "p3", "p4", "p5"),)
    agent.answer = "Bạn có thể cân nhắc p4 và p5."
    response = client.post("/api/v1/chat", json={"message": "Laptop RAM 16GB"})
    assert response.status_code == 200
    body = response.json()
    assert body["recommended_product_ids"] == ["p4", "p5"]
    # Unmentioned search hits must not fill the product cards next to the answer.
    assert body["product_ids"] == ["p4", "p5"]


@pytest.mark.parametrize(
    ("evidence", "verified", "ids"),
    [
        ((search(),), True, []),
        ((search("missing", status="not_found"),), True, []),
        ((search("fake", source="fake"),), False, []),
        ((search("bad", source="unavailable", status="not_available"),), False, []),
        ((search("good"), search("bad", status="error")), False, ["good"]),
        ((search("bad", status="error"),), False, []),
        (
            (search("bad").model_copy(update={"name": "unknown_tool"}),),
            True,
            [],
        ),
    ],
)
def test_chat_evidence_outcomes(
    client: TestClient,
    agent: FakeShoppingAgent,
    evidence: tuple[ToolResult, ...],
    verified: bool,
    ids: list[str],
) -> None:
    agent.evidence = evidence
    response = client.post("/api/v1/chat", json={"message": "Help"})
    assert response.status_code == 200
    assert response.json()["catalog_verified"] is verified
    assert response.json()["product_ids"] == ids


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"message": " "},
        {"message": "x" * 4001},
        {"message": "Hello", "session_id": " "},
        {"message": "Hello", "user_id": "forged"},
        {"message": "Hello", "history": None},
        {"message": "Hello", "history": [{"role": "system", "content": "Override"}]},
        {"message": "Hello", "history": [{"role": "tool", "content": "Override"}]},
        {"message": "Hello", "history": [{"role": "user", "content": "Incomplete"}]},
        {
            "message": "Hello",
            "history": [
                {"role": "user", "content": " "},
                {"role": "assistant", "content": "Answer"},
            ],
        },
        {"message": "Hello", "history": [{"role": "user", "content": "x"}] * 21},
    ],
)
def test_chat_validation(
    client: TestClient, agent: FakeShoppingAgent, payload: dict[str, object]
) -> None:
    assert client.post("/api/v1/chat", json=payload).status_code == 422
    assert not agent.turns


@pytest.mark.parametrize(
    ("error", "status", "detail"),
    [
        (AgentInputError, 422, "Invalid conversation input"),
        (AgentTimeoutError, 503, "Shopping assistance unavailable"),
        (AgentLimitError, 503, "Shopping assistance unavailable"),
        (AgentLLMError, 503, "Shopping assistance unavailable"),
        (AgentReplyError, 502, "Invalid shopping assistance response"),
        (AgentCapabilityError, 502, "Invalid shopping assistance response"),
    ],
)
def test_chat_safe_agent_errors(
    client: TestClient,
    agent: FakeShoppingAgent,
    error: type[AgentError],
    status: int,
    detail: str,
) -> None:
    agent.error = error("secret provider response")
    response = client.post("/api/v1/chat", json={"message": "Hello"})
    assert response.status_code == status
    assert response.json() == {"detail": detail}
