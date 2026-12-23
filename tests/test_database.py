import sqlite3
from contextlib import closing

import pytest

from sql_agent import AgentDatabase, TextToSQLAgent


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:", "sqlite+pysqlite:///:memory:"])
def test_memory_database_is_shared_across_workers_but_not_instances(url) -> None:
    with closing(AgentDatabase(url)) as first, closing(AgentDatabase(url)) as other:
        first.seed_demo_data()
        result = TextToSQLAgent(first).run("华东地区的订单明细")
        assert result["status"] == "completed" and len(result["rows"]) == 3
        assert first.history()[0]["row_count"] == 3
        assert other.tables() == {} and other.history() == []
        with pytest.raises(PermissionError):
            first.execute_readonly("DELETE FROM sales")


def test_existing_source_can_be_queried_without_adding_any_tables(tmp_path) -> None:
    path = tmp_path / "sample # data.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE source (n INTEGER)")
    before = path.read_bytes()
    with closing(AgentDatabase.from_readonly_file(path)) as db:
        assert list(db.tables()) == ["source"]
        db.record_history("查询", "SELECT n FROM source", 0, "completed")
        assert db.history()[0]["question"] == "查询"
        assert db.execute_readonly("SELECT n FROM source") == (["n"], [], False)
        with pytest.raises(Exception, match="readonly|read-only"):
            db.seed_demo_data()
    assert path.read_bytes() == before


def test_timeout_handler_is_removed_on_connection_reuse(tmp_path) -> None:
    from sql_agent.database import QueryTimeout

    with closing(AgentDatabase(f"sqlite:///{tmp_path / 'reuse.db'}")) as db:
        query = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n"
        with pytest.raises(QueryTimeout):
            db.execute_readonly(query + ") SELECT max(x) FROM n", timeout_seconds=0.01)
        _, rows, clipped = db.execute_readonly(query + " WHERE x < 1000) SELECT max(x) AS x FROM n")
        assert rows == [{"x": 1000}] and not clipped


def test_lock_wait_is_bounded_and_does_not_poison_reader(tmp_path) -> None:
    import time
    from sql_agent.database import QueryTimeout

    with closing(AgentDatabase(f"sqlite:///{tmp_path / 'lock.db'}")) as db:
        db.seed_demo_data()
        db.execute_readonly("SELECT 1")
        with db.engine.connect() as writer:
            writer.exec_driver_sql("BEGIN EXCLUSIVE")
            try:
                started = time.monotonic()
                with pytest.raises(QueryTimeout):
                    db.execute_readonly("SELECT COUNT(*) FROM sales", timeout_seconds=0.05)
                assert time.monotonic() - started < 1
            finally:
                writer.rollback()
        assert db.execute_readonly("SELECT COUNT(*) AS n FROM sales")[1] == [{"n": 8}]


@pytest.mark.parametrize("kwargs", [
    {"max_rows": -1}, {"max_rows": 0}, {"timeout_seconds": float("nan")}, {"timeout_seconds": -1},
])
def test_direct_query_requires_real_limits(tmp_path, kwargs) -> None:
    with closing(AgentDatabase(f"sqlite:///{tmp_path / 'bounds.db'}")) as db:
        with pytest.raises(ValueError):
            db.execute_readonly("SELECT 1", **kwargs)


def test_concurrent_memory_history_records_are_not_dropped() -> None:
    from concurrent.futures import ThreadPoolExecutor

    with closing(AgentDatabase("sqlite://")) as db:
        def record(i):
            db.record_history(str(i), "SELECT 1", 1, "completed")

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(record, range(24)))
        assert sorted(int(row["question"]) for row in db.history(limit=24)) == list(range(24))


def test_fail_closed_before_opening_an_unprotected_driver(monkeypatch) -> None:
    import sql_agent.database as adapter

    monkeypatch.setattr(adapter, "create_engine", lambda *a, **kw: pytest.fail("opened unsupported driver"))
    with pytest.raises(ValueError, match="SQLite"):
        AgentDatabase("otherdriver:///example")


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "getlimit"), reason="SQLite runtime limits require Python 3.11+")
def test_reader_limits_single_value_size() -> None:
    with closing(AgentDatabase("sqlite://")) as db, db.readonly_engine.connect() as reader:
        raw = reader.connection.dbapi_connection
        assert raw.getlimit(sqlite3.SQLITE_LIMIT_LENGTH) <= 8 * 1024 * 1024


def test_schema_quotes_reserved_names_and_matches_escaped_columns() -> None:
    with closing(AgentDatabase("sqlite://")) as db:
        with db.engine.begin() as connection:
            connection.exec_driver_sql('CREATE TABLE "order" ("select" INTEGER, "cost""tax" REAL)')
            connection.exec_driver_sql('CREATE TABLE inventory ("cost""net" INTEGER)')
        schema = db.schema_text('cost"tax')
        assert schema == '"order"("select" INTEGER, "cost""tax" REAL)'


def test_history_writer_does_not_store_obvious_credentials() -> None:
    with closing(AgentDatabase("sqlite://")) as db:
        db.record_history("token", "SELECT 1", 0, "failed", reason="password=example_value")
        with db.engine.connect() as connection:
            saved = connection.exec_driver_sql("SELECT reason FROM query_history").scalar_one()
        assert "example_value" not in saved


def test_negative_history_limit_cannot_disable_row_bounds() -> None:
    with closing(AgentDatabase("sqlite://")) as db:
        db.record_history("older", "SELECT 1", 1, "completed")
        db.record_history("newer", "SELECT 1", 1, "completed")
        with pytest.raises(ValueError):
            db.history(limit=-1)


def test_payload_counts_utf8_and_binary_across_rows(monkeypatch) -> None:
    import sql_agent.database as adapter

    monkeypatch.setattr(adapter, "MAX_RESULT_BYTES", 6, raising=False)
    with closing(AgentDatabase("sqlite://")) as db:
        assert db.execute_readonly("SELECT '中文' AS t")[1] == [{"t": "中文"}]
        with pytest.raises(OverflowError, match="字节"):
            db.execute_readonly("SELECT '中文' UNION ALL SELECT X'01'")


def test_result_limit_stops_consuming_rows_immediately(monkeypatch) -> None:
    import sql_agent.database as adapter

    monkeypatch.setattr(adapter, "MAX_RESULT_BYTES", 8)
    def rows():
        yield (1,)
        yield ("多",)
        pytest.fail("iterator consumed rows after the limit")

    with pytest.raises(adapter.ResultTooLarge):
        adapter.read_bounded_rows(rows(), 3)


def test_short_query_cannot_return_after_fetch_deadline(monkeypatch) -> None:
    import sql_agent.database as adapter
    from types import SimpleNamespace

    with closing(AgentDatabase("sqlite://")) as db:
        ticks = iter([0.0, 0.01, 2.0])
        monkeypatch.setattr(adapter, "time", SimpleNamespace(monotonic=lambda: next(ticks, 2.0)))
        with pytest.raises(adapter.QueryTimeout):
            db.execute_readonly("SELECT 1", timeout_seconds=1)
