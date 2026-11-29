import pytest

from js.usage_display import format_tokens


@pytest.mark.parametrize(("count", "expected"), [
    (999, "999"), (1000, "1.0k"), (10_000, "10k"),
    (999_499, "999k"), (999_500, "1.0M"), (999_999, "1.0M"), (1_000_000, "1.0M"),
])
def test_a_count_that_rounds_to_a_thousand_thousand_shows_in_millions(count, expected):
    assert format_tokens(count) == expected
