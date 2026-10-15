from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from repo_digest.scheduler.cron import InvalidScheduleError, Schedule

HCM = "Asia/Ho_Chi_Minh"
NY = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    ("expression", "normalized"),
    [
        ("0 8 * * *", "0 8 * * *"),
        ("  30   7 * * 1-5 ", "30 7 * * 1-5"),
        ("0 9 */2 * *", "0 9 */2 * *"),
        ("@daily", "0 0 * * *"),
        ("@weekly", "0 0 * * 0"),
    ],
)
def test_accepts_one_firing_per_day(expression: str, normalized: str) -> None:
    assert Schedule.parse(expression, HCM).expression == normalized


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("0 8,20 * * *", "hour field"),
        ("0 */6 * * *", "hour field"),
        ("0 8-10 * * *", "hour field"),
        ("*/30 8 * * *", "minute field"),
        ("0 24 * * *", "hour field"),
        ("60 8 * * *", "minute field"),
        ("0 8 * *", "five fields"),
        ("0 0 8 * * *", "five fields"),
        ("@hourly", "unsupported cron macro"),
        ("@reboot", "unsupported cron macro"),
        ("0 8 * * mon-funday", "invalid cron"),
        ("0 8 31 2 *", "never fires"),
    ],
)
def test_rejects_invalid_or_multiple_daily_firings(expression: str, message: str) -> None:
    with pytest.raises(InvalidScheduleError, match=message):
        Schedule.parse(expression, HCM)


def test_rejects_unknown_time_zone() -> None:
    with pytest.raises(InvalidScheduleError, match="time zone"):
        Schedule.parse("0 8 * * *", "Asia/Saigon-ish")


def test_next_after_uses_the_subscription_time_zone() -> None:
    schedule = Schedule.parse("0 8 * * *", HCM)

    # 2026-10-15 03:00 UTC is 10:00 in Ho Chi Minh City, after today's 08:00.
    nxt = schedule.next_after(datetime(2026, 10, 15, 3, 0, tzinfo=UTC))

    assert nxt == datetime(2026, 10, 16, 1, 0, tzinfo=UTC)  # 08:00 +07:00
    assert nxt.tzinfo == UTC


def test_next_after_is_strictly_after() -> None:
    schedule = Schedule.parse("0 8 * * *", HCM)
    at_fire_time = datetime(2026, 10, 16, 1, 0, tzinfo=UTC)

    assert schedule.next_after(at_fire_time) == datetime(2026, 10, 17, 1, 0, tzinfo=UTC)


def test_weekday_schedule_skips_weekend() -> None:
    schedule = Schedule.parse("0 8 * * 1-5", HCM)
    friday_after_8 = datetime(2026, 10, 16, 2, 0, tzinfo=UTC)  # Friday 09:00 local

    assert schedule.next_after(friday_after_8).astimezone(ZoneInfo(HCM)) == datetime(
        2026, 10, 19, 8, 0, tzinfo=ZoneInfo(HCM)
    )


def test_spring_forward_still_fires_once_that_day() -> None:
    # 02:30 does not exist in New York on 2026-03-08; the firing moves to 03:00.
    schedule = Schedule.parse("30 2 * * *", "America/New_York")
    after = datetime(2026, 3, 7, 12, 0, tzinfo=NY)

    nxt = schedule.next_after(after).astimezone(NY)

    assert nxt.date().isoformat() == "2026-03-08"
    assert nxt.hour == 3


def test_fall_back_fires_once_on_the_repeated_hour() -> None:
    # 01:30 happens twice in New York on 2026-11-01.
    schedule = Schedule.parse("30 1 * * *", "America/New_York")
    first = schedule.next_after(datetime(2026, 10, 31, 12, 0, tzinfo=NY))

    second = schedule.next_after(first, last_run=first)

    assert first.astimezone(NY).date().isoformat() == "2026-11-01"
    assert second.astimezone(NY).date().isoformat() == "2026-11-02"


def test_naive_datetimes_are_refused() -> None:
    schedule = Schedule.parse("0 8 * * *", HCM)

    with pytest.raises(ValueError, match="timezone-aware"):
        schedule.next_after(datetime(2026, 10, 15, 3, 0))  # noqa: DTZ001
