"""SQLAlchemy database adapter, read-only execution and a reproducible demo dataset."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import Any, TypeVar
from uuid import uuid4

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.dialects.sqlite import dialect as SQLiteDialect
from sqlalchemy.engine import URL, Connection, Engine, Row, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import QueuePool

from .safety import FORBIDDEN_FUNCTIONS, contains_credential, private_table, require_positive_int, require_timeout


MAX_RESULT_BYTES = 16 * 1024 * 1024
_Row = TypeVar("_Row", bound=Sequence[Any])


class ResultTooLarge(OverflowError):
    pass


class QueryTimeout(TimeoutError):
    pass


def _check_fetch_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise QueryTimeout("取数超过执行时限")


def _cell_bytes(value: Any) -> int:
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, bytes):
        return len(value)
    return 8


def read_bounded_rows(
    rows: Iterable[_Row], limit: int, *, has_marker: bool = False, deadline: float | None = None,
) -> list[_Row]:
    """Charge UTF-8 text, binary bytes and fixed-width scalar slots before retaining each row."""
    remaining = MAX_RESULT_BYTES
    fetched = []
    for row in islice(rows, limit):
        # The agent appends one internal flag. Compare the same payload as raw gold SQL.
        if has_marker and (type(row[-1]) is not int or row[-1] not in (0, 1)):
            raise ValueError("截断标记无效")
        for value in (row[:-1] if has_marker else row):
            remaining -= _cell_bytes(value)
            if remaining < 0:
                raise ResultTooLarge(f"查询结果超过 {MAX_RESULT_BYTES} 字节，请缩小范围或减少列")
        _check_fetch_deadline(deadline)
        fetched.append(row)
    _check_fetch_deadline(deadline)  # Also cover empty results and exhaustion of the cursor.
    return fetched


# Chinese words a user may say for each table or column; used by schema retrieval.
SCHEMA_ALIASES = {
    "sales": "销售 销量 订单 销售额 金额 明细",
    "sales.order_date": "日期 月份 月度 趋势 时间",
    "sales.region": "地区 区域 大区",
    "sales.product": "产品 商品",
    "sales.quantity": "销量 数量 件数",
    "sales.amount": "销售额 金额 收入",
    "products": "产品 商品 类别 品类 单价 价格",
    "products.category": "类别 品类 分类",
    "products.unit_price": "单价 价格 定价",
}


def _history_value(value: str | None) -> str | None:
    return "（已隐藏疑似凭据）" if value and contains_credential(value) else value


def _memory_url() -> URL:
    # Two engines and worker threads need separate connections to the same named database.
    return URL.create("sqlite+pysqlite", database=f"file:agent_{uuid4().hex}",
                      query={"mode": "memory", "cache": "shared", "uri": "true"})


def _engine(url: URL) -> Engine:
    if url.query.get("mode") == "memory":
        return create_engine(url, poolclass=QueuePool, connect_args={"check_same_thread": False})
    return create_engine(url)


class AgentDatabase:
    def __init__(
        self, database_url: str | URL = "sqlite:///data/analytics.db", *, memory_history: bool = False
    ) -> None:
        url = make_url(database_url)
        if url.drivername not in {"sqlite", "sqlite+pysqlite"}:
            raise ValueError("只支持已配置只读授权策略的 SQLite 驱动")
        if url.database in (None, "", ":memory:"):
            url = _memory_url()
        elif not url.query.get("uri"):
            Path(url.database).parent.mkdir(parents=True, exist_ok=True)
        self.engine = _engine(url)
        self.readonly_engine = _engine(url)
        event.listen(self.readonly_engine, "connect", configure_sqlite_reader)
        self._history_engine = _engine(_memory_url()) if memory_history else self.engine
        # SQLite shared-cache locks can fail immediately when a second history writer arrives.
        self._history_lock = Lock()
        try:
            self._create_history_table()
        except Exception:
            self.close()
            raise

    @classmethod
    def from_readonly_file(cls, path: Path) -> AgentDatabase:
        """Reflect and query a file in SQLite mode=ro. Store history outside the source."""
        uri = path.resolve(strict=True).as_uri()
        url = URL.create("sqlite+pysqlite", database=uri, query={"mode": "ro", "uri": "true"})
        return cls(url, memory_history=True)

    def close(self) -> None:
        self.readonly_engine.dispose()
        if self._history_engine is not self.engine:
            self._history_engine.dispose()
        self.engine.dispose()

    def _create_history_table(self) -> None:
        with self._history_engine.begin() as connection:
            connection.execute(text(
                """
                CREATE TABLE IF NOT EXISTS query_history (
                    id INTEGER PRIMARY KEY,
                    question TEXT NOT NULL,
                    sql_text TEXT NOT NULL,
                    row_count INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT,
                    elapsed_ms REAL,
                    created_at TEXT NOT NULL
                )
                """
            ))

    def seed_demo_data(self) -> None:
        with self.engine.begin() as connection:
            connection.execute(text(
                """
                CREATE TABLE IF NOT EXISTS products (
                    product TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    unit_price REAL NOT NULL
                )
                """
            ))
            connection.execute(text(
                """
                CREATE TABLE IF NOT EXISTS sales (
                    id INTEGER PRIMARY KEY,
                    order_date TEXT NOT NULL,
                    region TEXT NOT NULL,
                    product TEXT NOT NULL REFERENCES products(product),
                    quantity INTEGER NOT NULL,
                    amount REAL NOT NULL
                )
                """
            ))
            if connection.execute(text("SELECT COUNT(*) FROM sales")).scalar_one():
                return
            connection.execute(
                text("INSERT INTO products (product, category, unit_price) VALUES (:p, :c, :u)"),
                [
                    {"p": "Agent 工作台", "c": "平台", "u": 1400.0},
                    {"p": "知识库服务", "c": "服务", "u": 1500.0},
                    {"p": "数据分析助手", "c": "平台", "u": 1800.0},
                ],
            )
            rows = [
                ("2026-01-03", "华北", "Agent 工作台", 3, 4200.0),
                ("2026-01-07", "华东", "知识库服务", 5, 7500.0),
                ("2026-01-12", "华南", "数据分析助手", 2, 3600.0),
                ("2026-02-02", "华东", "Agent 工作台", 4, 5600.0),
                ("2026-02-11", "华北", "知识库服务", 6, 9000.0),
                ("2026-03-06", "华南", "Agent 工作台", 5, 7000.0),
                ("2026-03-18", "华东", "数据分析助手", 3, 5400.0),
                ("2026-04-09", "华北", "数据分析助手", 4, 7200.0),
            ]
            connection.execute(
                text(
                    "INSERT INTO sales (order_date, region, product, quantity, amount) "
                    "VALUES (:order_date, :region, :product, :quantity, :amount)"
                ),
                [dict(zip(("order_date", "region", "product", "quantity", "amount"), row)) for row in rows],
            )

    def tables(self) -> dict[str, list[str]]:
        """Column definitions per table; names that need quoting are quoted and foreign keys are shown."""
        inspector = inspect(self.engine)
        tables = {}
        for name in inspector.get_table_names():
            if private_table(name):
                continue
            references = {}
            for fk in inspector.get_foreign_keys(name):
                for local, remote in zip(fk["constrained_columns"], fk["referred_columns"] or fk["constrained_columns"]):
                    references[local] = f" REFERENCES {_quote(fk['referred_table'])}({_quote(remote)})"
            tables[name] = [
                f"{_quote(column['name'])} {column['type']}{references.get(column['name'], '')}"
                for column in inspector.get_columns(name)
            ]
        return tables

    def schema_text(self, question: str | None = None) -> str:
        """Schema of the tables relevant to the question (all tables when nothing matches)."""
        tables = self.tables()
        selected = [name for name in tables if question and _table_matches(name, tables[name], question)]
        chosen = selected or list(tables)
        return "\n".join(f"{_quote(name)}({', '.join(tables[name])})" for name in chosen)

    def execute_readonly(
        self, sql: str, max_rows: int = 200, timeout_seconds: float = 3.0, *, report_truncation: bool = False
    ) -> tuple[list[str], list[dict[str, Any]], bool]:
        """Run one validated SELECT; returns (columns, rows, truncated)."""
        require_positive_int("max_rows", max_rows)
        require_timeout(timeout_seconds)
        deadline = time.monotonic() + timeout_seconds
        with self.readonly_engine.connect() as connection:
            raw = connection.connection.dbapi_connection
            timed_out = False

            def check_deadline() -> int:
                nonlocal timed_out
                timed_out = time.monotonic() >= deadline
                return int(timed_out)

            raw.set_progress_handler(check_deadline, 1000)
            try:
                columns, fetched = _fetch(connection, sql, max_rows, deadline, report_truncation)
            except DBAPIError as exc:
                if timed_out:
                    raise QueryTimeout(f"查询超过 {timeout_seconds} 秒被中止") from exc
                if _sqlite_denied(exc):
                    raise PermissionError("read-only 策略禁止该数据库操作") from exc
                raise
            finally:
                raw.set_progress_handler(None, 0)
                connection.rollback()
        truncated = len(fetched) > max_rows
        if report_truncation:
            # The marker is positional so a user column with the same name is preserved.
            columns = columns[:-1]
            truncated = truncated or bool(fetched and fetched[0][-1])
        rows = [dict(zip(columns, row)) for row in fetched[:max_rows]]
        return columns, rows, truncated

    def record_history(
        self, question: str, sql: str, row_count: int, status: str,
        reason: str | None = None, elapsed_ms: float | None = None,
    ) -> None:
        with self._history_lock, self._history_engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO query_history (question, sql_text, row_count, status, reason, elapsed_ms, created_at) "
                    "VALUES (:question, :sql_text, :row_count, :status, :reason, :elapsed_ms, :created_at)"
                ),
                {
                    "question": _history_value(question),
                    "sql_text": _history_value(sql),
                    "row_count": row_count,
                    "status": status,
                    "reason": _history_value(reason),
                    "elapsed_ms": elapsed_ms,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            )

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        require_positive_int("limit", limit)
        with self._history_lock, self._history_engine.connect() as connection:
            result = connection.execute(
                text(
                    "SELECT id, question, sql_text, row_count, status, reason, elapsed_ms, created_at "
                    "FROM query_history ORDER BY id DESC LIMIT :limit"
                ),
                {"limit": limit},
            )
            items = [dict(row) for row in result.mappings()]
        # Older databases may contain unmasked entries. Never mutate them on read.
        for item in items:
            for key in ("question", "sql_text", "reason"):
                item[key] = _history_value(item[key])
        return items


def _fetch(
    connection: Connection, sql: str, max_rows: int, deadline: float, has_marker: bool,
) -> tuple[list[str], Sequence[Row]]:
    """Only retry SQLite lock contention, with the original query deadline."""
    while time.monotonic() < deadline:
        try:
            # text() interprets :name even inside SQL string literals.
            with connection.exec_driver_sql(sql) as result:
                columns = list(result.keys())
                rows = read_bounded_rows(result, max_rows + 1, has_marker=has_marker, deadline=deadline)
                return columns, rows
        except DBAPIError as exc:
            if not _sqlite_busy(exc):
                raise
            time.sleep(min(0.01, max(0, deadline - time.monotonic())))
    raise QueryTimeout("查询等待超过执行时限")


def _sqlite_denied(exc: DBAPIError) -> bool:
    # Python 3.10 has no sqlite_errorcode on exceptions.
    code = getattr(exc.orig, "sqlite_errorcode", None)
    if code is not None and code == sqlite3.SQLITE_AUTH:
        return True
    # Denied functions may use SQLITE_ERROR instead of SQLITE_AUTH.
    return "not authorized" in str(exc.orig) or "prohibited" in str(exc.orig)


def _sqlite_busy(exc: DBAPIError) -> bool:
    code = getattr(exc.orig, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(exc.orig).startswith(("database is locked", "database table is locked"))


def _authorize_read(action: int, arg1: str | None, arg2: str | None, _db, _source) -> int:
    """Check SQLite's resolved operations, including reads made through views."""
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and arg1 and not private_table(arg1):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and arg2 and arg2.casefold() not in FORBIDDEN_FUNCTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def configure_sqlite_reader(dbapi_connection: sqlite3.Connection, _record=None) -> None:
    # Waiting in SQLite's default busy handler bypasses the progress callback.
    dbapi_connection.execute("PRAGMA busy_timeout = 0")
    dbapi_connection.execute("PRAGMA query_only = ON")
    dbapi_connection.execute("PRAGMA trusted_schema = OFF")
    if hasattr(dbapi_connection, "setlimit"):
        current = dbapi_connection.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
        dbapi_connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, min(current, 8 * 1024 * 1024))
    dbapi_connection.set_authorizer(_authorize_read)


_SQLITE_KEYWORDS = SQLiteDialect().identifier_preparer.reserved_words


def _quote(identifier: str) -> str:
    """Quote identifiers with spaces or symbols so the model copies them into valid SQL."""
    if identifier.lower() not in _SQLITE_KEYWORDS and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", identifier):
        return identifier
    return '"' + identifier.replace('"', '""') + '"'


def _column_name(definition: str) -> str:
    quoted = re.match(r'"((?:[^"]|"")*)"', definition)
    if quoted:
        return quoted.group(1).replace('""', '"')
    return definition.split()[0]


def _table_matches(table: str, columns: list[str], question: str) -> bool:
    lowered = question.lower()
    names = [table] + [_column_name(column) for column in columns]
    aliases = " ".join(SCHEMA_ALIASES.get(key, "") for key in [table] + [f"{table}.{n}" for n in names[1:]])
    words = names + aliases.split()
    return any(re.search(re.escape(word.lower()), lowered) for word in words if word)
