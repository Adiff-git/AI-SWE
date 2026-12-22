from fastapi.testclient import TestClient


def test_health(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_openapi_routes(client: TestClient) -> None:
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert set(response.json()["paths"]) == {
        "/internal/recommendations/personalized",
        "/internal/recommendations/similar",
        "/api/v1/health",
        "/api/v1/recommendations",
        "/api/v1/chat",
        "/api/v1/products/{product_id}/review-summary",
    }
