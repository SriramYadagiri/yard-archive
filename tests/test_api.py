import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def api(monkeypatch, tmp_path):
    index = tmp_path / "bm25_index.pkl"
    index.write_bytes(b"placeholder")
    monkeypatch.setenv("BM25_INDEX_FILE", str(index))
    (tmp_path / "chroma").mkdir()
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("SEARCH_DAILY_LIMIT", "3")
    import api as api_module
    api_module = importlib.reload(api_module)
    monkeypatch.setattr(
        api_module, "search_moments",
        lambda query, date_from=None, date_to=None: ([{"chunk_id": "c0", "query": query}], "hybrid"),
    )
    api_module.limiter.reset()
    return api_module


def post(client, **body):
    return client.post("/search", json=body)


def test_search_returns_results_and_mode(api):
    client = TestClient(api.app)
    r = post(client, query="  airport  ")
    assert r.status_code == 200
    assert r.json() == {"results": [{"chunk_id": "c0", "query": "airport"}], "mode": "hybrid"}


def test_blank_and_oversized_queries_are_rejected(api):
    client = TestClient(api.app)
    assert post(client, query="   ").status_code == 422
    assert post(client, query="x" * 301).status_code == 422


def test_invalid_dates_are_rejected(api):
    client = TestClient(api.app)
    assert post(client, query="airport", date_from="yesterday").status_code == 422
    assert post(client, query="airport", date_to="2024-13-01").status_code == 422
    assert post(client, query="airport", date_from="2025-01-01", date_to="2024-01-01").status_code == 422


def test_large_body_is_rejected(api):
    client = TestClient(api.app)
    r = client.post("/search", content=b"{" + b" " * 5000 + b"}", headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_global_daily_cap(api):
    client = TestClient(api.app)
    codes = [post(client, query=f"q{i}").status_code for i in range(4)]
    assert codes == [200, 200, 200, 429]
    assert "daily search limit" in post(client, query="again").json()["error"]


def test_missing_index_returns_503(api, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "BM25_INDEX_FILE", tmp_path / "missing.pkl")
    client = TestClient(api.app)
    assert post(client, query="airport").status_code == 503


def test_health_reports_mode(api, monkeypatch):
    client = TestClient(api.app)
    assert client.get("/health").json()["mode"] == "hybrid"
    monkeypatch.delenv("OPENAI_API_KEY")
    assert client.get("/health").json()["mode"] == "keyword"


def test_cors_allows_only_configured_origins(api):
    client = TestClient(api.app)
    ok = client.options("/search", headers={
        "Origin": "http://localhost:5173",
        "Access-Control-Request-Method": "POST",
    })
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
    bad = client.options("/search", headers={
        "Origin": "https://evil.example",
        "Access-Control-Request-Method": "POST",
    })
    assert "access-control-allow-origin" not in bad.headers
