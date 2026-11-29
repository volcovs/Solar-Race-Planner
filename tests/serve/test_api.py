import importlib

from fastapi.testclient import TestClient

from solar_race_planner import __version__
from solar_race_planner.serve import app as app_module

client = TestClient(app_module.app)


def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_openapi_docs_available():
    """Verify OpenAPI JSON schema and Swagger UI endpoints are generated."""
    docs_resp = client.get("/docs")
    assert docs_resp.status_code == 200

    openapi_resp = client.get("/openapi.json")
    assert openapi_resp.status_code == 200
    schema = openapi_resp.json()
    assert schema["info"]["title"] == "Solar Race Planner API"
    assert "/api/v1/route" in schema["paths"]
    assert "/api/v1/forecast" in schema["paths"]
    assert "/api/v1/plan/latest" in schema["paths"]


def test_route_skeleton_endpoint():
    response = client.get("/api/v1/route?start_km=10&end_km=50")
    assert response.status_code == 200
    data = response.json()
    assert data["start_km"] == 10.0
    assert data["end_km"] == 50.0
    assert "provenance" in data


def test_forecast_skeleton_endpoint():
    response = client.get("/api/v1/forecast")
    assert response.status_code == 200
    data = response.json()
    assert "forecasts" in data
    assert "provenance" in data


def test_plan_skeleton_endpoints():
    response = client.get("/api/v1/plan/latest")
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == "plan-latest-skeleton"
    assert "provenance" in data

    # Test 404 for unknown plan
    not_found = client.get("/api/v1/plan/unknown-id")
    assert not_found.status_code == 404


def test_cors_origins_ignore_spaces_and_trailing_slashes(monkeypatch):
    monkeypatch.setenv("SRP_CORS_ORIGINS", "https://web.example.test/, http://localhost:5173")
    module = importlib.reload(app_module)
    try:
        cors_client = TestClient(module.app)
        for origin in ["https://web.example.test", "http://localhost:5173"]:
            response = cors_client.get("/health", headers={"Origin": origin})
            assert response.headers["access-control-allow-origin"] == origin
    finally:
        monkeypatch.delenv("SRP_CORS_ORIGINS")
        importlib.reload(app_module)
