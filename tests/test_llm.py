import io
import json
import urllib.request

import pytest

from sql_agent.llm import OllamaSQLGenerator, extract_sql
from sql_agent.safety import SQLSafetyValidator


@pytest.mark.parametrize("text", [
    "```sqlite\nSELECT 1; DROP TABLE t\n```",
    "SQL follows: SELECT 1; DROP TABLE t",
    "DELETE FROM t",
])
def test_extraction_cannot_make_a_dangerous_statement_executable(text) -> None:
    assert not SQLSafetyValidator().validate(extract_sql(text)).is_safe


def test_model_call_includes_schema_and_last_error_and_closes_response(monkeypatch) -> None:
    payload = {"message": {"content": "```sql\nSELECT COUNT(*) FROM sales\n```"},
               "prompt_eval_count": 12, "eval_count": 7}
    response = io.BytesIO(json.dumps(payload).encode())
    requests = []

    def fake_open(request, timeout):
        requests.append((request.full_url, json.loads(request.data), timeout))
        return response

    monkeypatch.setattr(urllib.request, "urlopen", fake_open)
    generator = OllamaSQLGenerator(timeout_seconds=5)
    sql = generator.generate("订单数", "sales(id)", "no such column: bad\n上一次生成的 SQL：SELECT bad")
    assert sql == "SELECT COUNT(*) FROM sales"
    assert response.closed
    assert len(requests) == 1
    url, body, timeout = requests[0]
    assert url == "http://localhost:11434/api/chat" and timeout == 5
    assert body["stream"] is False and body["think"] is False
    assert body["options"]["temperature"] == 0
    prompt = body["messages"][-1]["content"]
    assert all(part in prompt for part in ["sales(id)", "订单数", "no such column: bad", "SELECT bad"])
    assert len(generator.calls) == 1
    assert generator.calls[0]["prompt_tokens"] == 12 and generator.calls[0]["completion_tokens"] == 7


@pytest.mark.parametrize("payload", [
    {"error": "private details"},
    {"done": False, "message": {"content": "SELECT 1"}},
    {"done_reason": "length", "message": {"content": "SELECT 1"}},
    {"message": {"content": None}},
    {"message": {"content": "   "}},
    {"message": {"content": "SELECT 1"}, "eval_count": -1},
])
def test_incomplete_model_reply_is_not_executed_or_counted(monkeypatch, payload) -> None:
    response = io.BytesIO(json.dumps(payload).encode())
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: response)
    generator = OllamaSQLGenerator()
    with pytest.raises(ValueError, match="模型"):
        generator.generate("统计", "sales(id)")
    assert not generator.calls
    assert response.closed


@pytest.mark.parametrize("reply", [
    "DELETE FROM t; SELECT 1",
    "```sql\nDELETE FROM t\n```\n```sql\nSELECT 1\n```",
    "SELECT 1;\n```sql\nSELECT 2\n```",
])
def test_multiple_commands_cannot_be_reduced_to_the_last_query(reply) -> None:
    assert not SQLSafetyValidator().validate(extract_sql(reply)).is_safe


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_model_timeout_must_be_positive_and_finite(timeout) -> None:
    with pytest.raises(ValueError):
        OllamaSQLGenerator(timeout_seconds=timeout)


def test_large_response_stops_before_parsing_unbounded_json(monkeypatch) -> None:
    response = io.BytesIO(json.dumps({"message": {"content": "x" * (2 * 1024 * 1024)}}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: response)
    generator = OllamaSQLGenerator()
    with pytest.raises(ValueError, match="过大"):
        generator.generate("统计", "sales(id)")
    assert response.closed and not generator.calls


@pytest.mark.parametrize("reply", [
    "以下是 SQL：\n```sql SELECT 1```",
    "```sqlite\nSELECT 1\n```\n这是查询结果。",
    "<think>x</think>\n```sql\nSELECT 1\n```",
])
def test_single_fence_with_non_sql_context(reply) -> None:
    assert extract_sql(reply) == "SELECT 1"


@pytest.mark.parametrize("reply", [
    "SQL: SELECT 1", "前言DELETE FROM t\n```sql SELECT 1```",
    "```sql SELECT 1```\nPRAGMA user_version", "<think>SELECT 2;</think>```sql SELECT 1```",
    "<think>未结束\n```sql SELECT 1```", "```sql SELECT 1 -- comment```",
])
def test_sql_or_incomplete_markup_outside_block_is_not_discarded(reply) -> None:
    assert not SQLSafetyValidator().validate(extract_sql(reply)).is_safe


def test_prompt_explains_comment_and_formatting_rules() -> None:
    prompt = OllamaSQLGenerator.SYSTEM_PROMPT.lower()
    assert "comment" in prompt and "printf" in prompt and "format" in prompt


@pytest.mark.parametrize("outside", ["BEGIN TRANSACTION", "ROLLBACK", "COMMIT", "SAVEPOINT x", "RELEASE x"])
def test_transaction_commands_outside_a_block_are_never_dropped(outside) -> None:
    reply = f"{outside}\n```sql SELECT 1```"
    assert not SQLSafetyValidator().validate(extract_sql(reply)).is_safe
