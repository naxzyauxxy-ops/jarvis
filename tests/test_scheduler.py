from datetime import datetime, timedelta

import pytest

from jarvis.tasks.scheduler import next_run, validate


def test_daily_next_run():
    e = validate({"kind": "daily", "at": "08:30", "action": "call", "text": "morning"})
    now = datetime(2026, 5, 1, 9, 0)
    assert next_run(e, now) == datetime(2026, 5, 2, 8, 30)
    assert next_run(e, datetime(2026, 5, 1, 7, 0)) == datetime(2026, 5, 1, 8, 30)


def test_daily_weekdays_only():
    e = validate({"kind": "daily", "at": "08:00", "action": "call", "text": "x", "days": [0, 1, 2, 3, 4]})
    friday_late = datetime(2026, 5, 1, 9, 0)  # 2026-05-01 is a Friday
    assert next_run(e, friday_late).weekday() == 0


def test_interval_and_once():
    now = datetime(2026, 5, 1, 12, 0)
    e = validate({"kind": "interval", "every_min": 30, "action": "prompt", "text": "check", "created": now.timestamp()})
    assert next_run(e, now) == now + timedelta(minutes=30)
    o = validate({"kind": "once", "at": "2026-05-01 12:10", "action": "call", "text": "x"})
    assert next_run(o, now) == datetime(2026, 5, 1, 12, 10)
    o["last_run"] = now.timestamp()
    assert next_run(o, now) is None


@pytest.mark.parametrize("bad", [
    {"kind": "weekly", "action": "call", "text": "x"},
    {"kind": "daily", "at": "25:00", "action": "call", "text": "x"},
    {"kind": "interval", "every_min": 1, "action": "call", "text": "x"},
    {"kind": "daily", "at": "08:00", "action": "explode", "text": "x"},
    {"kind": "daily", "at": "08:00", "action": "call", "text": ""},
])
def test_validation_rejects(bad):
    with pytest.raises((ValueError, KeyError)):
        validate(bad)
