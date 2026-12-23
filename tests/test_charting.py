import pytest
from plotly.graph_objects import Figure

from sql_agent.charting import build_chart_spec


def test_plotly_accepts_dimension_and_last_numeric_measure() -> None:
    rows = [{"region": "华南", "count": 2, "amount": 0.0},
            {"region": "华北", "count": 1, "amount": -12.25}]
    spec = build_chart_spec(["region", "count", "amount"], rows)
    assert spec is not None
    figure = Figure(spec)
    assert len(figure.data) == 1
    assert list(figure.data[0].x) == ["华南", "华北"]
    assert list(figure.data[0].y) == [0.0, -12.25]
    assert figure.layout.xaxis.title.text == "region"
    assert figure.layout.yaxis.title.text == "amount"


@pytest.mark.parametrize("rows", [
    [], [{"key": "A", "value": None}], [{"key": "A", "value": "unknown"}],
    [{"key": "A", "value": 1}, {"key": "B"}],
])
def test_no_chart_for_incomplete_measure(rows) -> None:
    assert build_chart_spec(["key", "value"], rows) is None
