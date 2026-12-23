"""Compare the two archived BIRD runs question by question. No model, and no SQL is executed.

    python eval/compare.py
"""

from __future__ import annotations

import json
from math import comb
from pathlib import Path

BIRD = Path(__file__).resolve().parent / "bird"


def load_scored(path: Path) -> dict[int, dict]:
    cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    return {case["question_id"]: case for case in cases if "excluded" not in case}


def mcnemar_p(only_left: int, only_right: int) -> float:
    """Exact two-sided p. Questions where both runs agree carry no information."""
    n = only_left + only_right
    tail = sum(comb(n, k) for k in range(min(only_left, only_right) + 1))
    return min(1.0, 2 * tail / 2**n)


def pair_counts(full: dict[int, dict], retrieved: dict[int, dict]) -> dict[str, int]:
    if full.keys() != retrieved.keys():
        raise ValueError("两份存档的计分题目不一致，不能配对比较")
    pairs = [(full[q]["ex_final"], retrieved[q]["ex_final"]) for q in full]
    return {
        "both": pairs.count((True, True)),
        "only_full": pairs.count((True, False)),
        "only_retrieved": pairs.count((False, True)),
        "neither": pairs.count((False, False)),
    }


def main() -> int:
    full = load_scored(BIRD / "results.json")
    retrieved = load_scored(BIRD / "retrieved" / "results.json")
    pairs, n = pair_counts(full, retrieved), len(full)
    left, right = pairs["both"] + pairs["only_full"], pairs["both"] + pairs["only_retrieved"]
    print(f"同样的 {n} 题：两种都对 {pairs['both']}，只有全部表答对 {pairs['only_full']}，"
          f"只有按关键词挑表答对 {pairs['only_retrieved']}，都错 {pairs['neither']}。")
    print(f"全部表 {100 * left / n:.1f}%，挑表 {100 * right / n:.1f}%，差 {100 * (left - right) / n:.1f} 个百分点，"
          f"精确 McNemar 检验 p = {mcnemar_p(pairs['only_full'], pairs['only_retrieved']):.3f}")

    fixed = sum(case["ex_final"] and not case["ex_first"] for case in full.values())
    broke = sum(case["ex_first"] and not case["ex_final"] for case in full.values())
    triggered = sum(case["attempts"] > 1 for case in full.values())
    print(f"自修复触发 {triggered} 题，修好 {fixed} 题，改坏 {broke} 题，p = {mcnemar_p(fixed, broke):.3f}")
    ran = sum(case["status"] == "completed" for case in full.values())
    print(f"{ran} 题的 SQL 跑出了结果，其中 {left} 题答对。能跑不等于答对。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
