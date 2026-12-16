import pytest
from agent.pair_followup import changes, resolve
from agent.demo_comparison import parse_pair


def test_followup():
    state = {"pair": dict(metrics=["dau", "new_users"], start="2026-01-03", end="2026-01-04")}
    assert resolve("再看上一期", state).startswith("2026-01-01至2026-01-02")
    assert parse_pair(resolve("改看上周", state), "2026-01-14")[1][0] == "new_users"
    assert parse_pair(resolve("同期改看新增用户和日活", state))[0][0] == "new_users"
    with pytest.raises(ValueError):
        resolve("再看上一期", {})


@pytest.mark.parametrize("base,rate", [(0, None), (None, None), (2, 50)])
def test_year(base, rate):
    def part(year, value):
        day = f"{year}-01-01"
        return dict(behavior="answer", metric="dau", plan=dict(start=day, end=day, dimension="dt"),
                    rows=[dict(dimension=day, value=value)])
    assert changes(part(2026, 3), part(2025, base), True)[0]["变化率 (%)"] == rate
