"""SQL safety rules applied to every statement before it reaches the database."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

# Statements and clauses that change data, schema, permissions or the connection.
FORBIDDEN_KEYWORDS = {
    "INSERT", "UPDATE", "DELETE", "MERGE", "UPSERT", "DROP", "ALTER", "CREATE",
    "TRUNCATE", "GRANT", "REVOKE", "ATTACH", "DETACH", "PRAGMA", "VACUUM",
    "REINDEX", "ANALYZE", "COPY", "CALL", "EXEC", "EXECUTE", "INTO", "LOCK", "SET",
}

# Functions that read or write files, load native code, or exist mainly to stall the server.
FORBIDDEN_FUNCTIONS = {
    "load_extension", "readfile", "writefile", "edit", "fts3_tokenizer",
    "randomblob", "zeroblob", "printf", "format", "regexp", "eval",  # SQLite
    "pg_sleep", "pg_read_file", "pg_read_binary_file", "pg_ls_dir",
    "lo_import", "lo_export", "lo_unlink", "dblink", "dblink_exec",
    "pg_terminate_backend", "pg_cancel_backend", "set_config",
    "pg_reload_conf", "pg_rotate_logfile", "pg_promote",        # PostgreSQL
    "sleep", "benchmark", "load_file",                           # MySQL
}

_CREDENTIAL = re.compile(
    r"""(?:api[_-]?key|access[_-]?token|password|passwd|secret|密码|密钥)["']?\s*[:=：]"""
    r"|\bbearer\s+\S+|://[^\s/@:]+:[^\s/@]+@",
    re.I,
)


def contains_credential(text: str) -> bool:
    """Conservatively detect common credential assignments before storing or forwarding them."""
    return bool(_CREDENTIAL.search(text))


_STRING_OR_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`(?:[^`]|``)*`|\[[^\]]*\]")


def require_positive_int(name: str, value: int) -> None:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} 必须为正整数")


def require_timeout(seconds: float) -> None:
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("timeout_seconds 必须为有限正数")


def private_table(name: str) -> bool:
    lowered = name.casefold()
    return lowered == "query_history" or lowered.startswith(("sqlite_", "pragma_"))


def _check_structure(statement: str, code: str) -> str | None:
    # Reject ambiguous text instead of rewriting it into a different statement.
    if "\x00" in statement or re.search(r"""['"\x60\[\]]""", code):
        return "SQL 含未闭合的引号或无效字符"
    if "--" in code or "/*" in code or "*/" in code:
        return "不允许 SQL 注释"
    if ";" in code:
        return "仅允许执行一条 SQL"
    depth = 0
    for char in code:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return "SQL 括号不匹配"
    if depth:
        return "SQL 括号不匹配"
    if re.search(r"\bREGEXP\b", code, re.I):
        return "不允许执行正则表达式"
    if any(private_table(word) for word in re.findall(r"\w+", code)):
        return "不允许查询历史或数据库内部表"
    for match in _STRING_OR_QUOTED.finditer(statement):
        name = match.group()[1:-1].casefold()
        if private_table(name):
            return "不允许查询历史或数据库内部表"
        if name in FORBIDDEN_FUNCTIONS and statement[match.end():].lstrip().startswith("("):
            return f"检测到禁止的数据库函数：{name}"
    return None


@dataclass(frozen=True)
class ValidationResult:
    is_safe: bool
    sql: str
    reason: str | None = None


class SQLSafetyValidator:
    """Allow exactly one SELECT/WITH statement, and bound how many rows it can return."""

    def __init__(self, max_rows: int = 200, max_sql_chars: int = 2000) -> None:
        require_positive_int("max_rows", max_rows)
        require_positive_int("max_sql_chars", max_sql_chars)
        self.max_rows = max_rows
        self.max_sql_chars = max_sql_chars

    def storage_error(self, sql: str) -> str | None:
        """Reject data that must not be placed in graph state, feedback or logs."""
        if not isinstance(sql, str):
            return "SQL 必须为文本"
        if len(sql) > self.max_sql_chars:
            return f"SQL 超过 {self.max_sql_chars} 个字符"
        if contains_credential(sql):
            return "SQL 疑似包含凭据"
        return None

    def validate(self, sql: str, *, report_truncation: bool = False) -> ValidationResult:
        problem = self.storage_error(sql)
        if problem:
            return ValidationResult(False, "", problem)
        statement = sql.strip().removesuffix(";").strip()
        if not statement:
            return ValidationResult(False, "", "SQL 为空")

        # Keywords and semicolons inside string literals or quoted names are data, not SQL.
        code = _STRING_OR_QUOTED.sub(" ? ", statement)
        problem = _check_structure(statement, code)
        if problem:
            return ValidationResult(False, statement, problem)
        upper = code.upper()
        if not re.match(r"(SELECT|WITH)\b", upper):
            return ValidationResult(False, statement, "仅允许 SELECT 或 WITH 查询")

        keywords = sorted(k for k in FORBIDDEN_KEYWORDS if re.search(rf"\b{k}\b", upper))
        if re.search(r"\bREPLACE\s+INTO\b", upper):
            keywords.append("REPLACE INTO")
        if keywords:
            return ValidationResult(False, statement, f"检测到禁止的写操作或管理命令：{', '.join(keywords)}")

        functions = sorted(f for f in FORBIDDEN_FUNCTIONS if re.search(rf"\b{f}\s*\(", code, flags=re.I))
        if functions:
            return ValidationResult(False, statement, f"检测到禁止的数据库函数：{', '.join(functions)}")

        return ValidationResult(True, self._bound_rows(statement, report_truncation))

    def _bound_rows(self, sql: str, report_truncation: bool) -> str:
        # The extra row stays inside SQLite. Only a flag crosses the outer LIMIT.
        if report_truncation:
            return (
                f"SELECT *, COUNT(*) OVER () > {self.max_rows} AS __truncated "
                f"FROM (SELECT * FROM ({sql}) LIMIT {self.max_rows + 1}) AS bounded_result "
                f"LIMIT {self.max_rows}"
            )
        return f"SELECT * FROM ({sql}) AS bounded_result LIMIT {self.max_rows}"
