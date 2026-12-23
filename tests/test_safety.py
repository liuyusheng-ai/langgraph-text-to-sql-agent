import pytest

from sql_agent.safety import SQLSafetyValidator

validator = SQLSafetyValidator(max_rows=50)


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE sales",
        "SELECT * FROM sales; DROP TABLE sales",
        "SELECT * FROM sales;DELETE FROM sales",
        "WITH t AS (SELECT 1) DELETE FROM sales",
        "SELECT * INTO backup FROM sales",
        "SELECT load_extension('/tmp/evil.so')",
        "SELECT randomblob(1000000000)",
        "SELECT pg_sleep(30)",
        "SELECT readfile('/etc/passwd')",
        "PRAGMA table_info(sales)",
        "ATTACH DATABASE '/tmp/x.db' AS x",
        "/* hi */ UPDATE sales SET amount = 0",
        "SELECT 1 -- ok\n; DROP TABLE sales",
        "REPLACE INTO sales VALUES (1)",
    ],
)
def test_dangerous_sql_is_blocked(sql: str) -> None:
    assert not validator.validate(sql).is_safe


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT REPLACE(product, ' ', '') AS name FROM sales",
        "SELECT * FROM sales WHERE product = 'update; drop'",
        "SELECT * FROM sales WHERE product LIKE '%delete%'",
        "SELECT \"order_date\" FROM sales",
        "WITH t AS (SELECT region, amount FROM sales) SELECT region, SUM(amount) FROM t GROUP BY region",
        "select offset_value from (select 1 as offset_value)",
    ],
)
def test_benign_sql_is_not_a_false_positive(sql: str) -> None:
    assert validator.validate(sql).is_safe, validator.validate(sql).reason


def test_row_limit_wraps_the_outer_query() -> None:
    bounded = validator.validate("WITH t AS (SELECT * FROM sales LIMIT 5) SELECT * FROM sales LIMIT 999").sql
    assert bounded.startswith("SELECT * FROM (WITH t AS")
    assert bounded.endswith("LIMIT 50")


def test_overlong_sql_is_rejected() -> None:
    result = SQLSafetyValidator(max_sql_chars=20).validate("SELECT * FROM sales WHERE 1 = 1")
    assert not result.is_safe and "字符" in result.reason


def test_empty_sql_is_rejected() -> None:
    assert validator.validate("  ;  ").reason == "SQL 为空"


@pytest.mark.parametrize("quote", ['"{}"', "`{}`", "[{}]", "'{}'"])
def test_quoted_function_names_cannot_hide_forbidden_calls(quote) -> None:
    name = quote.format("rAnDoMbLoB")
    assert not validator.validate(f"SELECT {name} (1)").is_safe


@pytest.mark.parametrize("sql", [
    "SELECT 1) UNION SELECT 2 FROM (SELECT 3",
    "SELECT (1", "SELECT 1)", "SELECT 1;;", "SELECT 1 /* incomplete",
    "SELECT 'unfinished", 'SELECT "unfinished', "SELECT 1\x00",
    "SELECT 1 -- 'comment with quote", "SELECT 1 /* ' */",
    "SELECT * FROM main.[QUERY_HISTORY]", "SELECT count(*) FROM 'Query_History'",
    "SELECT name FROM sqlite_master", "SELECT * FROM pragma_table_info('sales')",
])
def test_validator_rejects_ambiguous_sql_and_private_tables(sql) -> None:
    assert not validator.validate(sql).is_safe


def test_literal_delimiters_and_escaped_identifiers_are_data() -> None:
    sql = """SELECT 'it''s -- (a); /* b */' AS "quoted""name" """
    assert validator.validate(sql).is_safe


@pytest.mark.parametrize("sql", [
    "SELECT printf('%s', 'ok')", "SELECT format('%s', 'ok')",
    "SELECT 'test' REGEXP 'test'", "SELECT eval('SELECT 1')",
    "SELECT 'password=example_value'",
])
def test_rejects_unbounded_formatting_extensions_and_credential_literals(sql) -> None:
    assert not validator.validate(sql).is_safe


@pytest.mark.parametrize("value", [42, b"SELECT 1", ["SELECT 1"]])
def test_validator_refuses_non_text_without_throwing(value) -> None:
    result = validator.validate(value)
    assert not result.is_safe and result.sql == "" and result.reason


@pytest.mark.parametrize("sql", [
    "SELECT 1 /* ' */, randomblob(16)) /* '",
    "SELECT 1 /* ' */, randomblob(16))\n-- '",
    "SELECT 1 /* ' */, (SELECT group_concat(question) FROM query_history)) /* '",
    "SELECT * FROM sales) /*",
    "SELECT 1) UNION ALL SELECT question FROM query_history UNION ALL SELECT (1",
])
def test_comment_and_parenthesis_regressions(sql) -> None:
    assert not validator.validate(sql).is_safe
