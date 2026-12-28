"""Calendar recurrence, cron conversion and trigger integration."""

from datetime import datetime, timedelta, timezone

import pytest
from dateutil.rrule import rrulestr

from orcheo.calendar import CalendarError, CalendarSchedule
from orcheo.core import Diagnostic
from orcheo.triggers import Cron, migrate_cron, zone

UTC = timezone.utc


def instant(text):
    return datetime.fromisoformat(text).astimezone(UTC)


def schedule(start, rule=None, tz="UTC"):
    config = {"dtstart": start, "timezone": tz}
    if rule is not None:
        config["rrule"] = rule
    return CalendarSchedule.from_config(config)


def test_one_off_and_strict_next():
    one = schedule("2027-01-01T09:30")
    assert one.config == {"dtstart": "2027-01-01T09:30:00", "timezone": "UTC"}
    due = instant("2027-01-01T09:30:00+00:00")
    assert one.next_after(due - timedelta(microseconds=1)) == due
    assert one.next_after(due) is None
    with pytest.raises(CalendarError):
        one.next_after(datetime(2027, 1, 1))


@pytest.mark.parametrize(("start", "rule"), [
    ("2027-01-04T09:00", "FREQ=MONTHLY;BYDAY=1MO;COUNT=12"),
    ("2027-01-29T09:00", "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;COUNT=12"),
    ("2027-01-31T09:00", "FREQ=MONTHLY;BYMONTHDAY=31;COUNT=12"),
    ("2027-01-04T09:00", "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;WKST=SU;COUNT=12"),
    ("2027-01-20T09:00", "FREQ=WEEKLY;BYDAY=MO,WE,FR;BYSETPOS=1;COUNT=12"),
    ("2027-01-22T09:00", "FREQ=WEEKLY;BYDAY=MO,WE,FR;BYSETPOS=-1;WKST=SU;INTERVAL=2;COUNT=12"),
    ("2027-01-04T09:00", "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=2,-2;COUNT=12"),
    ("2027-01-04T09:00", "FREQ=YEARLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=2,-2;COUNT=12"),
    ("2027-01-05T09:00", "FREQ=DAILY;BYDAY=TU;BYSETPOS=1;COUNT=12"),
    ("2027-01-01T09:00", "FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=1;COUNT=12"),
    ("2027-01-01T09:00", "FREQ=DAILY;INTERVAL=3;COUNT=12"),
    ("2027-01-01T09:00", "FREQ=YEARLY;BYDAY=1FR;COUNT=12"),
    ("2027-01-01T09:00", "FREQ=YEARLY;BYMONTH=1,3;BYMONTHDAY=1;COUNT=12"),
])
def test_matches_dateutil_for_supported_rules(start, rule):
    calendar = schedule(start, rule)
    expected = list(rrulestr(rule, dtstart=datetime.fromisoformat(start)))
    current = expected[0].replace(tzinfo=UTC) - timedelta(seconds=1)
    actual = []
    for _ in expected:
        current = calendar.next_after(current)
        actual.append(current.replace(tzinfo=None))
    assert actual == expected
    assert calendar.next_after(current) is None


def test_weekly_setpos_first_partial_week_and_count():
    cal = schedule("2027-01-20T09:00", "FREQ=WEEKLY;BYDAY=MO,WE,FR;BYSETPOS=2,-2;COUNT=5")
    current = instant("2027-01-20T08:59:59+00:00")
    for day in ("2027-01-20", "2027-01-22", "2027-01-27", "2027-02-03", "2027-02-10"):
        current = cal.next_after(current)
        assert current == instant(f"{day}T09:00:00+00:00")
    assert cal.next_after(current) is None


def test_weekly_setpos_rejects_start_not_selected_in_first_partial_week():
    with pytest.raises(CalendarError, match="DTSTART must match"):
        schedule("2027-01-20T09:00", "FREQ=WEEKLY;BYDAY=MO,WE,FR;BYSETPOS=-1;COUNT=5")


def test_until_is_inclusive_and_utc():
    cal = schedule("2027-01-04T09:00", "FREQ=MONTHLY;BYDAY=1MO;UNTIL=20270201T080000Z", "Europe/Amsterdam")
    first = cal.next_after(instant("2027-01-01T00:00:00+00:00"))
    second = cal.next_after(first)
    assert second == instant("2027-02-01T08:00:00+00:00")
    assert cal.next_after(second) is None


def test_dst_gap_fold_and_count():
    spring = schedule("2026-03-28T02:30", "FREQ=DAILY;COUNT=3", "Europe/Amsterdam")
    first = spring.next_after(instant("2026-03-27T00:00:00+00:00"))
    second = spring.next_after(first)
    third = spring.next_after(second)
    assert second == instant("2026-03-30T00:30:00+00:00")
    assert third == instant("2026-03-31T00:30:00+00:00")
    assert spring.next_after(third) is None
    fall = schedule("2026-10-24T02:30", "FREQ=DAILY;COUNT=3", "Europe/Amsterdam")
    first_fold = fall.next_after(instant("2026-10-24T01:00:00+00:00"))
    assert first_fold == instant("2026-10-25T00:30:00+00:00")
    assert fall.next_after(first_fold) == instant("2026-10-26T01:30:00+00:00")


@pytest.mark.parametrize("config", [
    {}, {"dtstart": "2027-01-01T09:00Z", "timezone": "UTC"},
    {"dtstart": "2027-02-30T09:00", "timezone": "UTC"},
    {"dtstart": "2026-03-29T02:30", "timezone": "Europe/Amsterdam"},
    {"dtstart": "2027-01-01T09:00", "timezone": "localtime"},
    {"dtstart": "2027-01-01T09:00", "timezone": "Mars/Local"},
    {"dtstart": "2027-01-01T09:00", "timezone": "UTC", "cron": "* * * * *"},
])
def test_invalid_config(config):
    with pytest.raises(CalendarError):
        CalendarSchedule.from_config(config)


@pytest.mark.parametrize("rule", [
    "", "FREQ=SECONDLY", "FREQ=DAILY;INTERVAL=0", "FREQ=DAILY;COUNT=10001",
    "FREQ=DAILY;COUNT=1;UNTIL=20270102T090000Z", "FREQ=DAILY;UNTIL=20270102",
    "FREQ=DAILY;FREQ=WEEKLY", "FREQ=WEEKLY;BYMONTHDAY=1",
    "FREQ=MONTHLY;BYDAY=0MO", "FREQ=MONTHLY;BYDAY=1MO",
    "FREQ=DAILY;BYSECOND=0", "FREQ=MONTHLY;BYSETPOS=1",
])
def test_invalid_rules(rule):
    with pytest.raises(CalendarError):
        schedule("2027-01-01T09:00", rule)


def test_work_limit_and_leap_start():
    leap = schedule("2000-02-29T09:00", "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29")
    assert leap.next_after(instant("2000-03-01T00:00:00+00:00")) == instant("2004-02-29T09:00:00+00:00")
    with pytest.raises(CalendarError, match="100-year"):
        leap.next_after(instant("2101-01-01T00:00:00+00:00"))


@pytest.mark.parametrize("expression", ["0 9 * * *", "30 2 * * mon-fri", "0 9 31 * *"])
def test_cron_conversion_preserves_occurrences(expression):
    tz = zone("Europe/Amsterdam")
    cron = Cron(expression)
    due = cron.next_after(instant("2026-03-01T00:00:00+00:00"), tz)
    converted = migrate_cron({"cron": expression, "timezone": tz.key, "next": due.isoformat()})
    assert instant(converted.pop("next")) == due
    cal = CalendarSchedule.from_config(converted)
    for _ in range(100):
        following = cron.next_after(due, tz)
        assert cal.next_after(due) == following
        due = following


def test_complex_cron_stays_legacy():
    with pytest.raises(Diagnostic, match="INVALID_SCHEDULE"):
        migrate_cron({"cron": "*/15 9 * * *", "timezone": "UTC", "next": "2027-01-01T09:00:00+00:00"})
