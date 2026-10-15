"""Digest schedules: validation and next run times (ADR 0006).

A schedule is a standard five-field cron expression plus an IANA time zone. The
minute and hour fields must be single numbers, so a schedule fires at most once
per local calendar day; the scheduler also drops the second firing that the
repeated hour produces when clocks fall back.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadCronError, CroniterBadDateError, croniter

MACROS = {
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}
_SINGLE_NUMBER = re.compile(r"^\d{1,2}$")


class InvalidScheduleError(ValueError):
    """The cron expression or time zone is not accepted; the message is user-facing."""


@dataclass(frozen=True)
class Schedule:
    expression: str  # normalized five-field form
    timezone: ZoneInfo

    @classmethod
    def parse(cls, expression: str, timezone: str) -> "Schedule":
        expr = " ".join(expression.split())
        if expr.startswith("@"):
            if expr not in MACROS:
                raise InvalidScheduleError(f"unsupported cron macro {expr!r}")
            expr = MACROS[expr]
        fields = expr.split(" ")
        if len(fields) != 5:
            raise InvalidScheduleError(
                "cron must have exactly five fields: minute hour day-of-month month day-of-week"
            )
        minute, hour = fields[0], fields[1]
        if not _SINGLE_NUMBER.match(minute) or int(minute) > 59:
            raise InvalidScheduleError("the minute field must be a single number between 0 and 59")
        if not _SINGLE_NUMBER.match(hour) or int(hour) > 23:
            raise InvalidScheduleError("the hour field must be a single number between 0 and 23")
        if not croniter.is_valid(expr):
            raise InvalidScheduleError(f"invalid cron expression {expression!r}")
        try:
            zone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise InvalidScheduleError(f"unknown IANA time zone {timezone!r}") from None
        schedule = cls(expr, zone)
        try:
            schedule.next_after(datetime.now(UTC))
        except (CroniterBadCronError, CroniterBadDateError):
            raise InvalidScheduleError(f"cron expression {expression!r} never fires") from None
        return schedule

    def next_after(self, after: datetime, *, last_run: datetime | None = None) -> datetime:
        """First firing strictly after `after` (aware), in UTC.

        Firings on the same local date as `last_run`, or as each other, are skipped:
        when clocks fall back, croniter yields the repeated local time twice.
        """
        if after.tzinfo is None:
            raise ValueError("after must be timezone-aware")
        seen_date = last_run.astimezone(self.timezone).date() if last_run else None
        it = croniter(self.expression, after.astimezone(self.timezone))
        while True:
            candidate: datetime = it.get_next(datetime)
            if candidate.date() != seen_date:
                return candidate.astimezone(UTC)
