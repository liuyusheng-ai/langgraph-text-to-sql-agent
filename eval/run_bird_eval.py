"""Evaluate a stratified BIRD Mini-Dev sample, or check all entries without a model.

    python eval/run_bird_eval.py --data-dir path/to/MINIDEV --safety-only
    python eval/run_bird_eval.py --data-dir path/to/MINIDEV --check-plans
    python eval/run_bird_eval.py --data-dir path/to/MINIDEV --schema full

Model runs require local Ollama and the SQLite databases. Compare complete result sets
(ignore row order and duplicates). The first attempt is a paired baseline from the same
run. Safety-only reads just mini_dev_sqlite.json and never writes model reports.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import sqlite3
import sys
import time
from collections import defaultdict
from contextlib import ExitStack, closing
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.metrics import percentile  # noqa: E402
from sql_agent import database as db_adapter  # noqa: E402
from sql_agent import AgentDatabase, TextToSQLAgent  # noqa: E402
from sql_agent.llm import OllamaSQLGenerator  # noqa: E402
from sql_agent.safety import SQLSafetyValidator  # noqa: E402
from sql_agent.workflow import WRITE_INTENT, QueryState  # noqa: E402

LEVELS = ("simple", "moderate", "challenging")
MAX_ROWS = 100_000
MAX_SQL_CHARS = 10_000


def database_file(data_dir: Path, db_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", db_id):
        raise ValueError("数据库标识无效")
    root = (data_dir / "dev_databases").resolve()
    path = (root / db_id / f"{db_id}.sqlite").resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("未找到指定目录中的 SQLite 数据库")
    return path


def connect_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db_adapter.configure_sqlite_reader(connection)
        return connection
    except BaseException:
        connection.close()
        raise


def run_sql(connection: sqlite3.Connection, sql: str, timeout_seconds: float) -> set[tuple]:
    deadline = time.monotonic() + timeout_seconds
    connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10_000)
    try:
        with closing(connection.execute(sql)) as cursor:
            rows = db_adapter.read_bounded_rows(cursor, MAX_ROWS + 1, deadline=deadline)
        if len(rows) > MAX_ROWS:
            raise OverflowError("gold result exceeds row limit")
        return set(rows)
    except sqlite3.OperationalError as exc:
        if str(exc) == "interrupted":
            raise TimeoutError("gold query timed out") from exc
        raise
    finally:
        connection.set_progress_handler(None, 0)


def load_items(path: Path) -> list[dict]:
    items = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(items, list) or not items:
        raise ValueError("空数据集")
    for index, item in enumerate(items, 1):
        if (
            not isinstance(item, dict)
            or type(item.get("question_id")) is not int
            or item.get("difficulty") not in LEVELS
            or not all(isinstance(item.get(k), str) and item[k].strip() for k in ("question", "SQL", "db_id"))
            or (item.get("evidence") is not None and not isinstance(item["evidence"], str))
        ):
            raise ValueError(f"第 {index} 条的字段无效")
    # Duplicate IDs occur in Mini-Dev. Keep the source rows and the historical sampling procedure.
    return items


def question_text(item: dict) -> str:
    evidence = (item.get("evidence") or "").strip()
    return f"{item['question']}\nHint: {evidence}" if evidence else item["question"]


def sample(items: list[dict], per_level: int, seed: int) -> list[dict]:
    rng = random.Random(seed)
    chosen = []
    for level in LEVELS:
        pool = sorted((x for x in items if x["difficulty"] == level), key=lambda x: x["question_id"])
        chosen += rng.sample(pool, min(per_level, len(pool)))
    return sorted(chosen, key=lambda x: x["question_id"])


def safety_false_positives(items: list[dict], *, plan_dir: Path | None = None) -> dict:
    """Check all rows. Optionally compile safe statements under the actual read policy."""
    validator = SQLSafetyValidator(max_rows=MAX_ROWS, max_sql_chars=MAX_SQL_CHARS)
    blocked_sql, refused, errors = [], [], []
    compiled = 0
    connections: dict[str, sqlite3.Connection] = {}
    with ExitStack() as stack:
        for item in items:
            match = WRITE_INTENT.search(question_text(item))
            if match:
                refused.append({"question_id": item["question_id"], "matched": match.group()})
            verdict = validator.validate(item["SQL"], report_truncation=True)
            if not verdict.is_safe:
                blocked_sql.append({"question_id": item["question_id"], "reason": verdict.reason})
                continue
            if plan_dir is None:
                continue
            db_id = item["db_id"]
            if db_id not in connections:
                path = database_file(plan_dir, db_id)
                connections[db_id] = stack.enter_context(closing(connect_readonly(path)))
            try:
                with closing(connections[db_id].execute("EXPLAIN QUERY PLAN " + verdict.sql)) as plan:
                    plan.fetchall()
                compiled += 1
            except sqlite3.Error as exc:
                errors.append({"question_id": item["question_id"], "error": type(exc).__name__})
    report = {"total": len(items), "gold_sql_blocked": blocked_sql, "questions_refused": refused}
    if plan_dir is not None:
        report["plans"] = {"compiled": compiled, "errors": errors}
    return report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data" / "bird" / "MINIDEV")
    parser.add_argument("--model", default="qwen3.5:4b")
    parser.add_argument("--per-level", type=int, default=50)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-repairs", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=30.0, help="seconds per query execution")
    parser.add_argument("--schema", choices=("full", "retrieved"), default="full",
                        help="full: every table goes to the model; retrieved: keyword schema retrieval")
    parser.add_argument("--limit", type=int, default=0, help="only run the first N sampled items (smoke test)")
    parser.add_argument("--out", type=Path, help="defaults to data/bird/runs/<schema>")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--safety-only", action="store_true", help="check every SQL and question without Ollama")
    checks.add_argument("--check-plans", action="store_true", help="also compile read-only SQLite plans without Ollama")
    args = parser.parse_args()
    if args.per_level <= 0 or args.limit < 0 or args.max_repairs < 0:
        parser.error("per-level 必须为正，limit 和 max-repairs 不能为负")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout 必须为有限正数")
    if args.out is None:
        folder = f"{args.schema}-limit-{args.limit}" if args.limit else args.schema
        args.out = ROOT / "data" / "bird" / "runs" / folder
    return args


def score_prediction(item: dict, result: QueryState, gold: set[tuple], calls: list[dict]) -> dict:
    """Score only values already produced by this workflow invocation."""
    attempts = result["attempts"]
    if result["status"] in {"failed", "timeout"} and (not attempts or not attempts[-1]["sql"]):
        raise ValueError("数据库结构或生成器不可用")

    # A retry only follows a rejected or failed attempt. Never execute a prediction again:
    # nondeterministic SQL or a second timeout could otherwise change its score.
    final_ok = (
        result["status"] == "completed" and not result["truncated"]
        and {tuple(row[c] for c in result["columns"]) for row in result["rows"]} == gold
    )
    first_ok = len(attempts) == 1 and final_ok
    return {
        "question": item["question"], "status": result["status"],
        "attempts": len(attempts), "repaired": len(attempts) > 1,
        "attempt_errors": [a["error"] for a in attempts],
        "first_sql": attempts[0]["sql"] if attempts else "",
        "truncated": result.get("truncated", False),
        "ex_first": first_ok, "ex_final": final_ok,
        "pred_sql": result.get("sql", ""), "gold_sql": item["SQL"],
        "latency_ms": result["elapsed_ms"],
        "prompt_tokens": sum(c["prompt_tokens"] for c in calls),
        "completion_tokens": sum(c["completion_tokens"] for c in calls),
    }


def evaluate(chosen: list[dict], args: argparse.Namespace, stack: ExitStack) -> list[dict]:
    generator = OllamaSQLGenerator(model=args.model)
    agents: dict[str, TextToSQLAgent] = {}
    connections: dict[str, sqlite3.Connection] = {}
    cases = []
    for number, item in enumerate(chosen, 1):
        db_id = item["db_id"]
        if db_id not in agents:
            path = database_file(args.data_dir, db_id)
            connections[db_id] = stack.enter_context(closing(connect_readonly(path)))
            database = stack.enter_context(closing(AgentDatabase.from_readonly_file(path)))
            agents[db_id] = TextToSQLAgent(
                database, generator=generator, max_rows=MAX_ROWS, max_sql_chars=MAX_SQL_CHARS,
                max_repairs=args.max_repairs, timeout_seconds=args.timeout, max_question_chars=4000,
                schema_retrieval=args.schema == "retrieved",
            )

        case = {key: item[key] for key in ("question_id", "difficulty", "db_id")}
        try:
            gold = run_sql(connections[db_id], item["SQL"], args.timeout * 2)
        except db_adapter.ResultTooLarge:
            cases.append({**case, "excluded": "标准结果字节超限"})
            continue
        except (TimeoutError, OverflowError) as exc:
            cases.append({**case, "excluded": "标准 SQL 超时" if isinstance(exc, TimeoutError) else "标准结果超限"})
            continue

        calls_before = len(generator.calls)
        result = agents[db_id].run(question_text(item))
        calls = generator.calls[calls_before:]
        case.update(score_prediction(item, result, gold, calls))
        cases.append(case)
        print(f"[{number}/{len(chosen)}] {item['question_id']} {item['difficulty']:<11} "
              f"first={'Y' if case['ex_first'] else '-'} final={'Y' if case['ex_final'] else '-'} "
              f"attempts={case['attempts']} {case['latency_ms']:.0f}ms", flush=True)
    return cases


def summarize(cases: list[dict], safety: dict, args: argparse.Namespace) -> dict:
    scored = [c for c in cases if "excluded" not in c]
    if not scored:
        raise ValueError("没有可计分的样本")
    by_level: dict[str, dict] = defaultdict(lambda: {"n": 0, "first": 0, "final": 0})
    for c in scored:
        for key in (c["difficulty"], "all"):
            by_level[key]["n"] += 1
            by_level[key]["first"] += c["ex_first"]
            by_level[key]["final"] += c["ex_final"]
    for stats in by_level.values():
        stats["ex_first"] = round(100 * stats["first"] / stats["n"], 1)
        stats["ex_final"] = round(100 * stats["final"] / stats["n"], 1)

    repaired = [c for c in scored if c["repaired"]]
    return {
        "model": args.model, "schema": args.schema, "seed": args.seed, "per_level": args.per_level, "max_repairs": args.max_repairs,
        "limit": args.limit, "timeout_seconds": args.timeout, "max_rows": MAX_ROWS,
        "max_result_bytes": db_adapter.MAX_RESULT_BYTES,
        "sampled": len(cases), "scored": len(scored), "excluded": len(cases) - len(scored),
        "accuracy": {k: by_level[k] for k in (*LEVELS, "all") if k in by_level},
        "repair": {
            "triggered": len(repaired),
            "fixed": sum(1 for c in repaired if c["ex_final"] and not c["ex_first"]),
            "broke": sum(1 for c in scored if c["ex_first"] and not c["ex_final"]),
        },
        "latency_p50_ms": percentile([c["latency_ms"] for c in scored], 50, digits=1),
        "latency_p95_ms": percentile([c["latency_ms"] for c in scored], 95, digits=1),
        "avg_prompt_tokens": round(sum(c["prompt_tokens"] for c in scored) / len(scored)),
        "avg_completion_tokens": round(sum(c["completion_tokens"] for c in scored) / len(scored)),
        "safety_false_positives": safety,
    }


def main() -> int:
    args = parse_args()
    try:
        items = load_items(args.data_dir / "mini_dev_sqlite.json")
        safety = safety_false_positives(items, plan_dir=args.data_dir if args.check_plans else None)
        if args.safety_only or args.check_plans:
            print(json.dumps(safety, ensure_ascii=False, indent=2))
            failed = safety["gold_sql_blocked"] or safety["questions_refused"] or safety.get("plans", {}).get("errors")
            return int(bool(failed))
        chosen = sample(items, args.per_level, args.seed)
        if args.limit:
            chosen = chosen[:args.limit]
        with ExitStack() as stack:
            cases = evaluate(chosen, args, stack)
        summary = summarize(cases, safety, args)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, SQLAlchemyError) as exc:
        print(f"评测中止（{type(exc).__name__}），请检查数据文件、标准 SQL、可计分样本及模型服务。", file=sys.stderr)
        return 2

    try:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "results.json").write_text(
            json.dumps({"summary": summary, "cases": cases}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (args.out / "RESULTS.md").write_text(render_markdown(summary, cases), encoding="utf-8")
    except OSError:
        print("无法保存评测报告，请检查 --out 目录和写入权限。", file=sys.stderr)
        return 2
    print(json.dumps({k: v for k, v in summary.items() if k != "safety_false_positives"}, ensure_ascii=False, indent=2))
    return 0


def render_markdown(summary: dict, cases: list[dict]) -> str:
    fp = summary["safety_false_positives"]
    acc = summary["accuracy"]
    lines = [
        "# BIRD Mini-Dev 评测结果",
        "",
        f"由 `python eval/run_bird_eval.py` 生成。模型 `{summary['model']}`（Ollama 本地，temperature 0，关闭思考），"
        f"从 BIRD Mini-Dev SQLite 版 {fp['total']} 条中按难度分层抽样（每档最多 {summary['per_level']} 条，seed {summary['seed']}），"
        f"Schema：{'全部表' if summary['schema'] == 'full' else '按问题关键词检索'}，使用题目自带的 evidence 提示。"
        f"抽取 {summary['sampled']} 题，排除 {summary['excluded']} 题，计分 {summary['scored']} 题。"
        "执行准确率（EX）比较完整结果集合，忽略行序和重复，保留列序。预测结果超限计错。",
        "",
        f"单条预测 SQL 限时 {summary['timeout_seconds']} 秒，标准 SQL 限时 {2 * summary['timeout_seconds']} 秒，"
        f"两侧最多取 {summary['max_rows']} 行，累计上限 {summary['max_result_bytes']} 字节。标准结果超限或超时的题目不计分。",
        "",
        "## 执行准确率",
        "",
        f"| 难度 | 题数 | 不修复（首次生成） | 自修复（最多 {summary['max_repairs']} 次） | 提升 |",
        "| --- | --- | --- | --- | --- |",
    ]
    names = {"simple": "简单", "moderate": "中等", "challenging": "困难", "all": "**合计**"}
    for key, stats in acc.items():
        lines.append(f"| {names[key]} | {stats['n']} | {stats['ex_first']}% | {stats['ex_final']}% | "
                     f"{100 * (stats['final'] - stats['first']) / stats['n']:+.1f} pp |")
    repair = summary["repair"]
    lines += [
        "",
        f"自修复：{repair['triggered']} 题触发（首次 SQL 被安全校验拦截或执行报错），修复后答对 {repair['fixed']} 题，"
        f"首次答对但修复后变错 {repair['broke']} 题。"
        "首次生成是同一次运行的首轮尝试。",
        "",
        f"延迟 P50 / P95：{summary['latency_p50_ms']} ms / {summary['latency_p95_ms']} ms；"
        f"平均每题 {summary['avg_prompt_tokens']} 个输入 token、{summary['avg_completion_tokens']} 个输出 token。"
        "延迟和 token 按计分题统计，包含重试，不含标准 SQL 执行。",
        "",
        f"## 安全规则误伤（全部 {fp['total']} 条，不需要模型）",
        "",
        "| 检查 | 误伤 |",
        "| --- | --- |",
        f"| 标准 SQL 被安全校验拦截 | {len(fp['gold_sql_blocked'])}/{fp['total']} |",
        f"| 正常问题被判为写操作意图而拒绝 | {len(fp['questions_refused'])}/{fp['total']} |",
        "",
        "## 逐题明细",
        "",
        "| ID | 数据库 | 难度 | 状态 | 尝试次数 | 首次 | 最终 | 耗时 ms |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for c in cases:
        if "excluded" in c:
            lines.append(f"| {c['question_id']} | {c['db_id']} | {c['difficulty']} | 排除，{c['excluded']} | | | | |")
            continue
        lines.append(f"| {c['question_id']} | {c['db_id']} | {c['difficulty']} | {c['status']} | {c['attempts']} | "
                     f"{'✅' if c['ex_first'] else '❌'} | {'✅' if c['ex_final'] else '❌'} | {c['latency_ms']:.0f} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
