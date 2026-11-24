"""The first differential slice (testplan §13): the body size limit on stoop's two hosts, RFC assertions, and
ASP.NET Core when available (``dotnet`` on PATH, or ``STOOP_DIFF_ASPNET_URL``)."""
import pytest
from harness import compare, report, scenario

SCENARIOS = scenario.load("bodies.toml")


@pytest.mark.parametrize("case", SCENARIOS, ids=[s.id for s in SCENARIOS])
def test_scenario(case, oracle_servers):
    result = compare.run(case, oracle_servers)
    assert not result.failed, report.render(result, oracle_servers)


def test_content_length_over_limit_does_not_invoke_the_endpoint(oracle_servers):
    """Execution probe: a declared Content-Length over the limit is rejected before the endpoint runs."""
    case = next(s for s in SCENARIOS if s.id == "bodies-limit-content-length-one-over")
    result = compare.run(case, oracle_servers)
    for name in ("stoop-direct", "stoop-rsgi"):
        assert result.facts[name]["invoked"] == 0, report.render(result, oracle_servers)


def test_scenario_bodies_have_the_declared_sizes():
    sizes = {s.id: len(s.body) for s in SCENARIOS}
    assert sizes["bodies-limit-at-limit"] == 1024
    assert sizes["bodies-limit-content-length-one-over"] == 1025
