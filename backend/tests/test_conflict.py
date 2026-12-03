from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from backend.scheduling.conflict import (
    TimeInterval,
    ValidationError,
    find_conflicts,
    google_event_to_interval,
    intervals_overlap,
    parse_and_validate_instant,
    suggest_same_day_alternatives,
    validate_event_fields,
)

IST = ZoneInfo("Asia/Kolkata")


def dt_ist(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=IST).astimezone(timezone.utc)


def test_back_to_back_exact_boundary_does_not_overlap() -> None:
    a_start, a_end = dt_ist(2026, 12, 10, 14, 0), dt_ist(2026, 12, 10, 15, 0)
    b_start, b_end = dt_ist(2026, 12, 10, 15, 0), dt_ist(2026, 12, 10, 16, 0)
    assert intervals_overlap(a_start, a_end, b_start, b_end) is False
    assert intervals_overlap(b_start, b_end, a_start, a_end) is False


def test_partial_contained_and_identical_overlaps() -> None:
    existing = [
        TimeInterval(
            start=dt_ist(2026, 12, 10, 14, 30),
            end=dt_ist(2026, 12, 10, 15, 30),
            event_id="evt_a",
            owner_label="User A",
        )
    ]
    # Identical
    assert len(find_conflicts(dt_ist(2026, 12, 10, 14, 30), dt_ist(2026, 12, 10, 15, 30), existing)) == 1
    # Partial left
    assert len(find_conflicts(dt_ist(2026, 12, 10, 14, 0), dt_ist(2026, 12, 10, 15, 0), existing)) == 1
    # Contained inside
    assert len(find_conflicts(dt_ist(2026, 12, 10, 14, 45), dt_ist(2026, 12, 10, 15, 15), existing)) == 1
    # Wrapping around
    assert len(find_conflicts(dt_ist(2026, 12, 10, 14, 0), dt_ist(2026, 12, 10, 16, 0), existing)) == 1
    # Edit excluding target event
    assert len(
        find_conflicts(
            dt_ist(2026, 12, 10, 14, 30),
            dt_ist(2026, 12, 10, 15, 30),
            existing,
            exclude_event_id="evt_a",
        )
    ) == 0


def test_ist_vs_utc_same_instant_collides() -> None:
    # User A: 14:30-15:30 IST == 09:00-10:00 UTC
    a_start = parse_and_validate_instant("2026-12-10T14:30:00+05:30", "Asia/Kolkata")
    a_end = parse_and_validate_instant("2026-12-10T15:30:00+05:30", "Asia/Kolkata")
    # User B: 08:30-09:30 UTC
    b_start = parse_and_validate_instant("2026-12-10T08:30:00Z", "UTC")
    b_end = parse_and_validate_instant("2026-12-10T09:30:00Z", "UTC")
    assert intervals_overlap(a_start, a_end, b_start, b_end) is True


def test_reject_naive_nonexistent_dst_and_offset_mismatch() -> None:
    # Naive timestamp rejected
    with pytest.raises(ValidationError):
        parse_and_validate_instant("2026-12-10T14:00:00", "Asia/Kolkata")

    # Offset/zone mismatch rejected
    with pytest.raises(ValidationError):
        parse_and_validate_instant("2026-12-10T14:00:00Z", "Asia/Kolkata")

    # Spring-forward nonexistent wall time in America/New_York (2026-03-08 02:30 doesn't exist)
    with pytest.raises(ValidationError):
        parse_and_validate_instant("2026-03-08T02:30:00-05:00", "America/New_York")
    with pytest.raises(ValidationError):
        parse_and_validate_instant("2026-03-08T02:30:00-04:00", "America/New_York")

    # Fall-back ambiguous wall time in America/New_York (2026-11-01 01:30 occurs twice: -04:00 and -05:00)
    fold0 = parse_and_validate_instant("2026-11-01T01:30:00-04:00", "America/New_York")
    fold1 = parse_and_validate_instant("2026-11-01T01:30:00-05:00", "America/New_York")
    assert (fold1 - fold0).total_seconds() == 3600

    # Wrong offset for ambiguous time rejected
    with pytest.raises(ValidationError):
        parse_and_validate_instant("2026-11-01T01:30:00-06:00", "America/New_York")


def test_validate_event_fields_bounds() -> None:
    with pytest.raises(ValidationError):
        validate_event_fields(
            title="   ",
            start_raw="2026-12-10T14:00:00+05:30",
            end_raw="2026-12-10T15:00:00+05:30",
            time_zone="Asia/Kolkata",
        )
    with pytest.raises(ValidationError):
        validate_event_fields(
            title="Backwards",
            start_raw="2026-12-10T15:00:00+05:30",
            end_raw="2026-12-10T14:00:00+05:30",
            time_zone="Asia/Kolkata",
        )


def test_worked_case_alternatives_1330_and_1530() -> None:
    # PDF p.5 worked case:
    # A's confirmed booking: 14:30-15:30 IST
    # B's attempted booking: 14:00-15:00 IST
    # Expected alternatives: 13:30-14:30 IST and 15:30-16:30 IST
    blocking = [
        TimeInterval(
            start=dt_ist(2026, 12, 10, 14, 30),
            end=dt_ist(2026, 12, 10, 15, 30),
            event_id="evt_a",
            owner_label="User A",
        )
    ]
    alts = suggest_same_day_alternatives(
        requested_start_utc=dt_ist(2026, 12, 10, 14, 0),
        requested_end_utc=dt_ist(2026, 12, 10, 15, 0),
        blocking_intervals=blocking,
        calendar_zone="Asia/Kolkata",
        now_utc=dt_ist(2026, 12, 10, 9, 0),
    )
    assert len(alts) == 2
    assert alts[0].start.astimezone(IST).strftime("%H:%M") == "13:30"
    assert alts[0].end.astimezone(IST).strftime("%H:%M") == "14:30"
    assert alts[1].start.astimezone(IST).strftime("%H:%M") == "15:30"
    assert alts[1].end.astimezone(IST).strftime("%H:%M") == "16:30"


def test_alternatives_exclude_elapsed_starts_and_use_gap_edge_fallback() -> None:
    # Current time is 16:40 IST; 17:00-17:10 is busy.
    # For a 55-min event: 17:10-18:05 doesn't fit, wait: let's make 16:55-18:00 free (65 mins),
    # with busy 09:00-16:55 -> only gap is [16:55, 18:00).
    # On 15-min grid, only 17:00-17:55 fits (1 candidate < 2), so gap-edge fallback finds 16:55-17:50 AND 17:05-18:00!
    blocking = [
        TimeInterval(
            start=dt_ist(2026, 12, 10, 9, 0),
            end=dt_ist(2026, 12, 10, 16, 55),
            event_id="busy_block",
            owner_label="User A",
        )
    ]
    alts = suggest_same_day_alternatives(
        requested_start_utc=dt_ist(2026, 12, 10, 16, 45),
        requested_end_utc=dt_ist(2026, 12, 10, 17, 40),  # 55 minutes
        blocking_intervals=blocking,
        calendar_zone="Asia/Kolkata",
        now_utc=dt_ist(2026, 12, 10, 16, 40),
    )
    assert len(alts) == 2
    starts = {a.start.astimezone(IST).strftime("%H:%M") for a in alts}
    assert "17:00" in starts
    assert "16:55" in starts or "17:05" in starts


def test_alternatives_zero_or_one_fit_when_day_full() -> None:
    blocking = [
        TimeInterval(
            start=dt_ist(2026, 12, 10, 9, 0),
            end=dt_ist(2026, 12, 10, 17, 0),
            event_id="all_day_ish",
            owner_label="User A",
        )
    ]
    # Only [17:00, 18:00) is open -> a 60-min slot fits exactly once!
    alts_one = suggest_same_day_alternatives(
        requested_start_utc=dt_ist(2026, 12, 10, 14, 0),
        requested_end_utc=dt_ist(2026, 12, 10, 15, 0),
        blocking_intervals=blocking,
        calendar_zone="Asia/Kolkata",
        now_utc=dt_ist(2026, 12, 10, 8, 0),
    )
    assert len(alts_one) == 1
    assert alts_one[0].start.astimezone(IST).strftime("%H:%M") == "17:00"

    # A 90-min slot fits zero times
    alts_zero = suggest_same_day_alternatives(
        requested_start_utc=dt_ist(2026, 12, 10, 14, 0),
        requested_end_utc=dt_ist(2026, 12, 10, 15, 30),
        blocking_intervals=blocking,
        calendar_zone="Asia/Kolkata",
        now_utc=dt_ist(2026, 12, 10, 8, 0),
    )
    assert alts_zero == []


def test_google_event_conversion_ignores_cancelled_and_transparent_and_handles_all_day() -> None:
    assert (
        google_event_to_interval(
            {
                "id": "c1",
                "status": "cancelled",
                "start": {"dateTime": "2026-12-10T10:00:00+05:30"},
                "end": {"dateTime": "2026-12-10T11:00:00+05:30"},
            },
            "Asia/Kolkata",
        )
        is None
    )
    assert (
        google_event_to_interval(
            {
                "id": "t1",
                "status": "confirmed",
                "transparency": "transparent",
                "start": {"dateTime": "2026-12-10T10:00:00+05:30"},
                "end": {"dateTime": "2026-12-10T11:00:00+05:30"},
            },
            "Asia/Kolkata",
        )
        is None
    )
    all_day = google_event_to_interval(
        {
            "id": "ad1",
            "status": "confirmed",
            "start": {"date": "2026-12-10"},
            "end": {"date": "2026-12-11"},
        },
        "Asia/Kolkata",
        owner_label="External / unknown",
    )
    assert all_day is not None
    assert all_day.start == dt_ist(2026, 12, 10, 0, 0)
    assert all_day.end == dt_ist(2026, 12, 11, 0, 0)
