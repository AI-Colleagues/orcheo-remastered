"""Calendar schedules shared by workflow triggers and private reminders.

DTSTART is a local wall time in the named zone. Occurrences are returned in
UTC. Only daily, weekly, monthly and yearly rules are accepted.
"""

from __future__ import annotations

import calendar
import re
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from dateutil.relativedelta import relativedelta
from dateutil.rrule import DAILY, MONTHLY, WEEKLY, YEARLY, rrule


class CalendarError(ValueError):
    """An invalid or unbounded calendar schedule."""


class CalendarLimitError(CalendarError):
    """The next occurrence cannot be determined within the evaluation limit."""


FREQUENCIES = {"DAILY": DAILY, "WEEKLY": WEEKLY, "MONTHLY": MONTHLY, "YEARLY": YEARLY}
DAYS = {name: index for index, name in enumerate(("MO", "TU", "WE", "TH", "FR", "SA", "SU"))}
RULE_KEYS = {"FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY", "BYMONTH", "BYSETPOS", "WKST", "COUNT", "UNTIL"}
MAX_YEARS = 100
MAX_COUNT = 10_000


def _integer(value, low, high, *, nonzero=False):
    if not re.fullmatch(r"[+-]?[0-9]{1,5}", value):
        raise CalendarError("Invalid rule number")
    number = int(value)
    if not low <= number <= high or (nonzero and number == 0):
        raise CalendarError("Rule number is outside its allowed range")
    return number


def _numbers(value, low, high, *, nonzero=False):
    return {_integer(part, low, high, nonzero=nonzero) for part in value.split(",")}



@lru_cache(maxsize=1)
def _iana_zones():
    return available_timezones() - {"localtime", "posixrules"}


def _local_instant(wall, tz):
    # fold=0 chooses the first occurrence of a repeated local time.
    instant = wall.replace(tzinfo=tz, fold=0).astimezone(timezone.utc)
    if instant.astimezone(tz).replace(tzinfo=None) != wall:
        return None
    return instant


class CalendarSchedule:
    """Validated schedule. Use from_config and next_after with aware datetimes.

    Rules use the RFC 5545 fields listed in RULE_KEYS. DTSTART must match the
    rule. Invalid dates and nonexistent local times are skipped and do not
    consume COUNT. A rule is evaluated over at most 100 years from DTSTART.
    """

    @classmethod
    def from_config(cls, config):
        return cls(config)

    def __init__(self, config):
        if not isinstance(config, dict) or set(config) - {"dtstart", "timezone", "rrule"}:
            raise CalendarError("A calendar schedule has dtstart, timezone and optional rrule")
        start = config.get("dtstart")
        if not isinstance(start, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?", start
        ):
            raise CalendarError("DTSTART must be a local ISO date and time without an offset")
        try:
            self.start = datetime.fromisoformat(start)
        except ValueError:
            raise CalendarError("Invalid DTSTART date or time") from None
        if not 1900 <= self.start.year <= 9898:
            raise CalendarError("DTSTART year must be between 1900 and 9898")
        name = config.get("timezone")
        if not isinstance(name, str) or not name or len(name) > 64 or name not in _iana_zones():
            raise CalendarError("An IANA timezone is required")
        try:
            self.tz = ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            raise CalendarError("Unknown IANA timezone") from None
        if _local_instant(self.start, self.tz) is None:
            raise CalendarError("DTSTART is a nonexistent local time")
        self.config = {"dtstart": self.start.isoformat(), "timezone": name}
        self.parts = {}
        self.count = None
        self.until = None
        rule = config.get("rrule")
        if rule is None:
            return
        if not isinstance(rule, str) or not rule or len(rule) > 512:
            raise CalendarError("Invalid RRULE")
        rule = rule.upper()
        if rule.startswith("RRULE:"):
            rule = rule[6:]
        for item in rule.split(";"):
            key, sep, value = item.partition("=")
            if not sep or key not in RULE_KEYS or key in self.parts or not value:
                raise CalendarError("Unknown, duplicate or empty RRULE field")
            self.parts[key] = value
        p = self.parts
        if p.get("FREQ") not in FREQUENCIES:
            raise CalendarError("FREQ must be DAILY, WEEKLY, MONTHLY or YEARLY")
        self.freq = p["FREQ"]
        self.interval = _integer(p.get("INTERVAL", "1"), 1, 366)
        self.wkst = DAYS.get(p.get("WKST", "MO"))
        if self.wkst is None:
            raise CalendarError("Invalid WKST")
        self.months = _numbers(p["BYMONTH"], 1, 12) if "BYMONTH" in p else set()
        self.monthdays = _numbers(p["BYMONTHDAY"], -31, 31, nonzero=True) if "BYMONTHDAY" in p else set()
        if self.freq == "WEEKLY" and self.monthdays:
            raise CalendarError("BYMONTHDAY is not allowed with WEEKLY")
        self.weekdays = set()
        if "BYDAY" in p:
            for part in p["BYDAY"].split(","):
                match = re.fullmatch(r"([+-]?[0-9]{1,2})?(MO|TU|WE|TH|FR|SA|SU)", part)
                if not match:
                    raise CalendarError("Invalid BYDAY")
                ordinal, day = match.groups()
                if ordinal is not None and self.freq not in {"MONTHLY", "YEARLY"}:
                    raise CalendarError("Ordinal BYDAY requires MONTHLY or YEARLY")
                number = _integer(ordinal, -53, 53, nonzero=True) if ordinal else None
                if number is not None and self.freq == "MONTHLY" and abs(number) > 5:
                    raise CalendarError("Monthly BYDAY ordinal must be between 1 and 5")
                self.weekdays.add((number, DAYS[day]))
        self.positions = _numbers(p["BYSETPOS"], -366, 366, nonzero=True) if "BYSETPOS" in p else set()
        if self.positions and not (self.months or self.monthdays or self.weekdays):
            raise CalendarError("BYSETPOS requires another BY field")
        if "COUNT" in p and "UNTIL" in p:
            raise CalendarError("COUNT and UNTIL cannot be combined")
        if "COUNT" in p:
            self.count = _integer(p["COUNT"], 1, MAX_COUNT)
        if "UNTIL" in p:
            try:
                if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", p["UNTIL"]):
                    raise ValueError
                self.until = datetime.strptime(p["UNTIL"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            except ValueError:
                raise CalendarError("UNTIL must be a UTC date-time such as 20271231T235959Z") from None
            if self.until < _local_instant(self.start, self.tz):
                raise CalendarError("UNTIL precedes DTSTART")
        self.config["rrule"] = rule
        if self.start.date() not in self._period_days(self._anchor().date(), initial=True):
            raise CalendarError("DTSTART must match the RRULE")

    def _anchor(self):
        day = self.start.date()
        if self.freq == "YEARLY":
            day = day.replace(month=1, day=1)
        elif self.freq == "MONTHLY":
            day = day.replace(day=1)
        elif self.freq == "WEEKLY":
            day -= timedelta(days=(day.weekday() - self.wkst) % 7)
        return datetime.combine(day, time())

    def _period_days(self, first, *, initial=False):
        if self.freq == "YEARLY":
            length = 366 if calendar.isleap(first.year) else 365
        elif self.freq == "MONTHLY":
            length = calendar.monthrange(first.year, first.month)[1]
        elif self.freq == "WEEKLY":
            length = 7
        else:
            length = 1
        selected = []
        for offset in range(length):
            day = first + timedelta(days=offset)
            # dateutil begins the first weekly period on DTSTART, before
            # applying BYSETPOS. Later weeks use the full WKST-aligned week.
            if initial and self.freq == "WEEKLY" and day < self.start.date():
                continue
            if self.months and day.month not in self.months:
                continue
            if self.monthdays:
                last = calendar.monthrange(day.year, day.month)[1]
                if day.day not in self.monthdays and day.day - last - 1 not in self.monthdays:
                    continue
            if self.weekdays:
                match = False
                for ordinal, weekday in self.weekdays:
                    if day.weekday() != weekday:
                        continue
                    if ordinal is None:
                        match = True
                        break
                    if self.freq == "YEARLY" and not self.months:
                        index = day.timetuple().tm_yday
                        total = 366 if calendar.isleap(day.year) else 365
                    else:
                        index = day.day
                        total = calendar.monthrange(day.year, day.month)[1]
                    if ordinal in ((index - 1) // 7 + 1, -((total - index) // 7 + 1)):
                        match = True
                        break
                if not match:
                    continue
            if self.freq == "WEEKLY" and not self.weekdays and day.weekday() != self.start.weekday():
                continue
            if self.freq in {"MONTHLY", "YEARLY"} and not (self.weekdays or self.monthdays):
                if day.day != self.start.day:
                    continue
                if self.freq == "YEARLY" and not self.months and day.month != self.start.month:
                    continue
            selected.append(day)
        if self.positions:
            selected = sorted({
                selected[pos - 1 if pos > 0 else pos]
                for pos in self.positions if -len(selected) <= pos <= len(selected)
            })
        return selected

    def next_after(self, after):
        """First occurrence strictly after an aware instant, or None when exhausted."""
        if not isinstance(after, datetime) or after.utcoffset() is None:
            raise CalendarError("The reference time must be timezone aware")
        after = after.astimezone(timezone.utc)
        if not self.parts:
            instant = _local_instant(self.start, self.tz)
            return instant if instant > after else None
        # Generate unfiltered period anchors. Filtering each bounded period
        # avoids dateutil searching indefinitely for impossible combinations.
        end = self.start + relativedelta(years=MAX_YEARS)
        count = 0
        first_anchor = self._anchor()
        for anchor in rrule(
            FREQUENCIES[self.freq], dtstart=first_anchor, interval=self.interval, until=end
        ):
            if self.until is not None and anchor.date() > self.until.astimezone(self.tz).date():
                return None
            for day in self._period_days(anchor.date(), initial=anchor == first_anchor):
                wall = datetime.combine(day, self.start.time())
                if wall < self.start:
                    continue
                if wall > end:
                    break
                instant = _local_instant(wall, self.tz)
                if instant is None:
                    continue
                if self.until is not None and instant > self.until:
                    return None
                count += 1
                if self.count is not None and count > self.count:
                    return None
                if instant > after:
                    return instant
                if self.count is not None and count >= self.count:
                    return None
        if self.count is not None and count >= self.count:
            return None
        if self.until is not None and self.until <= end.replace(tzinfo=self.tz).astimezone(timezone.utc):
            return None
        raise CalendarLimitError("Calendar evaluation exceeds the 100-year limit")
