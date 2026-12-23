"""FastAPI entrypoint for the Text-to-SQL Agent."""

from __future__ import annotations

import math
import os
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.engine import make_url

from sql_agent import AgentDatabase, TextToSQLAgent


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)


class ErrorResponse(BaseModel):
    detail: str | list[dict[str, Any]]


_DATABASE_ERROR = {"model": ErrorResponse, "description": "数据库不可用，请检查 SQLite 配置和访问权限。"}


class QueryResponse(BaseModel):
    question: str
    sql: str | None
    status: str
    explanation: str
    columns: list[str]
    rows: list[dict[str, Any]]
    chart: dict[str, Any] | None
    truncated: bool = False
    elapsed_ms: float | None = None


_init_lock = Lock()


def _open_database() -> AgentDatabase:
    configured = os.getenv("DATABASE_URL")
    url = make_url(configured or "sqlite:///data/analytics.db")
    if url.drivername not in {"sqlite", "sqlite+pysqlite"} or url.query:
        raise ValueError("演示服务只支持普通 SQLite 文件路径或内存库")
    if configured and url.database and url.database != ":memory:" and Path(url.database).exists():
        return AgentDatabase.from_readonly_file(Path(url.database))
    database = AgentDatabase(url, memory_history=bool(configured))
    try:
        database.seed_demo_data()
        return database
    except Exception:
        database.close()
        raise


def _get_agent() -> TextToSQLAgent:
    with _init_lock:
        if app.state.agent is None:
            try:
                app.state.agent = TextToSQLAgent(_open_database())
            except Exception:
                raise HTTPException(503, "无法打开数据库，请检查 SQLite 路径与访问权限") from None
        return app.state.agent


@asynccontextmanager
async def lifespan(application: FastAPI):
    try:
        yield
    finally:
        if application.state.agent is not None:
            application.state.agent.database.close()
            application.state.agent = None


app = FastAPI(
    lifespan=lifespan,
    title="LangGraph Text-to-SQL Agent",
    version="1.0.0",
    description="Natural-language analytics with bounded read-only SQL execution.",
)
app.state.agent = None


@app.exception_handler(RequestValidationError)
async def invalid_input(_request: Request, exc: RequestValidationError) -> JSONResponse:
    # The default validation response can echo an entire question or malformed JSON body.
    details = []
    for error in exc.errors():
        location = error.get("loc", ())
        if location == ("body", "question"):
            message = "question 必须为 1 至 500 个字符的文本"
        elif location == ("query", "limit"):
            message = "limit 必须是整数"
        else:
            message = "请求格式不正确"
        details.append({"loc": location, "type": error["type"], "msg": message})
    return JSONResponse(status_code=422, content={"detail": details})


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/api/query",
    response_model=QueryResponse,
    responses={
        422: {"model": ErrorResponse, "description": "问题不符合输入要求，或结果不能无损表示为 JSON。"},
        503: _DATABASE_ERROR,
    },
)
def query(request: QueryRequest) -> QueryResponse:
    """用 status 区分 completed、rejected、failed 和 timeout。

    truncated 为 true 表示匹配行数超过返回上限。elapsed_ms 不包括历史写入和 HTTP 传输。
    """
    result = _get_agent().run(request.question)
    for row in result.get("rows", []):
        for value in row.values():
            if isinstance(value, bytes) or (isinstance(value, float) and not math.isfinite(value)):
                raise HTTPException(422, "查询结果含二进制或非有限数值，无法无损表示为 JSON")
    return QueryResponse(
        question=result["question"],
        sql=result.get("safe_sql") or result.get("sql"),
        status=result.get("status", "unknown"),
        explanation=result.get("explanation", ""),
        columns=result.get("columns", []),
        rows=result.get("rows", []),
        chart=result.get("chart"),
        truncated=bool(result.get("truncated")),
        elapsed_ms=result.get("elapsed_ms"),
    )


@app.get("/api/history", responses={503: _DATABASE_ERROR})
def history(limit: int = 20) -> dict[str, Any]:
    """按记录 ID 倒序返回最近的查询。limit 默认 20，超界时限制为 1 至 100。"""
    bounded_limit = min(max(limit, 1), 100)
    database = _get_agent().database
    try:
        return {"items": database.history(bounded_limit)}
    except Exception:
        raise HTTPException(503, "查询历史暂时不可用") from None

