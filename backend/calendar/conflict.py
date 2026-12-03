from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Strict RFC3339 date-time with explicit offset (Z or +/-HH:MM)
_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:[Zz]|[+-]\d{2}:\d{2})$"
)


class ValidationError(ValueError):
    """Raised when date/time, timezone, or interval constraints fail."""


@dataclass(frozen=True)
class TimeInterval:
    """Half-open UTC interval [start, end) with optional metadata."""

    start: datetime
    end: datetime
    event_id: str = ""
    owner_label: str = "External / unknown"

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("TimeInterval requires timezone-aware datetimes")
        if self.end <= self.start:
            raise ValueError("TimeInterval requires end > start")


@dataclass(frozen=True)
class ComputedAlternative:
    """Suggested same-day alternative slot in the shared calendar timezone."""

    start: datetime
    end: datetime
    time_zone: str

    def to_iso_dict(self) -> dict[str, str]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "timeZone": self.time_zone,
        }


def parse_iana_zone(zone_name: str) -> ZoneInfo:
    """Validate and return an IANA ZoneInfo instance."""
    if not zone_name or not isinstance(zone_name, str):
        raise ValidationError("timeZone must be a non-empty IANA timezone name.")
    try:
        return ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValidationError(f"Unknown IANA timeZone: {zone_name!r}") from exc


def parse_rfc3339_instant(raw_value: str, field_name: str = "timestamp") -> datetime:
    """Parse an RFC3339 instant with an explicit offset and return a UTC datetime."""
    if not isinstance(raw_value, str) or not _RFC3339_RE.match(raw_value.strip()):
        raise ValidationError(
            f"{field_name} must be an RFC3339 timestamp with an explicit offset (e.g., 2026-12-04T14:00:00+05:30 or Z)."
        )
    normalized = raw_value.strip()
    if normalized.endswith(("z", "Z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValidationError(f"Invalid RFC3339 {field_name}: {raw_value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValidationError(f"{field_name} must include a timezone offset.")
    return parsed.astimezone(timezone.utc)


def parse_and_validate_instant(
    raw_value: str,
    iana_zone: str,
    field_name: str = "timestamp",
) -> datetime:
    """Parse RFC3339 timestamp and verify offset consistency with the IANA zone.

    Rejects naive timestamps, nonexistent DST wall times, and offset/zone mismatches.
    Returns the normalized UTC instant.
    """
    zone = parse_iana_zone(iana_zone)
    if not isinstance(raw_value, str) or not _RFC3339_RE.match(raw_value.strip()):
        raise ValidationError(
            f"{field_name} must be an RFC3339 timestamp with an explicit offset."
        )
    normalized = raw_value.strip()
    if normalized.endswith(("z", "Z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValidationError(f"Invalid RFC3339 {field_name}: {raw_value!r}") from exc

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValidationError(f"{field_name} must include an explicit offset.")

    dt_utc = parsed.astimezone(timezone.utc)
    dt_in_zone = dt_utc.astimezone(zone)

    # Verify the supplied offset matches the zone's actual offset at that instant,
    # and the local wall time round-trips cleanly (catches nonexistent DST times).
    if (
        dt_in_zone.utcoffset() != parsed.utcoffset()
        or dt_in_zone.replace(tzinfo=None) != parsed.replace(tzinfo=None)
    ):
        raise ValidationError(
            f"{field_name} offset ({parsed.utcoffset()}) is inconsistent with timeZone {iana_zone!r} "
            f"or represents a nonexistent local wall time."
        )
    return dt_utc


def validate_event_fields(
    *,
    title: str,
    start_raw: str,
    end_raw: str,
    time_zone: str,
    description: str = "",
    min_duration_minutes: int = 5,
    max_duration_hours: int = 24,
    max_title_length: int = 200,
    max_description_length: int = 2000,
) -> tuple[str, datetime, datetime, str, str]:
    """Validate and normalize event fields, returning (title, start_utc, end_utc, zone, description)."""
    clean_title = title.strip()
    if not clean_title:
        raise ValidationError("title must not be empty.")
    if len(clean_title) > max_title_length:
        raise ValidationError(f"title must be at most {max_title_length} characters.")

    if len(description) > max_description_length:
        raise ValidationError(
            f"description must be at most {max_description_length} characters."
        )

    parse_iana_zone(time_zone)
    start_utc = parse_and_validate_instant(start_raw, time_zone, field_name="start")
    end_utc = parse_and_validate_instant(end_raw, time_zone, field_name="end")

    if end_utc <= start_utc:
        raise ValidationError("end must be strictly after start.")

    duration = end_utc - start_utc
    if duration < timedelta(minutes=min_duration_minutes):
        raise ValidationError(
            f"Event duration must be at least {min_duration_minutes} minutes."
        )
    if duration > timedelta(hours=max_duration_hours):
        raise ValidationError(
            f"Event duration must not exceed {max_duration_hours} hours."
        )

    return clean_title, start_utc, end_utc, time_zone, description


def intervals_overlap(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    """Half-open interval overlap check: exact shared boundaries are allowed."""
    return a_start < b_end and b_start < a_end


def google_event_to_interval(
    raw_event: dict,
    calendar_zone: str,
    owner_label: str = "External / unknown",
) -> TimeInterval | None:
    """Convert a Google Calendar event resource into a blocking TimeInterval, or None if ignored."""
    if raw_event.get("status") == "cancelled":
        return None
    if raw_event.get("transparency") == "transparent":
        return None

    start_obj = raw_event.get("start") or {}
    end_obj = raw_event.get("end") or {}
    event_id = str(raw_event.get("id") or "")
    zone = ZoneInfo(calendar_zone)

    if "dateTime" in start_obj and "dateTime" in end_obj:
        start_utc = parse_rfc3339_instant(start_obj["dateTime"], "google.start.dateTime")
        end_utc = parse_rfc3339_instant(end_obj["dateTime"], "google.end.dateTime")
    elif "date" in start_obj and "date" in end_obj:
        # All-day events use inclusive start.date and exclusive end.date in calendar_zone.
        start_date = date.fromisoformat(start_obj["date"])
        end_date = date.fromisoformat(end_obj["date"])
        start_local = datetime.combine(start_date, time(0, 0), tzinfo=zone)
        end_local = datetime.combine(end_date, time(0, 0), tzinfo=zone)
        start_utc = start_local.astimezone(timezone.utc)
        end_utc = end_local.astimezone(timezone.utc)
    else:
        return None

    if end_utc <= start_utc:
        return None

    return TimeInterval(
        start=start_utc,
        end=end_utc,
        event_id=event_id,
        owner_label=owner_label,
    )


def find_conflicts(
    requested_start_utc: datetime,
    requested_end_utc: datetime,
    blocking_intervals: Sequence[TimeInterval],
    exclude_event_id: str | None = None,
) -> list[TimeInterval]:
    """Return all blocking intervals that overlap the requested half-open interval."""
    conflicts: list[TimeInterval] = []
    for interval in blocking_intervals:
        if exclude_event_id and interval.event_id == exclude_event_id:
            continue
        if intervals_overlap(
            requested_start_utc, requested_end_utc, interval.start, interval.end
        ):
            conflicts.append(interval)
    conflicts.sort(key=lambda item: (item.start, item.end, item.event_id))
    return conflicts


def parse_hhmm(hhmm: str) -> time:
    """Parse an HH:MM string into a time object."""
    parts = hhmm.strip().split(":")
    if len(parts) != 2:
        raise ValidationError(f"Invalid HH:MM time format: {hhmm!r}")
    return time(int(parts[0]), int(parts[1]))


def business_window_for_instant(
    instant_utc: datetime,
    calendar_zone: str,
    work_start_hhmm: str = "09:00",
    work_end_hhmm: str = "18:00",
) -> tuple[datetime, datetime]:
    """Return [window_start_utc, window_end_utc) for the local calendar date of instant_utc."""
    zone = parse_iana_zone(calendar_zone)
    local_dt = instant_utc.astimezone(zone)
    local_day = local_dt.date()
    win_start_local = datetime.combine(local_day, parse_hhmm(work_start_hhmm), tzinfo=zone)
    win_end_local = datetime.combine(local_day, parse_hhmm(work_end_hhmm), tzinfo=zone)
    return win_start_local.astimezone(timezone.utc), win_end_local.astimezone(timezone.utc)


def merge_intervals(intervals: Iterable[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Merge overlapping or adjacent [start, end) intervals."""
    sorted_items = sorted((s, e) for s, e in intervals if e > s)
    if not sorted_items:
        return []
    merged: list[tuple[datetime, datetime]] = [sorted_items[0]]
    for start, end in sorted_items[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def subtract_intervals(
    window_start: datetime,
    window_end: datetime,
    busy_intervals: Sequence[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Subtract merged busy intervals from [window_start, window_end)."""
    if window_end <= window_start:
        return []
    clipped = [
        (max(window_start, s), min(window_end, e))
        for s, e in busy_intervals
        if e > window_start and s < window_end
    ]
    merged_busy = merge_intervals(clipped)
    gaps: list[tuple[datetime, datetime]] = []
    cursor = window_start
    for busy_start, busy_end in merged_busy:
        if busy_start > cursor:
            gaps.append((cursor, busy_start))
        cursor = max(cursor, busy_end)
    if cursor < window_end:
        gaps.append((cursor, window_end))
    return gaps


def _align_up_to_step(dt_local: datetime, step_minutes: int) -> datetime:
    """Align a local datetime upward to the next step_minutes boundary on the clock."""
    minute_of_day = dt_local.hour * 60 + dt_local.minute
    has_sub_minute = dt_local.second > 0 or dt_local.microsecond > 0
    if not has_sub_minute and minute_of_day % step_minutes == 0:
        return dt_local.replace(second=0, microsecond=0)
    next_minutes = ((minute_of_day // step_minutes) + 1) * step_minutes
    day_midnight = dt_local.replace(hour=0, minute=0, second=0, microsecond=0)
    return day_midnight + timedelta(minutes=next_minutes)


def suggest_same_day_alternatives(
    *,
    requested_start_utc: datetime,
    requested_end_utc: datetime,
    blocking_intervals: Sequence[TimeInterval],
    calendar_zone: str,
    now_utc: datetime,
    exclude_event_id: str | None = None,
    work_start_hhmm: str = "09:00",
    work_end_hhmm: str = "18:00",
    max_alternatives: int = 2,
) -> list[ComputedAlternative]:
    """Compute up to `max_alternatives` same-day open slots in `calendar_zone`.

    Follows PDF specification:
    - Window is [work_start, work_end) on local_date(requested_start, calendar_zone).
    - Excludes elapsed starts (< now_utc) for current-day suggestions.
    - Checks 15-minute grid candidates first; falls back to gap-edge and 5-min/1-min
      candidates if fewer than `max_alternatives` valid grid slots exist.
    - Deduplicates starts and orders deterministically by
      (abs(candidate_start - requested_start), candidate_start).
    """
    zone = parse_iana_zone(calendar_zone)
    duration = requested_end_utc - requested_start_utc
    if duration <= timedelta(0):
        return []

    win_start_utc, win_end_utc = business_window_for_instant(
        requested_start_utc, calendar_zone, work_start_hhmm, work_end_hhmm
    )
    # Exclude elapsed starts on the current day (round up sub-minute clock to clean minute)
    clean_now = (
        now_utc.replace(second=0, microsecond=0) + timedelta(minutes=1)
        if (now_utc.second > 0 or now_utc.microsecond > 0)
        else now_utc
    )
    effective_start_utc = max(win_start_utc, clean_now)
    if effective_start_utc + duration > win_end_utc:
        return []

    relevant_busy = [
        (item.start, item.end)
        for item in blocking_intervals
        if not (exclude_event_id and item.event_id == exclude_event_id)
    ]
    gaps = subtract_intervals(effective_start_utc, win_end_utc, relevant_busy)
    if not gaps:
        return []

    seen_starts: set[datetime] = set()
    gap_candidates: list[list[datetime]] = []

    def _fits_gap(cand_start_utc: datetime, gap_start: datetime, gap_end: datetime) -> bool:
        return (
            cand_start_utc >= effective_start_utc
            and cand_start_utc + duration <= win_end_utc
            and cand_start_utc >= gap_start
            and cand_start_utc + duration <= gap_end
        )

    for gap_start, gap_end in gaps:
        if gap_end - gap_start < duration:
            continue
        per_gap: list[datetime] = []

        def add_to_gap(cand_start_utc: datetime) -> None:
            if cand_start_utc in seen_starts:
                return
            if _fits_gap(cand_start_utc, gap_start, gap_end):
                seen_starts.add(cand_start_utc)
                per_gap.append(cand_start_utc)

        # Pass 1: 15-minute grid in calendar_zone
        cursor_local = _align_up_to_step(gap_start.astimezone(zone), 15)
        cursor_utc = cursor_local.astimezone(timezone.utc)
        while cursor_utc + duration <= gap_end:
            add_to_gap(cursor_utc)
            cursor_local = cursor_local + timedelta(minutes=15)
            cursor_utc = cursor_local.astimezone(timezone.utc)

        # Pass 2: Gap-edge and finer-grained starts if grid had < max_alternatives in this gap
        if len(per_gap) < max_alternatives:
            add_to_gap(gap_start)
            add_to_gap(gap_end - duration)
        if len(per_gap) < max_alternatives:
            for step in (5, 1):
                cursor_local = _align_up_to_step(gap_start.astimezone(zone), step)
                cursor_utc = cursor_local.astimezone(timezone.utc)
                while cursor_utc + duration <= gap_end:
                    add_to_gap(cursor_utc)
                    cursor_local = cursor_local + timedelta(minutes=step)
                    cursor_utc = cursor_local.astimezone(timezone.utc)
                if len(per_gap) >= max_alternatives:
                    break

        if per_gap:
            per_gap.sort(
                key=lambda s: (abs((s - requested_start_utc).total_seconds()), s)
            )
            gap_candidates.append(per_gap)

    # Diversity pass 1: pick the best candidate from each distinct contiguous gap
    selected: list[datetime] = [group[0] for group in gap_candidates]
    selected.sort(key=lambda s: (abs((s - requested_start_utc).total_seconds()), s))

    # Diversity pass 2: if fewer than max_alternatives, pick non-overlapping slots from remaining
    all_remaining = [cand for group in gap_candidates for cand in group[1:]]
    all_remaining.sort(key=lambda s: (abs((s - requested_start_utc).total_seconds()), s))

    if len(selected) < max_alternatives:
        for cand in all_remaining:
            if all(not intervals_overlap(cand, cand + duration, s, s + duration) for s in selected):
                selected.append(cand)
                if len(selected) >= max_alternatives:
                    break

    # Pass 3: if still fewer than max_alternatives (e.g., narrow single gap), allow shifted starts
    if len(selected) < max_alternatives:
        for cand in all_remaining:
            if cand not in selected:
                selected.append(cand)
                if len(selected) >= max_alternatives:
                    break

    selected = selected[:max_alternatives]
    selected.sort(key=lambda s: (abs((s - requested_start_utc).total_seconds()), s))
    return [
        ComputedAlternative(
            start=start_utc.astimezone(zone),
            end=(start_utc + duration).astimezone(zone),
            time_zone=calendar_zone,
        )
        for start_utc in selected
    ]
