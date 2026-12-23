"""Six-node LangGraph workflow for safe Text-to-SQL analysis."""

from __future__ import annotations

import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy.exc import DBAPIError

from .charting import build_chart_spec
from .database import AgentDatabase, ResultTooLarge
from .llm import DemoSQLGenerator, SQLGenerator
from .safety import SQLSafetyValidator, contains_credential, require_positive_int, require_timeout

# Requests to change or remove data are refused before any SQL is generated.
WRITE_INTENT = re.compile(
    r"删除|删掉|清空|清除|修改|更新|改成|插入|新增一条|添加一条|写入|新建|创建|建表|删表|备份表|授权|"
    r"\b(drop|delete|update|insert|truncate|alter|create|grant)\b",
    flags=re.I,
)


class Attempt(TypedDict):
    sql: str
    error: str | None


class QueryState(TypedDict, total=False):
    question: str
    intent: str
    schema: str
    sql: str
    safe_sql: str
    repairable: bool
    validation_error: str | None
    rejection: str | None
    repair_count: int
    attempts: list[Attempt]
    columns: list[str]
    rows: list[dict[str, Any]]
    truncated: bool
    explanation: str
    chart: dict[str, Any] | None
    status: str
    elapsed_ms: float


class TextToSQLAgent:
    def __init__(
        self,
        database: AgentDatabase,
        generator: SQLGenerator | None = None,
        max_rows: int = 200,
        max_repairs: int = 1,
        timeout_seconds: float = 3.0,
        max_question_chars: int = 500,
        schema_retrieval: bool = False,
        max_sql_chars: int = 2000,
    ) -> None:
        if type(max_repairs) is not int or max_repairs < 0:
            raise ValueError("max_repairs 必须为非负整数")
        require_positive_int("max_question_chars", max_question_chars)
        require_timeout(timeout_seconds)
        self.database = database
        self.generator = generator or DemoSQLGenerator()
        self.validator = SQLSafetyValidator(max_rows=max_rows, max_sql_chars=max_sql_chars)
        self.max_rows = max_rows
        self.max_repairs = max_repairs
        self.timeout_seconds = timeout_seconds
        self.max_question_chars = max_question_chars
        # Keyword retrieval may drop tables needed for joins. Default to the full schema.
        self.schema_retrieval = schema_retrieval
        self.graph = self._build_graph()

    def _build_graph(self):
        graph = StateGraph(QueryState)
        graph.add_node("understand_question", self._understand_question)
        graph.add_node("retrieve_schema", self._retrieve_schema)
        graph.add_node("generate_sql", self._generate_sql)
        graph.add_node("validate_sql", self._validate_sql)
        graph.add_node("execute_sql", self._execute_sql)
        graph.add_node("explain_result", self._explain_result)

        graph.add_edge(START, "understand_question")
        graph.add_conditional_edges(
            "understand_question",
            lambda state: "reject" if state.get("rejection") else "continue",
            {"continue": "retrieve_schema", "reject": "explain_result"},
        )
        graph.add_conditional_edges(
            "retrieve_schema",
            lambda state: "generate_sql" if state["status"] == "schema_loaded" else "explain_result",
            ["generate_sql", "explain_result"],
        )
        graph.add_conditional_edges(
            "generate_sql",
            lambda state: "validate_sql" if state["status"] == "sql_generated" else "explain_result",
            ["validate_sql", "explain_result"],
        )
        graph.add_conditional_edges(
            "validate_sql",
            self._after_attempt,
            {"execute": "execute_sql", "repair": "generate_sql", "explain": "explain_result"},
        )
        graph.add_conditional_edges(
            "execute_sql",
            self._after_attempt,
            {"repair": "generate_sql", "explain": "explain_result"},
        )
        graph.add_edge("explain_result", END)
        return graph.compile()

    def run(self, question: str) -> QueryState:
        started = time.perf_counter()
        initial: QueryState = {"question": "", "repair_count": 0, "attempts": [], "status": "started"}
        if not isinstance(question, str):
            initial.update(question="（无效输入）", rejection="问题必须为文本")
        elif len(question.strip()) > self.max_question_chars:
            initial.update(question="（问题过长）", rejection=f"问题超过 {self.max_question_chars} 个字符")
        elif contains_credential(question):
            initial.update(question="（问题已隐藏）", rejection="请移除问题中的密码或访问凭据")
        else:
            initial["question"] = question.strip()
        result = self.graph.invoke(
            initial,
            # Each extra attempt can visit generation, validation and execution.
            config={"recursion_limit": 8 + 3 * self.max_repairs},
        )
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
        try:
            self.database.record_history(
                result["question"] or "(空)",
                result.get("safe_sql") or result.get("sql") or "",
                len(result.get("rows") or []),
                result["status"],
                reason=result.get("rejection") or result.get("validation_error"),
                elapsed_ms=result["elapsed_ms"],
            )
        except Exception:
            result["explanation"] += "（查询历史保存失败）"
        return result

    def _understand_question(self, state: QueryState) -> QueryState:
        question = state["question"]
        if state.get("rejection"):
            return {"intent": "invalid"}
        if not question:
            return {"intent": "invalid", "rejection": "问题为空"}
        if WRITE_INTENT.search(question):
            return {"intent": "write", "rejection": "只支持查询分析，不支持修改或删除数据"}
        return {"intent": "analysis", "rejection": None, "status": "understood"}

    def _retrieve_schema(self, state: QueryState) -> QueryState:
        question = state["question"] if self.schema_retrieval else None
        try:
            schema = self.database.schema_text(question)
        except Exception:
            return {"status": "failed", "validation_error": "无法读取数据库结构，请检查数据库连接和访问权限"}
        return {"schema": schema, "status": "schema_loaded"}

    def _generate_sql(self, state: QueryState) -> QueryState:
        error = state.get("validation_error")
        repair_count = state.get("repair_count", 0) + (1 if error else 0)
        if error and state.get("sql"):
            # The generator sees what it wrote last time and why it was rejected or failed.
            error = f"{error}\n上一次生成的 SQL：{state['sql']}"
        attempts = list(state.get("attempts") or [])
        try:
            sql = self.generator.generate(state["question"], state.get("schema", ""), error)
            if not isinstance(sql, str):
                raise TypeError("SQL 生成器应返回文本")
        except Exception as exc:
            timeout = isinstance(exc, TimeoutError)
            reason = "生成 SQL 超时" if timeout else "生成 SQL 失败，请检查生成器配置和服务状态"
            return {
                "status": "timeout" if timeout else "failed", "validation_error": reason,
                "sql": "", "safe_sql": "", "repair_count": repair_count,
                "attempts": attempts + [{"sql": "", "error": reason}],
            }
        problem = self.validator.storage_error(sql)
        if problem:
            sql = ""
        attempts.append({"sql": sql, "error": None})
        return {
            "sql": sql, "safe_sql": "", "repair_count": repair_count, "attempts": attempts,
            "validation_error": problem, "status": "sql_generated",
        }

    @staticmethod
    def _record_attempt_error(state: QueryState, error: str | None) -> list[Attempt]:
        attempts = list(state.get("attempts") or [])
        if attempts:
            attempts[-1] = {**attempts[-1], "error": error}
        return attempts

    def _validate_sql(self, state: QueryState) -> QueryState:
        if state.get("validation_error"):
            return {"status": "blocked", "attempts": self._record_attempt_error(state, state["validation_error"])}
        result = self.validator.validate(state.get("sql", ""), report_truncation=True)
        if result.is_safe:
            return {"safe_sql": result.sql, "validation_error": None, "status": "validated"}
        return {
            "safe_sql": "", "validation_error": result.reason, "status": "blocked",
            "attempts": self._record_attempt_error(state, result.reason),
        }

    def _after_attempt(self, state: QueryState) -> str:
        if state["status"] == "validated":
            return "execute"
        can_repair = state["status"] == "blocked" or (
            state["status"] == "failed" and state.get("repairable", False)
        )
        if can_repair and state["repair_count"] < self.max_repairs:
            return "repair"
        return "explain"

    def _execute_sql(self, state: QueryState) -> QueryState:
        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(
            self.database.execute_readonly, state["safe_sql"], self.max_rows, self.timeout_seconds,
            report_truncation=True,
        )
        try:
            # The database enforces the timeout itself where it can (SQLite); this is the outer bound.
            columns, rows, truncated = future.result(timeout=self.timeout_seconds + 1)
            return {"columns": columns, "rows": rows, "truncated": truncated, "status": "executed"}
        except (TimeoutError, FutureTimeout):  # two different classes before Python 3.11
            error = "查询执行超时"
            return {
                "columns": [], "rows": [], "validation_error": error, "status": "timeout",
                "attempts": self._record_attempt_error(state, error),
            }
        except Exception as exc:
            detail = _repair_hint(exc)
            message = str(exc) if isinstance(exc, ResultTooLarge) else detail or "请检查数据库状态和访问权限"
            error = f"查询执行失败：{message}"
            return {
                "columns": [], "rows": [], "validation_error": error, "status": "failed",
                "repairable": detail is not None,
                "attempts": self._record_attempt_error(state, error),
            }
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def _explain_result(self, state: QueryState) -> QueryState:
        reason = state.get("rejection") or state.get("validation_error")
        if reason:
            status = state.get("status") if state.get("status") in {"timeout", "failed"} else "rejected"
            prefix = "请求未执行" if status == "rejected" else "请求未完成"
            return {"explanation": f"{prefix}：{reason}", "chart": None, "status": status}
        columns, rows = state.get("columns", []), state.get("rows", [])
        try:
            explanation = self.generator.explain(state["question"], columns, rows)
        except Exception:
            explanation = None
        if not isinstance(explanation, str) or not explanation.strip():
            explanation = f"查询返回 {len(rows)} 行，结果解释暂不可用。"
        if state.get("truncated"):
            explanation += f"（结果超过 {self.max_rows} 行，仅返回前 {self.max_rows} 行）"
        return {"explanation": explanation, "chart": build_chart_spec(columns, rows), "status": "completed"}


def _repair_hint(exc: Exception) -> str | None:
    """Only send actionable SQLite diagnostics to the generator, never the driver traceback."""
    if not isinstance(exc, DBAPIError) or not isinstance(exc.orig, sqlite3.OperationalError):
        return None
    message = str(exc.orig)
    if re.fullmatch(r"(?:no such (?:column|table|function)|ambiguous column name): [\w. ]+", message):
        return message[:300]
    if "syntax error" in message or message == "incomplete input":
        return "SQL syntax error"
    if message.startswith(("misuse of ", "wrong number of arguments to function ")):
        return "请检查函数参数和聚合方式"
    return None
