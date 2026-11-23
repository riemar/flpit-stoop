import random
from urllib.parse import parse_qsl

import pytest

from flpit.stoop.http import parse_query


def reference(qs: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for key, value in parse_qsl(qs, keep_blank_values=True):
        result.setdefault(key, []).append(value)
    return result


@pytest.mark.parametrize("qs", [
    "", "a=1", "a=1&b=2&a=3", "a", "a=", "=v", "&&a=1&&", "a=1=2", "q=two+words", "q=%C3%A4%20x",
    "k%20ey=v", "a=%ZZ", "a=%", "a=%2", "plus%2B=1%2B1", "a=1;b=2", "ä=ö", "a=+&+=b",
])
def test_matches_parse_qsl(qs):
    assert parse_query(qs) == reference(qs)


def test_matches_parse_qsl_on_random_input():
    rng = random.Random(42)
    alphabet = "ab=&+%2Fä;"
    for _ in range(20000):
        qs = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 24)))
        assert parse_query(qs) == reference(qs), qs
