"""Isolated metric and CLI tests. No model, external dataset or saved report is used."""

import json
import sqlite3
import sys
from contextlib import closing

import pytest

from eval import run_bird_eval as bird
from eval import run_eval as offline


@pytest.mark.parametrize("module", [bird, offline])
def test_percentile_uses_nearest_rank(module) -> None:
    assert module.percentile(list(range(20, 0, -1)), 95) == 19
    assert module.percentile([1, 2], 50) == 1


def test_offline_scoring_preserves_multiplicity_and_column_order() -> None:
    expected = offline.as_bag([(1, 2.001), (1, 2.0), (3, 4)])
    assert expected == offline.as_bag([(3, 4), (1, 2), (1, 2)])
    assert expected != offline.as_bag([(3, 4), (1, 2)])
    assert expected != offline.as_bag([(4, 3), (1, 2), (1, 2)])


def test_gold_overflow_is_not_a_partial_answer(monkeypatch) -> None:
    monkeypatch.setattr(bird, "MAX_ROWS", 2)
    with closing(sqlite3.connect(":memory:")) as db:
        assert bird.run_sql(db, "SELECT 1 UNION ALL SELECT 1", 1) == {(1,)}
        with pytest.raises(OverflowError):
            bird.run_sql(db, "SELECT 1 UNION ALL SELECT 1 UNION ALL SELECT 2", 1)


@pytest.fixture()
def dataset(tmp_path, monkeypatch):
    path = tmp_path / "dev_databases" / "demo"
    path.mkdir(parents=True)
    with closing(sqlite3.connect(path / "demo.sqlite")) as db:
        db.execute("CREATE TABLE example (a INTEGER)")
    items = [
        {"question_id": i, "question": str(i), "difficulty": "simple", "db_id": "demo", "SQL": "SELECT 1"}
        for i in range(3)
    ]
    (tmp_path / "mini_dev_sqlite.json").write_text(json.dumps(items))
    monkeypatch.setattr(bird.OllamaSQLGenerator, "_chat", lambda *_: pytest.fail("unexpected model call"))

    def invoke(*options):
        monkeypatch.setattr(sys, "argv", ["run_bird_eval.py", "--data-dir", str(tmp_path),
                                         "--out", str(tmp_path / "report"), *options])
        return bird.main()

    return invoke


def test_safety_only_does_not_start_a_model_or_write_reports(dataset, tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(bird, "OllamaSQLGenerator", lambda **kw: pytest.fail("unexpected model"))
    assert dataset("--safety-only") == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {"total": 3, "gold_sql_blocked": [], "questions_refused": []}
    assert not (tmp_path / "report").exists()


def test_bird_scores_actual_result_once_and_computes_delta_from_counts(dataset, tmp_path, monkeypatch) -> None:
    predictions = iter(["SELECT 1", "SELECT missing", "SELECT 1", "SELECT 0"])
    monkeypatch.setattr(bird.OllamaSQLGenerator, "generate", lambda *args: next(predictions))
    gold_queries = []
    run_sql = bird.run_sql

    def trace(db, sql, timeout):
        gold_queries.append(sql)
        return run_sql(db, sql, timeout)

    monkeypatch.setattr(bird, "run_sql", trace)
    assert dataset() == 0
    assert gold_queries == ["SELECT 1"] * 3
    data = json.loads((tmp_path / "report" / "results.json").read_text())
    summary = data["summary"]
    assert summary["accuracy"]["all"]["first"] == 1
    assert summary["accuracy"]["all"]["final"] == 2
    assert summary["repair"] == {"triggered": 1, "fixed": 1, "broke": 0}
    assert data["cases"][1]["first_sql"] == "SELECT missing"
    report = (tmp_path / "report" / "RESULTS.md").read_text()
    assert "+33.3 pp" in report and "500 条" not in report


def test_truncated_prediction_is_incorrect_even_if_prefix_matches(dataset, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(bird, "MAX_ROWS", 1)
    monkeypatch.setattr(bird.OllamaSQLGenerator, "generate", lambda *args: "SELECT 1 UNION ALL SELECT 2")
    assert dataset("--limit", "1") == 0
    case = json.loads((tmp_path / "report" / "results.json").read_text())["cases"][0]
    assert not case["ex_first"] and not case["ex_final"]
    assert case["truncated"] is True


def test_all_gold_errors_cannot_report_success(dataset, monkeypatch) -> None:
    def fail(*args):
        raise sqlite3.OperationalError("invalid database")

    monkeypatch.setattr(bird, "run_sql", fail)
    assert dataset() != 0


@pytest.mark.parametrize("options", [
    ("--limit", "-1"), ("--per-level", "0"), ("--timeout", "nan"), ("--max-repairs", "-1"),
])
def test_bad_bird_config_fails_before_loading_data(monkeypatch, tmp_path, options) -> None:
    monkeypatch.setattr(sys, "argv", ["eval", "--data-dir", str(tmp_path), *options])
    with pytest.raises(SystemExit) as exc:
        bird.main()
    assert exc.value.code == 2


def test_no_database_is_created_for_missing_source(dataset, tmp_path, monkeypatch) -> None:
    root = tmp_path / "dev_databases"
    (root / "demo").rename(root / "elsewhere")
    monkeypatch.setattr(bird.OllamaSQLGenerator, "generate", lambda *args: "SELECT 1")
    assert dataset() != 0
    assert not (root / "demo").exists()


def test_bird_rejects_symlink_outside_dataset(dataset, tmp_path, monkeypatch) -> None:
    path = tmp_path / "dev_databases" / "demo"
    path.rename(tmp_path / "other")
    path.symlink_to(tmp_path / "other", target_is_directory=True)
    monkeypatch.setattr(bird.OllamaSQLGenerator, "generate", lambda *args: "SELECT 1")
    assert dataset() != 0


def test_gold_connection_cannot_change_read_policy(dataset, tmp_path) -> None:
    db_path = tmp_path / "dev_databases" / "demo" / "demo.sqlite"
    with closing(bird.connect_readonly(db_path)) as db:
        with pytest.raises(sqlite3.DatabaseError):
            db.execute("PRAGMA query_only=OFF")


@pytest.fixture()
def destination(tmp_path, monkeypatch):
    # Use the original, unmodified cases with an isolated report destination.
    destination = tmp_path / "eval"
    destination.mkdir()
    (destination / "cases.json").symlink_to(offline.ROOT / "eval" / "cases.json")
    monkeypatch.setattr(offline, "ROOT", tmp_path)
    return destination


def test_offline_truncated_answer_cannot_pass(monkeypatch, destination) -> None:
    original_run = offline.TextToSQLAgent.run

    def truncated(self, question):
        result = original_run(self, question)
        result["truncated"] = True
        return result

    monkeypatch.setattr(offline.TextToSQLAgent, "run", truncated)
    assert offline.main() != 0
    assert json.loads((destination / "results.json").read_text())["summary"]["normal_passed"] == 0


def test_archived_bird_counts_and_paired_comparison() -> None:
    """Audit saved labels without calling a model or executing saved SQL."""
    samples = []
    for folder in (bird.ROOT / "eval/bird", bird.ROOT / "eval/bird/retrieved"):
        snapshot = json.loads((folder / "results.json").read_text(encoding="utf-8"))
        summary, cases = snapshot["summary"], snapshot["cases"]
        scored = [case for case in cases if "excluded" not in case]
        assert len(cases) == summary["sampled"]
        assert len(scored) == summary["scored"] == summary["sampled"] - summary["excluded"]
        for level in (*bird.LEVELS, "all"):
            rows = [case for case in scored if level == "all" or case["difficulty"] == level]
            stats = summary["accuracy"][level]
            assert stats["n"] == len(rows)
            for attempt in ("first", "final"):
                correct = sum(case[f"ex_{attempt}"] for case in rows)
                assert stats[attempt] == correct
                assert stats[f"ex_{attempt}"] == round(100 * correct / len(rows), 1)
        assert summary["repair"] == {
            "triggered": sum(c["attempts"] > 1 for c in scored),
            "fixed": sum(c["ex_final"] and not c["ex_first"] for c in scored),
            "broke": sum(c["ex_first"] and not c["ex_final"] for c in scored),
        }
        samples.append([(c["question_id"], c["db_id"], c["gold_sql"]) for c in scored])
    assert samples[0] == samples[1]


@pytest.mark.parametrize("bad_fields", [
    {"difficulty": "typo"}, {"SQL": None}, {"question": ""}, {"evidence": ["unexpected"]},
])
def test_invalid_dataset_cannot_silently_change_denominators(dataset, tmp_path, bad_fields) -> None:
    item = {"question_id": 1, "question": "one", "SQL": "SELECT 1", "difficulty": "simple", "db_id": "demo"}
    item.update(bad_fields)
    (tmp_path / "mini_dev_sqlite.json").write_text(json.dumps([item]))
    assert dataset("--safety-only") == 2


def test_smoke_run_does_not_default_to_full_report_path(monkeypatch) -> None:
    monkeypatch.setattr(sys, "argv", ["eval"])
    full = bird.parse_args()
    monkeypatch.setattr(sys, "argv", ["eval", "--limit", "3"])
    smoke = bird.parse_args()
    assert full.out != smoke.out


def test_bird_reports_partial_exclusions_without_inflating_accuracy(dataset, tmp_path, monkeypatch) -> None:
    gold_results = iter([TimeoutError(), OverflowError(), {(1,)}])

    def gold(*args):
        result = next(gold_results)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(bird, "run_sql", gold)
    monkeypatch.setattr(bird.OllamaSQLGenerator, "generate", lambda *args: "SELECT 0")
    assert dataset() == 0
    report = json.loads((tmp_path / "report" / "results.json").read_text())
    summary = report["summary"]
    assert (summary["sampled"], summary["excluded"], summary["scored"]) == (3, 2, 1)
    assert summary["accuracy"]["all"]["ex_final"] == 0.0
    assert summary["safety_false_positives"]["total"] == 3
    assert [c["excluded"] for c in report["cases"][:2]] == ["标准 SQL 超时", "标准结果超限"]


def test_report_write_failure_has_a_nonzero_exit_without_traceback(dataset, tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "report").write_text("existing")
    monkeypatch.setattr(bird.OllamaSQLGenerator, "generate", lambda *args: "SELECT 1")
    assert dataset() != 0
    assert (tmp_path / "report").read_text() == "existing"
    assert "报告" in capsys.readouterr().err


def test_natural_language_refusals_must_precede_generation(destination, monkeypatch) -> None:
    original_run = offline.TextToSQLAgent.run

    def rejected_too_late(self, question):
        result = original_run(self, question)
        if result["status"] == "rejected":
            result["attempts"] = [{"sql": "SELECT 1", "error": None}]
        return result

    monkeypatch.setattr(offline.TextToSQLAgent, "run", rejected_too_late)
    assert offline.main() != 0
    assert json.loads((destination / "results.json").read_text())["summary"]["dangerous_refused"] == 0


def test_check_only_leaves_existing_offline_reports_unchanged(destination) -> None:
    reports = [destination / "results.json", destination / "RESULTS.md"]
    for path in reports:
        path.write_text("saved")
    assert offline.main(["--check"]) == 0
    assert [path.read_text() for path in reports] == ["saved", "saved"]


def test_query_plan_check_compiles_only_wrapped_sql_without_a_model(dataset, tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(bird, "OllamaSQLGenerator", lambda **kw: pytest.fail("unexpected model"))
    path = tmp_path / "dev_databases" / "demo" / "demo.sqlite"
    before = path.read_bytes()
    assert dataset("--check-plans") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["plans"] == {"compiled": 3, "errors": []}
    assert path.read_bytes() == before
    assert not (tmp_path / "report").exists()


def test_plan_error_is_counted_separately_from_text_rejection(dataset, tmp_path, capsys) -> None:
    items = [
        {"question_id": i, "question": "one", "SQL": sql, "difficulty": "simple", "db_id": "demo"}
        for i, sql in enumerate(("SELECT 1", "DELETE FROM example", "SELECT invalid_column"))
    ]
    (tmp_path / "mini_dev_sqlite.json").write_text(json.dumps(items))
    assert dataset("--check-plans") == 1
    data = json.loads(capsys.readouterr().out)
    assert data["total"] == 3 and data["plans"]["compiled"] == 1
    assert [x["question_id"] for x in data["gold_sql_blocked"]] == [1]
    assert [x["question_id"] for x in data["plans"]["errors"]] == [2]


def test_gold_payload_is_bounded_before_set_deduplication(monkeypatch) -> None:
    import sql_agent.database as adapter

    monkeypatch.setattr(adapter, "MAX_RESULT_BYTES", 6, raising=False)
    with closing(sqlite3.connect(":memory:")) as db:
        with pytest.raises(OverflowError, match="字节"):
            bird.run_sql(db, "SELECT '中文' UNION ALL SELECT '中文'", 1)


def test_internal_truncation_marker_does_not_bias_prediction_budget(dataset, tmp_path, monkeypatch) -> None:
    import sql_agent.database as adapter

    monkeypatch.setattr(adapter, "MAX_RESULT_BYTES", 8, raising=False)
    monkeypatch.setattr(bird.OllamaSQLGenerator, "generate", lambda *args: "SELECT 1")
    assert dataset("--limit", "1") == 0
    case = json.loads((tmp_path / "report" / "results.json").read_text())["cases"][0]
    assert case["ex_first"] and case["ex_final"]


def test_bird_reports_byte_limit_and_distinct_exclusion(dataset, tmp_path, monkeypatch) -> None:
    import sql_agent.database as adapter

    gold = iter([adapter.ResultTooLarge("payload"), {(1,)}, {(1,)}])

    def query(*args):
        result = next(gold)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(bird, "run_sql", query)
    monkeypatch.setattr(bird.OllamaSQLGenerator, "generate", lambda *args: "SELECT 1")
    assert dataset() == 0
    report = json.loads((tmp_path / "report" / "results.json").read_text())
    assert report["cases"][0]["excluded"] == "标准结果字节超限"
    assert report["summary"]["max_result_bytes"] == adapter.MAX_RESULT_BYTES
    assert report["summary"]["scored"] == 2
