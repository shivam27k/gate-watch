from datetime import datetime, timedelta, timezone

import pytest

from gatewatch.schedule import in_window, parse_duration, parse_window, watching

IST = timezone(timedelta(hours=5, minutes=30))


def at(h, m=0, day=1):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def test_parse_window():
    assert parse_window("always") is None and parse_window("24h") is None and parse_window("") is None
    assert parse_window("22:00-06:00") == (1320, 360)
    assert parse_window("0:00-6:00") == (0, 360)
    for bad in ("22-06", "25:00-06:00", "10:00-10:00", "abc", "06:00"):
        with pytest.raises(ValueError):
            parse_window(bad)


def test_in_window_normal_and_overnight_boundaries():
    day = (360, 1080)                      # 06:00-18:00
    assert in_window(day, at(6, 0)) and in_window(day, at(17, 59))
    assert not in_window(day, at(18, 0)) and not in_window(day, at(5, 59))
    night = (1320, 360)                    # 22:00-06:00
    assert in_window(night, at(22, 0)) and in_window(night, at(23, 59)) and in_window(night, at(0, 0))
    assert in_window(night, at(5, 59))
    assert not in_window(night, at(6, 0)) and not in_window(night, at(21, 59))
    assert in_window(None, at(12, 0))


def test_in_window_uses_india_time_whatever_the_input_zone():
    utc = timezone.utc
    t = datetime(2026, 12, 1, 17, 0, tzinfo=utc)   # 22:30 IST
    assert in_window((1320, 360), t)


def test_parse_duration():
    now = at(10, 0)
    assert parse_duration("2h", now) == at(12, 0)
    assert parse_duration("30m", now) == at(10, 30)
    assert parse_duration("until 12:30", now) == at(12, 30)
    assert parse_duration("until 06:00", now) == at(6, 0, day=2)     # already passed today -> tomorrow
    assert parse_duration("", now) is None
    with pytest.raises(ValueError):
        parse_duration("soon", now)


def test_watching_combinations():
    now = at(23, 0)
    night = (1320, 360)
    assert watching(now, None, None, None, True)
    assert not watching(now, None, None, None, False)                    # camera disabled
    assert not watching(now, now.timestamp() + 60, None, None, True)     # paused
    assert watching(now, now.timestamp() - 60, None, None, True)         # pause expired
    assert not watching(now, -1, None, None, True)                       # paused indefinitely
    assert watching(now, None, night, None, True)                        # global hours
    assert not watching(at(12), None, night, None, True)
    assert watching(at(12), None, night, (600, 840), True)               # camera override wins
