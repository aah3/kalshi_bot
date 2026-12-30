"""Kalshi drops zeros at the end of a fraction. Python 3.10 cannot read the result on its own."""

from datetime import datetime, timezone

import pytest

from kalshi_time import parse_time


@pytest.mark.parametrize("fraction, microsecond", [
    ("", 0), (".4", 400000), (".46", 460000), (".464", 464000), (".4644", 464400), (".46444", 464440),
    (".464441", 464441), (".464441999", 464441),
])
@pytest.mark.parametrize("zone", ["Z", "+00:00"])
def test_reads_any_number_of_digits(fraction, microsecond, zone):
    assert parse_time(f"2026-12-29T21:12:38{fraction}{zone}") == datetime(
        2026, 12, 29, 21, 12, 38, microsecond, timezone.utc)


def test_a_bad_time_is_still_an_error():
    with pytest.raises(ValueError):
        parse_time("soon")
