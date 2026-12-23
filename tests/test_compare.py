import pytest

from eval import compare


def test_mcnemar_matches_hand_counts() -> None:
    # Four disagreements, all on one side: 2 * (1/2)^4.
    assert compare.mcnemar_p(4, 0) == compare.mcnemar_p(0, 4) == 0.125
    assert compare.mcnemar_p(3, 3) == 1.0
    assert compare.mcnemar_p(0, 0) == 1.0


def test_published_comparison_comes_from_the_archives(capsys) -> None:
    full = compare.load_scored(compare.BIRD / "results.json")
    retrieved = compare.load_scored(compare.BIRD / "retrieved" / "results.json")
    assert compare.pair_counts(full, retrieved) == {
        "both": 42, "only_full": 14, "only_retrieved": 7, "neither": 86,
    }
    assert round(compare.mcnemar_p(14, 7), 2) == 0.19
    assert compare.main() == 0
    output = capsys.readouterr().out
    for expected in ("149 题", "37.6%", "32.9%", "4.7 个百分点", "触发 35 题，修好 4 题，改坏 0 题", "133 题"):
        assert expected in output


def test_archives_with_different_questions_are_not_compared() -> None:
    with pytest.raises(ValueError, match="配对"):
        compare.pair_counts({1: {"ex_final": True}}, {2: {"ex_final": True}})
