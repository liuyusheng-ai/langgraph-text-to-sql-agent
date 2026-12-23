from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from sql_agent import AgentDatabase, TextToSQLAgent
from sql_agent.llm import DemoSQLGenerator


class ScriptedGenerator(DemoSQLGenerator):
    def __init__(self, sqls: list[str]) -> None:
        self.sqls = list(sqls)
        self.errors: list[str | None] = []

    def generate(self, question, schema, error=None):
        self.errors.append(error)
        return self.sqls.pop(0) if len(self.sqls) > 1 else self.sqls[0]


@pytest.fixture()
def database(tmp_path: Path) -> Iterator[AgentDatabase]:
    with closing(AgentDatabase(f"sqlite:///{tmp_path / 'test.db'}")) as db:
        db.seed_demo_data()
        yield db


def make_agent(database: AgentDatabase, **kwargs) -> TextToSQLAgent:
    return TextToSQLAgent(database, **kwargs)


def test_region_analysis_returns_rows_and_chart(database) -> None:
    result = make_agent(database).run("统计各地区销售额")
    assert result["status"] == "completed"
    assert result["columns"] == ["region", "total_amount"]
    assert len(result["rows"]) == 3
    assert result["chart"]["data"][0]["type"] == "bar"


def test_write_request_is_rejected_before_sql_generation(database) -> None:
    generator = ScriptedGenerator(["SELECT 1"])
    result = make_agent(database, generator=generator).run("删除全部销售数据")
    assert result["status"] == "rejected"
    assert generator.errors == []
    assert "不支持修改或删除" in result["explanation"]


@pytest.mark.parametrize("question", ["", "   ", "\n\t"])
def test_blank_question_is_rejected_not_executed(database, question) -> None:
    result = make_agent(database).run(question)
    assert result["status"] == "rejected"
    assert not result.get("rows")
    assert "问题为空" in result["explanation"]


def test_generated_dangerous_sql_is_blocked_after_bounded_repair(database) -> None:
    generator = ScriptedGenerator(["DROP TABLE sales"])
    result = make_agent(database, generator=generator, max_repairs=2).run("统计销售额")
    assert result["status"] == "rejected"
    assert result["repair_count"] == 2
    assert generator.errors[0] is None
    for error in generator.errors[1:]:
        assert error.startswith("仅允许 SELECT 或 WITH 查询")
        assert "上一次生成的 SQL：DROP TABLE sales" in error
    assert [attempt["error"] for attempt in result["attempts"]] == ["仅允许 SELECT 或 WITH 查询"] * 3


def test_execution_error_is_sent_back_for_repair(database) -> None:
    generator = ScriptedGenerator(["SELECT no_such_column FROM sales", "SELECT COUNT(*) AS n FROM sales"])
    result = make_agent(database, generator=generator).run("统计订单数")
    assert result["status"] == "completed"
    assert result["rows"] == [{"n": 8}]
    assert "no such column" in generator.errors[1]
    assert result["attempts"][0]["error"].startswith("查询执行失败")
    assert result["attempts"][1]["error"] is None


def test_execution_error_without_repair_budget_fails(database) -> None:
    generator = ScriptedGenerator(["SELECT no_such_column FROM sales"])
    result = make_agent(database, generator=generator, max_repairs=0).run("统计订单数")
    assert result["status"] == "failed"
    assert len(generator.errors) == 1


def test_repair_path_recovers_with_valid_sql(database) -> None:
    generator = ScriptedGenerator(["SELECT * FROM sales; DROP TABLE sales", "SELECT COUNT(*) AS n FROM sales"])
    result = make_agent(database, generator=generator).run("统计订单数")
    assert result["status"] == "completed"
    assert result["repair_count"] == 1
    assert result["rows"] == [{"n": 8}]


def test_row_limit_applies_even_when_a_cte_has_its_own_limit(database) -> None:
    sql = (
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 1000) "
        "SELECT x FROM n WHERE x IN (SELECT id FROM sales LIMIT 3) OR x > 0"
    )
    result = make_agent(database, generator=ScriptedGenerator([sql]), max_rows=50).run("统计")
    assert result["status"] == "completed"
    assert len(result["rows"]) == 50
    assert result["truncated"] is True  # 1000 rows matched, but only 50 were returned


def test_truncation_is_reported_when_database_returns_more_rows(database) -> None:
    agent = make_agent(database, max_rows=3)
    columns, rows, truncated = database.execute_readonly("SELECT * FROM sales", max_rows=3)
    assert (len(rows), truncated) == (3, True)
    assert agent.run("列出订单明细")["rows"].__len__() == 3


def test_readonly_connection_refuses_writes_even_without_validator(database) -> None:
    with pytest.raises(Exception, match="readonly|read-only|query_only|attempt to write"):
        database.execute_readonly("DELETE FROM sales")
    assert database.execute_readonly("SELECT COUNT(*) AS n FROM sales")[1] == [{"n": 8}]


def test_runaway_query_is_interrupted_by_timeout(database) -> None:
    sql = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT COUNT(*) AS c FROM n"
    agent = make_agent(database, generator=ScriptedGenerator([sql]), timeout_seconds=0.2)
    result = agent.run("统计")
    assert result["status"] == "timeout"
    assert result["elapsed_ms"] < 2000


def test_schema_retrieval_selects_relevant_tables(database) -> None:
    assert database.schema_text("各产品单价是多少").startswith("products(")
    assert not any(line.startswith("products(") for line in database.schema_text("各地区订单数").splitlines())
    # Foreign keys are shown so the model knows how to join.
    assert "product TEXT REFERENCES products(product)" in database.schema_text("火星天气")
    assert set(line.split("(")[0] for line in database.schema_text("火星天气").splitlines()) == {"products", "sales"}


def test_join_query_by_category(database) -> None:
    result = make_agent(database).run("按产品类别统计销售额")
    assert result["status"] == "completed"
    assert {row["category"] for row in result["rows"]} == {"平台", "服务"}


def test_query_history_records_success_and_rejection(database) -> None:
    agent = make_agent(database)
    agent.run("统计产品销售额")
    agent.run("删除全部销售数据")
    history = agent.database.history()
    assert [item["status"] for item in history] == ["rejected", "completed"]
    assert history[0]["reason"] == "只支持查询分析，不支持修改或删除数据"


@pytest.mark.parametrize("value", [":report", "A  B\tC\nD", "x -- y  /* z */"])
def test_sql_literal_is_returned_verbatim(database, value) -> None:
    generator = ScriptedGenerator([f"SELECT '{value}' AS label"])
    result = make_agent(database, generator=generator, max_repairs=0).run("查询标签")
    assert result["status"] == "completed"
    assert result["rows"] == [{"label": value}]


def test_column_named_interrupted_is_a_repairable_error(database) -> None:
    generator = ScriptedGenerator(["SELECT interrupted FROM sales", "SELECT 1 AS ok"])
    result = make_agent(database, generator=generator).run("统计")
    assert result["status"] == "completed"
    assert "no such column: interrupted" in generator.errors[1]
    assert result["rows"] == [{"ok": 1}]


def test_category_totals_respect_region(database) -> None:
    result = make_agent(database).run("华东按产品类别统计销售额")
    assert result["rows"] == [
        {"category": "平台", "total_quantity": 7, "total_amount": 11000.0},
        {"category": "服务", "total_quantity": 5, "total_amount": 7500.0},
    ]


def test_product_quantity_leader_is_ranked_by_quantity(database) -> None:
    result = make_agent(database).run("销量最多的产品")
    assert result["rows"] == [{"product": "Agent 工作台", "total_quantity": 12}]


def test_validation_and_execution_share_one_repair_budget(database) -> None:
    generator = ScriptedGenerator(["SELECT missing FROM sales", "DELETE FROM sales", "SELECT 1"])
    result = make_agent(database, generator=generator, max_repairs=1).run("统计")
    assert result["status"] == "rejected"
    assert result["repair_count"] == 1
    assert len(result["attempts"]) == len(generator.errors) == 2
    assert all(attempt["error"] for attempt in result["attempts"])
    assert not result["safe_sql"]
    assert database.history()[0]["sql_text"] == "DELETE FROM sales"


def test_question_limit_precedes_generation(database) -> None:
    generator = ScriptedGenerator(["SELECT 1 AS n"])
    agent = make_agent(database, generator=generator, max_question_chars=2)
    assert agent.run("订单")["rows"] == [{"n": 1}]
    rejected = agent.run("订单数")
    assert rejected["status"] == "rejected"
    assert "超过 2 个字符" in rejected["explanation"]
    assert generator.errors == [None]


def test_concurrent_requests_do_not_share_graph_state(database) -> None:
    from concurrent.futures import ThreadPoolExecutor

    agent = make_agent(database)
    questions = ["华北订单明细", "清空销售表", "华南订单明细", "华东订单明细"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(agent.run, questions))
    for question, result in zip(questions, results):
        assert result["question"] == question
        if question.startswith("清空"):
            assert result["status"] == "rejected"
            assert result["attempts"] == [] and not result.get("rows")
        else:
            assert result["status"] == "completed"
            assert {r["region"] for r in result["rows"]} == {question[:2]}
            assert len(result["attempts"]) == 1
    assert sorted(row["question"] for row in database.history()) == sorted(questions)


def test_empty_query_result_preserves_columns_without_a_chart(database) -> None:
    generator = ScriptedGenerator(["SELECT product, amount FROM sales WHERE 0"])
    result = make_agent(database, generator=generator).run("明细")
    assert result["status"] == "completed"
    assert result["columns"] == ["product", "amount"]
    assert result["rows"] == [] and result["chart"] is None
    assert result["truncated"] is False
    assert database.history()[0]["row_count"] == 0


@pytest.mark.parametrize(
    ("stage", "exception", "status"),
    [
        ("schema_text", RuntimeError("private details"), "failed"),
        ("generate", OSError("private details"), "failed"),
        ("generate", TimeoutError(), "timeout"),
        ("execute_readonly", RuntimeError(), "failed"),
        ("execute_readonly", RuntimeError("private details"), "failed"),
        ("execute_readonly", TimeoutError(), "timeout"),
    ],
)
def test_infrastructure_errors_are_recorded_without_sql_retry(
    database, monkeypatch, stage, exception, status
) -> None:
    generator = ScriptedGenerator(["SELECT 1 AS n"])

    def fail(*args, **kwargs):
        raise exception

    monkeypatch.setattr(generator if stage == "generate" else database, stage, fail)
    result = make_agent(database, generator=generator).run("统计")
    assert result["status"] == status
    assert result["repair_count"] == 0
    assert not result.get("rows")
    assert "private details" not in str(result)
    entry = database.history()[0]
    assert entry["status"] == status and entry["reason"]
    assert "private details" not in str(entry)
    if stage == "schema_text":
        assert not result["attempts"] and not generator.errors
    else:
        assert len(result["attempts"]) == 1
        assert result["attempts"][0]["error"] == entry["reason"]


def test_failed_explanation_and_history_do_not_lose_query_result(database, monkeypatch) -> None:
    def fail(*args, **kwargs):
        raise RuntimeError("private details")

    generator = ScriptedGenerator(["SELECT 1 AS n"])
    monkeypatch.setattr(generator, "explain", fail)
    monkeypatch.setattr(database, "record_history", fail)
    result = make_agent(database, generator=generator).run("统计")
    assert result["status"] == "completed" and result["rows"] == [{"n": 1}]
    assert "解释" in result["explanation"] and "历史" in result["explanation"]
    assert "private details" not in str(result)


def test_large_repair_budget_does_not_hit_graph_recursion_limit(database) -> None:
    generator = ScriptedGenerator(["SELECT unknown_column"] * 10 + ["SELECT 1 AS n"])
    result = make_agent(database, generator=generator, max_repairs=10).run("统计")
    assert result["repair_count"] == 10
    assert result["rows"] == [{"n": 1}]


@pytest.mark.parametrize("options", [
    {"max_rows": -1}, {"max_rows": True}, {"max_question_chars": 0},
    {"timeout_seconds": 0}, {"timeout_seconds": float("nan")},
    {"timeout_seconds": float("inf")}, {"max_repairs": -1}, {"max_repairs": 0.5},
])
def test_invalid_execution_limits_are_rejected(database, options) -> None:
    with pytest.raises(ValueError):
        make_agent(database, **options)


@pytest.mark.parametrize("sql", [
    "SELECT count(*) FROM query_history",
    "SELECT question FROM main.[Query_History]",
    "SELECT * FROM public_report",
    "SELECT name FROM sqlite_master",
    "SELECT randomblob(1)",
    "PRAGMA query_only = OFF",
])
def test_database_enforces_read_policy_without_text_validator(database, sql) -> None:
    database.record_history("历史问题", "SELECT 1", 1, "completed")
    with database.engine.begin() as connection:
        connection.exec_driver_sql("CREATE VIEW public_report AS SELECT question FROM query_history")
    with pytest.raises(PermissionError, match="read-only"):
        database.execute_readonly(sql)
    assert database.history()[0]["question"] == "历史问题"
    assert database.execute_readonly("SELECT COUNT(*) AS n FROM sales")[1] == [{"n": 8}]


@pytest.mark.parametrize(("count", "truncated"), [(49, False), (50, False), (51, True)])
def test_workflow_distinguishes_exact_limit_from_overflow(database, count, truncated) -> None:
    sql = (
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n "
        f"WHERE x < {count}) SELECT x AS __truncated, x AS n FROM n ORDER BY x DESC"
    )
    result = make_agent(database, generator=ScriptedGenerator([sql]), max_rows=50).run("统计")
    assert result["status"] == "completed"
    assert result["truncated"] is truncated
    assert ("仅返回前 50 行" in result["explanation"]) is truncated
    assert result["columns"] == ["__truncated", "n"]
    assert result["rows"] == [{"__truncated": x, "n": x} for x in range(count, max(0, count - 50), -1)]
    assert result["safe_sql"].endswith("LIMIT 50")
    with database.readonly_engine.connect() as connection:
        assert len(connection.exec_driver_sql(result["safe_sql"]).all()) == min(count, 50)


def test_generated_credentials_do_not_reach_feedback_or_history(database) -> None:
    marker = "example_value"
    generator = ScriptedGenerator([f"SELECT 'password={marker}'", "SELECT 1 AS n"])
    result = make_agent(database, generator=generator).run("查询")
    assert result["rows"] == [{"n": 1}]
    assert len(generator.errors) == 2
    assert marker not in str(generator.errors) + str(result) + str(database.history())


@pytest.mark.parametrize(("question", "expected"), [
    ("华东和华南合计销售额", [{"order_count": 5, "total_amount": 29100.0}]),
    ("对比华东和华南的销售额", [
        {"region": "华东", "total_amount": 18500.0}, {"region": "华南", "total_amount": 10600.0},
    ]),
    ("华东订单数", [{"order_count": 3}]),
    ("华南销量是多少", [{"total_quantity": 7}]),
    ("各地区平均订单金额", [
        {"region": "华北", "avg_amount": 6800.0}, {"region": "华东", "avg_amount": 6166.67},
        {"region": "华南", "avg_amount": 5300.0},
    ]),
])
def test_region_and_metric_are_not_silently_ignored(database, question, expected) -> None:
    result = make_agent(database).run(question)
    assert result["status"] == "completed"
    assert result["rows"] == expected


def test_overlong_sql_is_not_copied_to_history_or_the_next_prompt(database) -> None:
    long_sql = "SELECT '" + "x" * 5000 + "'"
    generator = ScriptedGenerator([long_sql, "SELECT 1 AS n"])
    result = make_agent(database, generator=generator).run("查询")
    assert result["rows"] == [{"n": 1}]
    assert "超过" in generator.errors[1] and long_sql not in generator.errors[1]
    assert long_sql not in str(result)
    blocked = make_agent(database, generator=ScriptedGenerator([long_sql]), max_repairs=0).run("查询")
    assert blocked["status"] == "rejected"
    assert long_sql not in str(database.history())


@pytest.mark.parametrize("question", [42, ["订单"], b"orders"])
def test_non_text_python_input_never_calls_the_model(database, question) -> None:
    generator = ScriptedGenerator(["SELECT 1"])
    result = make_agent(database, generator=generator).run(question)
    assert result["status"] == "rejected" and "文本" in result["explanation"]
    assert generator.errors == [] and database.history()[0]["status"] == "rejected"


@pytest.mark.parametrize("reply", [None, "", "  ", ["invalid"]])
def test_invalid_explanation_falls_back_to_query_summary(database, monkeypatch, reply) -> None:
    generator = ScriptedGenerator(["SELECT 1 AS n"])
    monkeypatch.setattr(generator, "explain", lambda *args: reply)
    result = make_agent(database, generator=generator).run("统计")
    assert result["rows"] == [{"n": 1}]
    assert "1 行" in result["explanation"]


def test_aggregate_payload_limit_stops_before_returning_partial_results(database, monkeypatch) -> None:
    import sql_agent.database as adapter

    monkeypatch.setattr(adapter, "MAX_RESULT_BYTES", 1024, raising=False)
    sql = "WITH RECURSIVE r(n,s) AS (SELECT 1,'x' UNION ALL SELECT n+1,s||s FROM r WHERE n<10) SELECT s FROM r,sales WHERE n=10"
    generator = ScriptedGenerator([sql])
    result = make_agent(database, generator=generator).run("统计")
    assert result["status"] == "failed" and "字节" in result["explanation"]
    assert not result["rows"] and len(generator.errors) == 1
    assert database.history()[0]["row_count"] == 0
    assert database.execute_readonly("SELECT 1 AS ok")[1] == [{"ok": 1}]


def test_trailing_comment_is_rejected_and_reason_reaches_repair(database) -> None:
    generator = ScriptedGenerator(["SELECT 1 AS n -- note", "SELECT 1 AS n"])
    result = make_agent(database, generator=generator).run("查询")
    assert "不允许 SQL 注释" in generator.errors[1]
    assert result["rows"] == [{"n": 1}] and result["repair_count"] == 1
