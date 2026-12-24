import math
import re

import pytest

from js.usage_display import format_tokens


def _shown(count: int) -> tuple[float, str]:
    number, unit = re.fullmatch(r"([\d.]+)(.*)", format_tokens(count)).groups()
    return float(number), unit


@pytest.mark.parametrize("count", [999, 1000, 10_000, 999_499, 999_500, 999_999, 1_000_000])
def test_a_count_is_never_a_thousand_of_a_unit_and_stays_right(count):
    size = {_shown(500 * size)[1]: size for size in (1_000_000, 1000, 1)}  # what js writes after each size
    number, unit = _shown(count)
    assert number < 1000 or size[unit] == 1
    assert math.isclose(number * size[unit], count, rel_tol=0.05)
