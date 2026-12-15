from datetime import datetime, time

import pytest

from matter_watchdog.quiet_hours import QuietHours


def test_same_day_window():
    q = QuietHours.parse(["09:00", "17:00"])
    assert q.contains(time(12, 0))
    assert not q.contains(time(17, 0))
    assert q.seconds_until_end(datetime(2026, 1, 1, 16, 0)) == 3600
    assert q.seconds_until_end(datetime(2026, 1, 1, 18, 0)) == 0


def test_window_crossing_midnight():
    q = QuietHours.parse(["22:00", "07:00"])
    assert q.contains(time(23, 0)) and q.contains(time(3, 0))
    assert not q.contains(time(12, 0))
    assert q.seconds_until_end(datetime(2026, 1, 1, 23, 0)) == 8 * 3600
    assert q.seconds_until_end(datetime(2026, 1, 2, 6, 0)) == 3600


@pytest.mark.parametrize(
    "bad", [None, "22:00", ["22:00"], ["22:00", "22:00"], ["7:00", "22:00"], ["25:00", "01:00"], [1, 2]]
)
def test_invalid(bad):
    with pytest.raises(ValueError):
        QuietHours.parse(bad)
