import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'api.db'}")
    import app as app_module
    importlib.reload(app_module)
    with TestClient(app_module.app) as test_client:
        yield test_client


def test_health_and_query_and_history(client) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    body = client.post("/api/query", json={"question": "统计各地区销售额"}).json()
    assert body["status"] == "completed" and len(body["rows"]) == 3
    assert body["sql"].endswith("LIMIT 200")
    items = client.get("/api/history", params={"limit": 500}).json()["items"]
    assert items[0]["status"] == "completed"


def test_blank_and_write_questions_are_refused(client) -> None:
    assert client.post("/api/query", json={"question": "   "}).json()["status"] == "rejected"
    assert client.post("/api/query", json={"question": "清空销售表"}).json()["status"] == "rejected"
    assert client.post("/api/query", json={"question": ""}).status_code == 422


def test_api_rejects_invalid_input_before_recording_history(client) -> None:
    for payload in [{}, {"question": None}, {"question": 123}, {"question": "查" * 501}]:
        assert client.post("/api/query", json=payload).status_code == 422
    assert client.get("/api/history").json()["items"] == []


def test_history_returns_latest_request_with_lower_limit_bound(client) -> None:
    for question in ["华北销售额", "删除记录"]:
        assert client.post("/api/query", json={"question": question}).status_code == 200
    items = client.get("/api/history", params={"limit": -1}).json()["items"]
    assert [(row["question"], row["status"]) for row in items] == [("删除记录", "rejected")]


def test_importing_api_does_not_touch_the_database(tmp_path, monkeypatch) -> None:
    path = tmp_path / "on-import.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    import app
    importlib.reload(app)
    assert not path.exists()


def test_api_does_not_seed_or_write_history_into_an_existing_source(tmp_path, monkeypatch) -> None:
    import sqlite3
    from contextlib import closing

    path = tmp_path / "source.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE other (id INTEGER)")
    before = path.read_bytes()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    import app
    importlib.reload(app)
    with TestClient(app.app) as api:
        assert api.post("/api/query", json={"question": "删除订单"}).json()["status"] == "rejected"
        assert api.get("/api/history").json()["items"][0]["status"] == "rejected"
    assert path.read_bytes() == before


def test_explicit_demo_reopens_readonly_with_fresh_process_history(tmp_path, monkeypatch) -> None:
    path = tmp_path / "demo.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    import app
    importlib.reload(app)
    with TestClient(app.app) as api:
        first = api.post("/api/query", json={"question": "按产品类别统计销售额"}).json()
        assert first["status"] == "completed" and first["rows"]
        assert len(api.get("/api/history").json()["items"]) == 1
    assert app.app.state.agent is None
    before = path.read_bytes()
    with TestClient(app.app) as api:
        assert api.get("/api/history").json()["items"] == []
        second = api.post("/api/query", json={"question": "按产品类别统计销售额"}).json()
        assert first["rows"] == second["rows"]
    assert path.read_bytes() == before


def test_default_demo_keeps_history_across_lifespans(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    import app
    importlib.reload(app)
    with TestClient(app.app) as api:
        assert api.post("/api/query", json={"question": "华北订单明细"}).json()["status"] == "completed"
    with TestClient(app.app) as api:
        rows = api.get("/api/history").json()["items"]
        assert [(row["question"], row["row_count"]) for row in rows] == [("华北订单明细", 3)]


def test_credentials_are_not_echoed_or_saved_in_history(client) -> None:
    marker = "example_value"
    body = client.post("/api/query", json={"question": f"订单统计 api_key={marker}"}).json()
    assert body["status"] == "rejected" and body["sql"] is None
    assert marker not in str(body)
    items = client.get("/api/history").json()["items"]
    assert items[0]["status"] == "rejected" and marker not in str(items)


def test_bad_database_configuration_is_reported_without_raw_details(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "invalid_config_example")
    import app
    importlib.reload(app)
    with TestClient(app.app, raise_server_exceptions=False) as api:
        response = api.post("/api/query", json={"question": "订单明细"})
        assert response.status_code == 503 and "数据库" in response.json()["detail"]
        assert "invalid_config_example" not in response.text
        assert api.get("/api/history").status_code == 503


@pytest.mark.parametrize("value", ["X'FF'", "1e999"])
def test_api_does_not_silently_serialize_invalid_cells(client, monkeypatch, value) -> None:
    import app

    monkeypatch.setattr(app._get_agent().generator, "generate", lambda *a: f"SELECT {value} AS cell")
    response = client.post("/api/query", json={"question": "统计"})
    assert response.status_code == 422
    assert "JSON" in response.json()["detail"]


def test_openapi_documents_database_and_result_errors(client) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    query = paths["/api/query"]["post"]["responses"]
    history = paths["/api/history"]["get"]["responses"]
    assert "503" in query and "503" in history
    assert "JSON" in query["422"]["description"]
    assert "truncated" in paths["/api/query"]["post"]["description"]


@pytest.mark.parametrize("payload", [
    {"question": "password=example_value" + "x" * 500},
    {"question": {"secret": "example_value"}},
])
def test_request_validation_never_returns_input_values(client, payload) -> None:
    response = client.post("/api/query", json=payload)
    assert response.status_code == 422
    assert "example_value" not in response.text
    assert response.json()["detail"]


def test_history_unavailable_errors_do_not_return_a_traceback(client, monkeypatch) -> None:
    import app

    def unavailable(*args):
        raise RuntimeError("example_value")

    monkeypatch.setattr(app._get_agent().database, "history", unavailable)
    response = client.get("/api/history")
    assert response.status_code == 503 and "历史" in response.json()["detail"]
    assert "example_value" not in response.text


def test_legacy_history_is_masked_without_rewriting_the_database(client) -> None:
    import app

    database = app._get_agent().database
    with database._history_engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO query_history(question, sql_text, row_count, status, reason, created_at) "
            "VALUES ('api_key=example_value', 'SELECT password=example_value', 0, 'failed', "
            "'Bearer example_value', '2026-01-01')"
        )
    response = client.get("/api/history")
    assert response.status_code == 200 and "example_value" not in response.text
    assert len(response.json()["items"]) == 1
    with database._history_engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT question FROM query_history").scalar_one() == "api_key=example_value"
