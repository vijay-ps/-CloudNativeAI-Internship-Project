from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

from backend.auth.security import get_valid_google_access_token
from backend.scheduling.conflict import (
    TimeInterval,
    ValidationError,
    business_window_for_instant,
    find_conflicts,
    google_event_to_interval,
    parse_iana_zone,
    parse_rfc3339_instant,
    suggest_same_day_alternatives,
    validate_event_fields,
)
from backend.scheduling.google_client import (
    GoogleCalendarClient,
    GoogleUpstreamError,
    deterministic_google_event_id,
)
from backend.config import Settings
from backend.models import (
    ActorContext,
    AlternativeSlot,
    ConflictEntry,
    EventCreateRequest,
    EventsListResponse,
    EventUpdateRequest,
    NormalizedEvent,
    RequestedInterval,
    ScheduleConflictDetail,
)
from backend.storage.base import (
    CalendarBusyError,
    CalendarLockRecord,
    ConflictLogRecord,
    EventMetaRecord,
    LockRecoveryRequiredError,
    OperationRecord,
    StorageBackend,
)


@dataclass
class ServiceResult:
    """Outcome returned by write operations so routes can return exact status & JSON."""

    status_code: int
    body: dict[str, Any] | None = None


class ServiceError(Exception):
    """Structured domain/HTTP error raised by CalendarService."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.body = body


class CalendarService:
    """Coordinates Google Calendar API, conflict engine, and Firestore persistence."""

    def __init__(
        self,
        *,
        settings: Settings,
        storage: StorageBackend,
        google_client: GoogleCalendarClient,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.google_client = google_client
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def now(self) -> datetime:
        current = self._clock()
        if current.tzinfo is None:
            return current.replace(tzinfo=timezone.utc)
        return current.astimezone(timezone.utc)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    async def list_events(
        self,
        *,
        actor: ActorContext,
        from_raw: str,
        to_raw: str,
        display_zone: str | None,
        request_id: str,
    ) -> EventsListResponse:
        try:
            time_min_utc = parse_rfc3339_instant(from_raw, "from")
            time_max_utc = parse_rfc3339_instant(to_raw, "to")
            target_zone = display_zone or self.settings.calendar_time_zone
            parse_iana_zone(target_zone)
        except ValidationError as exc:
            raise ServiceError(status_code=422, code="INVALID_INPUT", message=str(exc)) from exc

        if time_max_utc <= time_min_utc:
            raise ServiceError(
                status_code=422,
                code="INVALID_INPUT",
                message="'to' must be strictly after 'from'.",
            )
        if time_max_utc - time_min_utc > timedelta(days=self.settings.max_query_days):
            raise ServiceError(
                status_code=422,
                code="RANGE_TOO_LARGE",
                message=f"Query range cannot exceed {self.settings.max_query_days} days.",
            )

        raw_events = await self._call_google_read(
            actor=actor,
            fn=lambda token: self.google_client.list_events(
                access_token=token,
                calendar_id=self.settings.shared_calendar_id,
                time_min=time_min_utc.isoformat(),
                time_max=time_max_utc.isoformat(),
                single_events=True,
            ),
        )

        # Gather possible metadata IDs (occurrence ID and recurringEventId)
        lookup_ids: list[str] = []
        for raw in raw_events:
            eid = str(raw.get("id") or "")
            if eid:
                lookup_ids.append(eid)
            rec_id = str(raw.get("recurringEventId") or "")
            if rec_id and rec_id not in lookup_ids:
                lookup_ids.append(rec_id)

        meta_map = await self.storage.list_event_meta(
            self.settings.shared_calendar_id, lookup_ids
        )

        normalized: list[NormalizedEvent] = []
        for raw in raw_events:
            if raw.get("status") == "cancelled":
                continue
            eid = str(raw.get("id") or "")
            rec_id = str(raw.get("recurringEventId") or "")
            meta = meta_map.get(eid) or (meta_map.get(rec_id) if rec_id else None)
            event = self._normalize_event(
                raw=raw,
                meta=meta,
                actor=actor,
                display_zone=target_zone,
            )
            if event is not None:
                normalized.append(event)

        return EventsListResponse(
            events=normalized,
            calendarId=self.settings.shared_calendar_id,
            calendarName=self.settings.shared_calendar_name,
            calendarZone=self.settings.calendar_time_zone,
            displayZone=target_zone,
            fetchedAt=self.now().isoformat(),
        )

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------
    async def create_event(
        self,
        *,
        actor: ActorContext,
        payload: EventCreateRequest,
        idempotency_key: str | None,
        request_id: str,
    ) -> ServiceResult:
        self._require_member(actor)
        idem_key = self._require_idempotency_key(idempotency_key)

        try:
            title, start_utc, end_utc, zone_name, description = validate_event_fields(
                title=payload.title,
                start_raw=payload.start,
                end_raw=payload.end,
                time_zone=payload.timeZone,
                description=payload.description,
                min_duration_minutes=self.settings.min_event_duration_minutes,
                max_duration_hours=self.settings.max_event_duration_hours,
                max_title_length=self.settings.max_title_length,
                max_description_length=self.settings.max_description_length,
            )
        except ValidationError as exc:
            raise ServiceError(status_code=422, code="INVALID_INPUT", message=str(exc)) from exc

        payload_hash = _canonical_hash(
            {
                "op": "create",
                "title": title,
                "start": start_utc.isoformat(),
                "end": end_utc.isoformat(),
                "timeZone": zone_name,
                "description": description,
            }
        )
        op_id = _operation_id(actor.sub, "create", idem_key)
        deterministic_id = deterministic_google_event_id(
            self.settings.shared_calendar_id, actor.sub, idem_key
        )
        recovery_marker = f"sc:{op_id}"

        now = self.now()
        pending_record = OperationRecord(
            op_id=op_id,
            idempotency_key=idem_key,
            actor_sub=actor.sub,
            operation="create",
            payload_hash=payload_hash,
            status="pending",
            provider_event_id=deterministic_id,
            recovery_marker=recovery_marker,
            intended_summary={
                "title": title,
                "start": start_utc.isoformat(),
                "end": end_utc.isoformat(),
                "timeZone": zone_name,
            },
            expires_at=now + timedelta(hours=24),
            created_at=now,
            updated_at=now,
        )

        op_record, created_new = await self.storage.create_or_get_pending_operation(pending_record)
        if not created_new:
            return await self._handle_existing_operation(
                actor=actor,
                op_record=op_record,
                expected_hash=payload_hash,
                request_id=request_id,
            )

        # Acquire shared calendar lock
        await self._acquire_lock_with_recovery(
            actor=actor,
            op_record=op_record,
            request_id=request_id,
        )

        lock_held = True
        try:
            # Fetch fresh Google events covering requested interval + business hours window
            raw_events = await self._fetch_conflict_window(
                actor=actor,
                requested_start_utc=start_utc,
                requested_end_utc=end_utc,
            )
            blocking = await self._build_blocking_intervals(raw_events)
            conflicts = find_conflicts(start_utc, end_utc, blocking)

            if conflicts:
                alternatives = suggest_same_day_alternatives(
                    requested_start_utc=start_utc,
                    requested_end_utc=end_utc,
                    blocking_intervals=blocking,
                    calendar_zone=self.settings.calendar_time_zone,
                    now_utc=self.now(),
                    work_start_hhmm=self.settings.working_hours_start,
                    work_end_hhmm=self.settings.working_hours_end,
                )
                conflict_detail = await self._record_conflict_outcome(
                    actor=actor,
                    op_record=op_record,
                    conflicts=conflicts,
                    alternatives=alternatives,
                    requested_start=payload.start,
                    requested_end=payload.end,
                    requested_zone=zone_name,
                    request_id=request_id,
                )
                return ServiceResult(status_code=409, body=conflict_detail.model_dump())

            zone = ZoneInfo(zone_name)
            google_body = {
                "id": deterministic_id,
                "summary": title,
                "description": description,
                "start": {
                    "dateTime": start_utc.astimezone(zone).isoformat(),
                    "timeZone": zone_name,
                },
                "end": {
                    "dateTime": end_utc.astimezone(zone).isoformat(),
                    "timeZone": zone_name,
                },
                "extendedProperties": {
                    "private": {
                        "sc_op": recovery_marker,
                        "sc_actor": actor.sub,
                        "sc_source": "mcp" if actor.authType == "mcp" else "web",
                    }
                },
            }

            try:
                created = await self._call_google_write(
                    actor=actor,
                    fn=lambda token: self.google_client.insert_event(
                        access_token=token,
                        calendar_id=self.settings.shared_calendar_id,
                        body=google_body,
                    ),
                )
            except GoogleUpstreamError as exc:
                if exc.is_timeout:
                    # Bounded recovery: check if Google actually inserted the event
                    op_record.status = "unresolved"
                    op_record.updated_at = self.now()
                    await self.storage.update_operation(op_record)
                    recovered = await self._reconcile_create_timeout(
                        actor=actor,
                        op_record=op_record,
                        zone_name=zone_name,
                        request_id=request_id,
                    )
                    if recovered is not None:
                        return recovered
                    # Keep lock in recovery_required and hold further writes
                    await self.storage.mark_lock_recovery_required(
                        calendar_id=self.settings.shared_calendar_id,
                        operation_id=op_record.op_id,
                    )
                    lock_held = False
                    raise ServiceError(
                        status_code=503,
                        code="UNRESOLVED_WRITE",
                        message="Booking status is uncertain after upstream timeout. Refresh and check before retrying.",
                    ) from exc

                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=exc.status_code,
                    code=exc.code,
                    message=str(exc),
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=exc.status_code, code=exc.code, message=str(exc)
                ) from exc

            # Google succeeded -> persist event_meta & operation BEFORE releasing lock
            return await self._finalize_create_success(
                actor=actor,
                op_record=op_record,
                google_event=created,
                zone_name=zone_name,
            )
        finally:
            if lock_held:
                await self.storage.release_calendar_lock(
                    calendar_id=self.settings.shared_calendar_id,
                    operation_id=op_record.op_id,
                )

    # ------------------------------------------------------------------
    # Patch
    # ------------------------------------------------------------------
    async def patch_event(
        self,
        *,
        actor: ActorContext,
        event_id: str,
        payload: EventUpdateRequest,
        if_match: str | None,
        idempotency_key: str | None,
        request_id: str,
    ) -> ServiceResult:
        self._require_member(actor)
        idem_key = self._require_idempotency_key(idempotency_key)
        expected_etag = self._require_if_match(if_match)

        payload_dict = payload.model_dump(exclude_none=True)
        if not payload_dict:
            raise ServiceError(
                status_code=422,
                code="INVALID_INPUT",
                message="PATCH payload must include at least one field to update.",
            )

        payload_hash = _canonical_hash(
            {
                "op": "patch",
                "eventId": event_id,
                "ifMatch": expected_etag,
                **payload_dict,
            }
        )
        op_id = _operation_id(actor.sub, "patch", idem_key)
        recovery_marker = f"sc:{op_id}"
        now = self.now()

        pending_record = OperationRecord(
            op_id=op_id,
            idempotency_key=idem_key,
            actor_sub=actor.sub,
            operation="patch",
            payload_hash=payload_hash,
            status="pending",
            provider_event_id=event_id,
            recovery_marker=recovery_marker,
            intended_summary=payload_dict,
            expires_at=now + timedelta(hours=24),
            created_at=now,
            updated_at=now,
        )
        op_record, created_new = await self.storage.create_or_get_pending_operation(pending_record)
        if not created_new:
            return await self._handle_existing_operation(
                actor=actor,
                op_record=op_record,
                expected_hash=payload_hash,
                request_id=request_id,
            )

        await self._acquire_lock_with_recovery(
            actor=actor,
            op_record=op_record,
            request_id=request_id,
        )

        lock_held = True
        try:
            current_raw = await self._call_google_read(
                actor=actor,
                fn=lambda token: self.google_client.get_event(
                    access_token=token,
                    calendar_id=self.settings.shared_calendar_id,
                    event_id=event_id,
                ),
            )
            if current_raw is None:
                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=404,
                    code="EVENT_NOT_FOUND",
                    message="Event not found.",
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=404, code="EVENT_NOT_FOUND", message="Event not found."
                )

            meta = await self.storage.get_event_meta(self.settings.shared_calendar_id, event_id)
            if not self._can_actor_edit(raw=current_raw, meta=meta, actor=actor):
                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=403,
                    code="FORBIDDEN_EVENT_ACCESS",
                    message="You can only modify your own events.",
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=403,
                    code="FORBIDDEN_EVENT_ACCESS",
                    message="You can only modify your own events.",
                )

            current_etag = str(current_raw.get("etag") or "")
            if current_etag != expected_etag:
                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=412,
                    code="STALE_ETAG",
                    message="Event has changed since you last loaded it. Reload and retry.",
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=412,
                    code="STALE_ETAG",
                    message="Event has changed since you last loaded it. Reload and retry.",
                )

            # Merge original fields with requested updates
            merged_title = (
                payload.title
                if payload.title is not None
                else str(current_raw.get("summary") or "Untitled")
            )
            merged_desc = (
                payload.description
                if payload.description is not None
                else str(current_raw.get("description") or "")
            )
            orig_start = current_raw.get("start") or {}
            orig_end = current_raw.get("end") or {}
            merged_zone = (
                payload.timeZone
                or str(orig_start.get("timeZone") or "")
                or self.settings.calendar_time_zone
            )

            try:
                zone = parse_iana_zone(merged_zone)
                if payload.start is not None:
                    merged_start_raw = payload.start
                elif "dateTime" in orig_start:
                    merged_start_raw = (
                        parse_rfc3339_instant(orig_start["dateTime"], "start")
                        .astimezone(zone)
                        .isoformat()
                    )
                else:
                    raise ValidationError("All-day events require explicit start and end times to convert.")

                if payload.end is not None:
                    merged_end_raw = payload.end
                elif "dateTime" in orig_end:
                    merged_end_raw = (
                        parse_rfc3339_instant(orig_end["dateTime"], "end")
                        .astimezone(zone)
                        .isoformat()
                    )
                else:
                    raise ValidationError("All-day events require explicit start and end times to convert.")

                title, start_utc, end_utc, zone_name, description = validate_event_fields(
                    title=merged_title,
                    start_raw=merged_start_raw,
                    end_raw=merged_end_raw,
                    time_zone=merged_zone,
                    description=merged_desc,
                    min_duration_minutes=self.settings.min_event_duration_minutes,
                    max_duration_hours=self.settings.max_event_duration_hours,
                    max_title_length=self.settings.max_title_length,
                    max_description_length=self.settings.max_description_length,
                )
            except ValidationError as exc:
                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=422,
                    code="INVALID_INPUT",
                    message=str(exc),
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=422, code="INVALID_INPUT", message=str(exc)
                ) from exc

            raw_events = await self._fetch_conflict_window(
                actor=actor,
                requested_start_utc=start_utc,
                requested_end_utc=end_utc,
            )
            blocking = await self._build_blocking_intervals(raw_events)
            conflicts = find_conflicts(
                start_utc, end_utc, blocking, exclude_event_id=event_id
            )
            if conflicts:
                alternatives = suggest_same_day_alternatives(
                    requested_start_utc=start_utc,
                    requested_end_utc=end_utc,
                    blocking_intervals=blocking,
                    calendar_zone=self.settings.calendar_time_zone,
                    now_utc=self.now(),
                    exclude_event_id=event_id,
                    work_start_hhmm=self.settings.working_hours_start,
                    work_end_hhmm=self.settings.working_hours_end,
                )
                conflict_detail = await self._record_conflict_outcome(
                    actor=actor,
                    op_record=op_record,
                    conflicts=conflicts,
                    alternatives=alternatives,
                    requested_start=start_utc.astimezone(zone).isoformat(),
                    requested_end=end_utc.astimezone(zone).isoformat(),
                    requested_zone=zone_name,
                    request_id=request_id,
                )
                return ServiceResult(status_code=409, body=conflict_detail.model_dump())

            existing_priv = (
                (current_raw.get("extendedProperties") or {}).get("private") or {}
            )
            google_patch_body = {
                "summary": title,
                "description": description,
                "start": {
                    "dateTime": start_utc.astimezone(zone).isoformat(),
                    "timeZone": zone_name,
                },
                "end": {
                    "dateTime": end_utc.astimezone(zone).isoformat(),
                    "timeZone": zone_name,
                },
                "extendedProperties": {
                    "private": {
                        **existing_priv,
                        "sc_op": recovery_marker,
                        "sc_actor": existing_priv.get("sc_actor", actor.sub),
                        "sc_source": "mcp" if actor.authType == "mcp" else "web",
                    }
                },
            }

            try:
                updated = await self._call_google_write(
                    actor=actor,
                    fn=lambda token: self.google_client.patch_event(
                        access_token=token,
                        calendar_id=self.settings.shared_calendar_id,
                        event_id=event_id,
                        body=google_patch_body,
                        if_match=expected_etag,
                    ),
                )
            except GoogleUpstreamError as exc:
                if exc.is_timeout:
                    op_record.status = "unresolved"
                    op_record.updated_at = self.now()
                    await self.storage.update_operation(op_record)
                    recovered = await self._reconcile_patch_timeout(
                        actor=actor,
                        op_record=op_record,
                        zone_name=zone_name,
                    )
                    if recovered is not None:
                        return recovered
                    await self.storage.mark_lock_recovery_required(
                        calendar_id=self.settings.shared_calendar_id,
                        operation_id=op_record.op_id,
                    )
                    lock_held = False
                    raise ServiceError(
                        status_code=503,
                        code="UNRESOLVED_WRITE",
                        message="Update status is uncertain after upstream timeout. Refresh before retrying.",
                    ) from exc

                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=exc.status_code,
                    code=exc.code,
                    message=str(exc),
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=exc.status_code, code=exc.code, message=str(exc)
                ) from exc

            return await self._finalize_patch_success(
                actor=actor,
                op_record=op_record,
                google_event=updated,
                zone_name=zone_name,
                existing_meta=meta,
            )
        finally:
            if lock_held:
                await self.storage.release_calendar_lock(
                    calendar_id=self.settings.shared_calendar_id,
                    operation_id=op_record.op_id,
                )

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------
    async def delete_event(
        self,
        *,
        actor: ActorContext,
        event_id: str,
        if_match: str | None,
        idempotency_key: str | None,
        request_id: str,
    ) -> ServiceResult:
        self._require_member(actor)
        idem_key = self._require_idempotency_key(idempotency_key)
        expected_etag = self._require_if_match(if_match)

        payload_hash = _canonical_hash(
            {"op": "delete", "eventId": event_id, "ifMatch": expected_etag}
        )
        op_id = _operation_id(actor.sub, "delete", idem_key)
        recovery_marker = f"sc:{op_id}"
        now = self.now()

        pending_record = OperationRecord(
            op_id=op_id,
            idempotency_key=idem_key,
            actor_sub=actor.sub,
            operation="delete",
            payload_hash=payload_hash,
            status="pending",
            provider_event_id=event_id,
            recovery_marker=recovery_marker,
            expires_at=now + timedelta(hours=24),
            created_at=now,
            updated_at=now,
        )
        op_record, created_new = await self.storage.create_or_get_pending_operation(pending_record)
        if not created_new:
            return await self._handle_existing_operation(
                actor=actor,
                op_record=op_record,
                expected_hash=payload_hash,
                request_id=request_id,
            )

        await self._acquire_lock_with_recovery(
            actor=actor,
            op_record=op_record,
            request_id=request_id,
        )

        lock_held = True
        try:
            current_raw = await self._call_google_read(
                actor=actor,
                fn=lambda token: self.google_client.get_event(
                    access_token=token,
                    calendar_id=self.settings.shared_calendar_id,
                    event_id=event_id,
                ),
            )
            if current_raw is None:
                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=404,
                    code="EVENT_NOT_FOUND",
                    message="Event not found.",
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=404, code="EVENT_NOT_FOUND", message="Event not found."
                )

            meta = await self.storage.get_event_meta(self.settings.shared_calendar_id, event_id)
            if not self._can_actor_edit(raw=current_raw, meta=meta, actor=actor):
                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=403,
                    code="FORBIDDEN_EVENT_ACCESS",
                    message="You can only delete your own events.",
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=403,
                    code="FORBIDDEN_EVENT_ACCESS",
                    message="You can only delete your own events.",
                )

            current_etag = str(current_raw.get("etag") or "")
            if current_etag != expected_etag:
                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=412,
                    code="STALE_ETAG",
                    message="Event has changed since you last loaded it. Reload and retry.",
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=412,
                    code="STALE_ETAG",
                    message="Event has changed since you last loaded it. Reload and retry.",
                )

            try:
                await self._call_google_write(
                    actor=actor,
                    fn=lambda token: self.google_client.delete_event(
                        access_token=token,
                        calendar_id=self.settings.shared_calendar_id,
                        event_id=event_id,
                        if_match=expected_etag,
                    ),
                )
            except GoogleUpstreamError as exc:
                if exc.is_timeout:
                    op_record.status = "unresolved"
                    op_record.updated_at = self.now()
                    await self.storage.update_operation(op_record)
                    recovered = await self._reconcile_delete_timeout(
                        actor=actor,
                        op_record=op_record,
                        existing_meta=meta,
                    )
                    if recovered is not None:
                        return recovered
                    await self.storage.mark_lock_recovery_required(
                        calendar_id=self.settings.shared_calendar_id,
                        operation_id=op_record.op_id,
                    )
                    lock_held = False
                    raise ServiceError(
                        status_code=503,
                        code="UNRESOLVED_WRITE",
                        message="Delete status is uncertain after upstream timeout. Refresh before retrying.",
                    ) from exc

                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=exc.status_code,
                    code=exc.code,
                    message=str(exc),
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=exc.status_code, code=exc.code, message=str(exc)
                ) from exc

            return await self._finalize_delete_success(
                actor=actor,
                op_record=op_record,
                event_id=event_id,
                existing_meta=meta,
            )
        finally:
            if lock_held:
                await self.storage.release_calendar_lock(
                    calendar_id=self.settings.shared_calendar_id,
                    operation_id=op_record.op_id,
                )

    # ------------------------------------------------------------------
    # Helpers: auth, Google token refresh, attribution, lock recovery
    # ------------------------------------------------------------------
    def _require_member(self, actor: ActorContext) -> None:
        if actor.role != "member":
            raise ServiceError(
                status_code=403,
                code="READONLY_ACTOR",
                message="Read-only accounts cannot modify calendar events.",
            )

    def _require_idempotency_key(self, key: str | None) -> str:
        clean = (key or "").strip()
        if not clean:
            raise ServiceError(
                status_code=422,
                code="MISSING_IDEMPOTENCY_KEY",
                message="Idempotency-Key header is required for write operations.",
            )
        if len(clean) > 128:
            raise ServiceError(
                status_code=422,
                code="INVALID_IDEMPOTENCY_KEY",
                message="Idempotency-Key must be at most 128 characters.",
            )
        return clean

    def _require_if_match(self, etag: str | None) -> str:
        clean = (etag or "").strip()
        if not clean:
            raise ServiceError(
                status_code=422,
                code="MISSING_IF_MATCH",
                message="If-Match header with the current event ETag is required.",
            )
        return clean

    async def _call_google_read(self, *, actor: ActorContext, fn: Callable[[str], Any]) -> Any:
        token = await get_valid_google_access_token(
            user_sub=actor.sub,
            settings=self.settings,
            storage=self.storage,
            google_client=self.google_client,
            now=self.now(),
        )
        try:
            return await fn(token)
        except GoogleUpstreamError as exc:
            if exc.status_code == 401:
                refreshed = await get_valid_google_access_token(
                    user_sub=actor.sub,
                    settings=self.settings,
                    storage=self.storage,
                    google_client=self.google_client,
                    now=self.now(),
                    force_refresh=True,
                )
                try:
                    return await fn(refreshed)
                except GoogleUpstreamError as retry_exc:
                    raise ServiceError(
                        status_code=retry_exc.status_code,
                        code=retry_exc.code,
                        message=str(retry_exc),
                    ) from retry_exc
            raise ServiceError(
                status_code=exc.status_code,
                code=exc.code,
                message=str(exc),
            ) from exc

    async def _call_google_write(self, *, actor: ActorContext, fn: Callable[[str], Any]) -> Any:
        token = await get_valid_google_access_token(
            user_sub=actor.sub,
            settings=self.settings,
            storage=self.storage,
            google_client=self.google_client,
            now=self.now(),
        )
        try:
            return await fn(token)
        except GoogleUpstreamError as exc:
            if exc.status_code == 401:
                # Refresh expired access token once before attempting the mutation
                refreshed = await get_valid_google_access_token(
                    user_sub=actor.sub,
                    settings=self.settings,
                    storage=self.storage,
                    google_client=self.google_client,
                    now=self.now(),
                    force_refresh=True,
                )
                return await fn(refreshed)
            raise

    async def _fetch_conflict_window(
        self,
        *,
        actor: ActorContext,
        requested_start_utc: datetime,
        requested_end_utc: datetime,
    ) -> list[dict[str, Any]]:
        win_start, win_end = business_window_for_instant(
            requested_start_utc,
            self.settings.calendar_time_zone,
            self.settings.working_hours_start,
            self.settings.working_hours_end,
        )
        fetch_min = min(requested_start_utc, win_start) - timedelta(hours=1)
        fetch_max = max(requested_end_utc, win_end) + timedelta(hours=1)
        return await self._call_google_read(
            actor=actor,
            fn=lambda token: self.google_client.list_events(
                access_token=token,
                calendar_id=self.settings.shared_calendar_id,
                time_min=fetch_min.isoformat(),
                time_max=fetch_max.isoformat(),
                single_events=True,
            ),
        )

    async def _build_blocking_intervals(
        self, raw_events: list[dict[str, Any]]
    ) -> list[TimeInterval]:
        lookup_ids = []
        for raw in raw_events:
            eid = str(raw.get("id") or "")
            if eid:
                lookup_ids.append(eid)
            rec_id = str(raw.get("recurringEventId") or "")
            if rec_id and rec_id not in lookup_ids:
                lookup_ids.append(rec_id)
        meta_map = await self.storage.list_event_meta(
            self.settings.shared_calendar_id, lookup_ids
        )
        intervals: list[TimeInterval] = []
        for raw in raw_events:
            eid = str(raw.get("id") or "")
            rec_id = str(raw.get("recurringEventId") or "")
            meta = meta_map.get(eid) or (meta_map.get(rec_id) if rec_id else None)
            owner_label = self._resolve_owner_label(raw=raw, meta=meta)
            interval = google_event_to_interval(
                raw, self.settings.calendar_time_zone, owner_label=owner_label
            )
            if interval is not None:
                intervals.append(interval)
        return intervals

    def _resolve_owner_label(
        self, *, raw: dict[str, Any], meta: EventMetaRecord | None
    ) -> str:
        # 1. Firestore creator metadata first
        if meta is not None and meta.creator_label:
            return meta.creator_label

        # 2. Trustworthy Google creator information where available
        creator_email = str((raw.get("creator") or {}).get("email") or "").strip().lower()
        labels = self.settings.parsed_user_labels()
        if creator_email and creator_email in labels:
            return labels[creator_email]
        allowed = self.settings.parsed_allowed_emails()
        if creator_email and creator_email in allowed:
            creator_name = str((raw.get("creator") or {}).get("displayName") or "").strip()
            return creator_name or creator_email

        # 3. Ambiguous / third-party events
        return "External / unknown"

    def _can_actor_edit(
        self,
        *,
        raw: dict[str, Any],
        meta: EventMetaRecord | None,
        actor: ActorContext,
    ) -> bool:
        if actor.role != "member":
            return False
        if meta is not None:
            return meta.creator_sub == actor.sub
        creator_email = str((raw.get("creator") or {}).get("email") or "").strip().lower()
        return bool(creator_email and creator_email == actor.email.strip().lower())

    def _normalize_event(
        self,
        *,
        raw: dict[str, Any],
        meta: EventMetaRecord | None,
        actor: ActorContext,
        display_zone: str,
    ) -> NormalizedEvent | None:
        start_obj = raw.get("start") or {}
        end_obj = raw.get("end") or {}
        event_id = str(raw.get("id") or "")
        etag = str(raw.get("etag") or "")
        title = str(raw.get("summary") or "(No title)")
        description = str(raw.get("description") or "")
        owner_label = self._resolve_owner_label(raw=raw, meta=meta)
        source: Literal["web", "mcp", "google", "unknown"] = (
            meta.source if meta is not None else ("google" if owner_label != "External / unknown" else "unknown")
        )
        can_edit = self._can_actor_edit(raw=raw, meta=meta, actor=actor)
        zone = ZoneInfo(display_zone)

        if "dateTime" in start_obj and "dateTime" in end_obj:
            start_utc = parse_rfc3339_instant(start_obj["dateTime"], "start.dateTime")
            end_utc = parse_rfc3339_instant(end_obj["dateTime"], "end.dateTime")
            return NormalizedEvent(
                id=event_id,
                title=title,
                start=start_utc.astimezone(zone).isoformat(),
                end=end_utc.astimezone(zone).isoformat(),
                timeZone=display_zone,
                description=description,
                ownerLabel=owner_label,
                source=source,
                etag=etag,
                allDay=False,
                canEdit=can_edit,
            )
        if "date" in start_obj and "date" in end_obj:
            return NormalizedEvent(
                id=event_id,
                title=title,
                start=str(start_obj["date"]),
                end=str(end_obj["date"]),
                timeZone=self.settings.calendar_time_zone,
                description=description,
                ownerLabel=owner_label,
                source=source,
                etag=etag,
                allDay=True,
                canEdit=can_edit,
            )
        return None

    async def _handle_existing_operation(
        self,
        *,
        actor: ActorContext,
        op_record: OperationRecord,
        expected_hash: str,
        request_id: str,
    ) -> ServiceResult:
        if op_record.payload_hash != expected_hash:
            raise ServiceError(
                status_code=409,
                code="IDEMPOTENCY_KEY_MISMATCH",
                message="Idempotency-Key was already used with a different request payload.",
            )
        if op_record.status == "completed":
            return ServiceResult(
                status_code=op_record.http_status or 200,
                body=op_record.response_body,
            )
        if op_record.status == "failed":
            status = op_record.http_status or 409
            body = op_record.response_body or {
                "code": "OPERATION_FAILED",
                "message": "Previous attempt failed.",
                "requestId": request_id,
            }
            if status == 409 and body.get("code") == "SCHEDULE_CONFLICT":
                return ServiceResult(status_code=409, body=body)
            raise ServiceError(
                status_code=status,
                code=str(body.get("code") or "OPERATION_FAILED"),
                message=str(body.get("message") or "Operation failed."),
                body=body,
            )
        if op_record.status == "unresolved":
            recovered = await self._reconcile_unresolved_operation(
                actor=actor,
                op_record=op_record,
                request_id=request_id,
            )
            if recovered is not None:
                return recovered
            raise ServiceError(
                status_code=503,
                code="UNRESOLVED_WRITE",
                message="Previous write outcome is still unresolved. Refresh and inspect the calendar first.",
            )
        raise ServiceError(
            status_code=409,
            code="OPERATION_IN_PROGRESS",
            message="An identical operation is currently in progress.",
        )

    async def _acquire_lock_with_recovery(
        self,
        *,
        actor: ActorContext,
        op_record: OperationRecord,
        request_id: str,
    ) -> None:
        try:
            await self.storage.acquire_calendar_lock(
                calendar_id=self.settings.shared_calendar_id,
                operation_id=op_record.op_id,
                actor_sub=actor.sub,
                now=self.now(),
                ttl_seconds=self.settings.lock_ttl_seconds,
                pending_event_id=op_record.provider_event_id,
                pending_operation=op_record.operation,
                recovery_marker=op_record.recovery_marker,
            )
        except CalendarBusyError as exc:
            await self._finalize_failed_operation(
                op_record=op_record,
                status_code=409,
                code="CALENDAR_BUSY",
                message="Another booking update is currently in progress. Please retry with a fresh key.",
                request_id=request_id,
            )
            raise ServiceError(
                status_code=409,
                code="CALENDAR_BUSY",
                message="Another booking update is currently in progress. Please retry.",
            ) from exc
        except LockRecoveryRequiredError as exc:
            unlocked = await self._attempt_stale_lock_recovery(
                actor=actor, lock=exc.lock, request_id=request_id
            )
            if not unlocked:
                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=503,
                    code="UNRESOLVED_WRITE",
                    message="Shared calendar lock requires operator recovery after an earlier incomplete write.",
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=503,
                    code="UNRESOLVED_WRITE",
                    message="Shared calendar lock requires recovery after an earlier incomplete write.",
                ) from exc
            try:
                await self.storage.acquire_calendar_lock(
                    calendar_id=self.settings.shared_calendar_id,
                    operation_id=op_record.op_id,
                    actor_sub=actor.sub,
                    now=self.now(),
                    ttl_seconds=self.settings.lock_ttl_seconds,
                    pending_event_id=op_record.provider_event_id,
                    pending_operation=op_record.operation,
                    recovery_marker=op_record.recovery_marker,
                )
            except (CalendarBusyError, LockRecoveryRequiredError) as retry_exc:
                await self._finalize_failed_operation(
                    op_record=op_record,
                    status_code=409,
                    code="CALENDAR_BUSY",
                    message="Calendar lock could not be acquired after recovery.",
                    request_id=request_id,
                )
                raise ServiceError(
                    status_code=409,
                    code="CALENDAR_BUSY",
                    message="Calendar lock could not be acquired. Please retry.",
                ) from retry_exc

    async def _attempt_stale_lock_recovery(
        self,
        *,
        actor: ActorContext,
        lock: CalendarLockRecord,
        request_id: str,
    ) -> bool:
        """Bounded recovery for a stale/expired calendar lock (never blindly overwrite)."""
        pending_op = await self.storage.get_operation(lock.owner_operation_id)
        if pending_op is None:
            return False
        if pending_op.status in ("completed", "failed"):
            return await self.storage.unlock_recovered_lock(
                calendar_id=lock.calendar_id,
                expected_operation_id=lock.owner_operation_id,
            )
        recovered = await self._reconcile_unresolved_operation(
            actor=actor, op_record=pending_op, request_id=request_id
        )
        if recovered is not None:
            return await self.storage.unlock_recovered_lock(
                calendar_id=lock.calendar_id,
                expected_operation_id=lock.owner_operation_id,
            )
        return False

    async def _reconcile_unresolved_operation(
        self,
        *,
        actor: ActorContext,
        op_record: OperationRecord,
        request_id: str,
    ) -> ServiceResult | None:
        if op_record.operation == "create":
            return await self._reconcile_create_timeout(
                actor=actor,
                op_record=op_record,
                zone_name=str(
                    op_record.intended_summary.get("timeZone")
                    or self.settings.calendar_time_zone
                ),
                request_id=request_id,
            )
        if op_record.operation == "patch":
            return await self._reconcile_patch_timeout(
                actor=actor,
                op_record=op_record,
                zone_name=str(
                    op_record.intended_summary.get("timeZone")
                    or self.settings.calendar_time_zone
                ),
            )
        if op_record.operation == "delete":
            meta = await self.storage.get_event_meta(
                self.settings.shared_calendar_id, op_record.provider_event_id
            )
            return await self._reconcile_delete_timeout(
                actor=actor,
                op_record=op_record,
                existing_meta=meta,
            )
        return None

    async def _reconcile_create_timeout(
        self,
        *,
        actor: ActorContext,
        op_record: OperationRecord,
        zone_name: str,
        request_id: str,
    ) -> ServiceResult | None:
        try:
            existing = await self._call_google_read(
                actor=actor,
                fn=lambda token: self.google_client.get_event(
                    access_token=token,
                    calendar_id=self.settings.shared_calendar_id,
                    event_id=op_record.provider_event_id,
                ),
            )
        except ServiceError:
            return None

        if existing is None:
            # Confirmed not created in Google
            await self._finalize_failed_operation(
                op_record=op_record,
                status_code=503,
                code="GOOGLE_TIMEOUT",
                message="Create timed out and event was not created in Google Calendar.",
                request_id=request_id,
            )
            return None

        priv = (existing.get("extendedProperties") or {}).get("private") or {}
        if priv.get("sc_op") != op_record.recovery_marker:
            return None

        return await self._finalize_create_success(
            actor=actor,
            op_record=op_record,
            google_event=existing,
            zone_name=zone_name,
        )

    async def _reconcile_patch_timeout(
        self,
        *,
        actor: ActorContext,
        op_record: OperationRecord,
        zone_name: str,
    ) -> ServiceResult | None:
        try:
            existing = await self._call_google_read(
                actor=actor,
                fn=lambda token: self.google_client.get_event(
                    access_token=token,
                    calendar_id=self.settings.shared_calendar_id,
                    event_id=op_record.provider_event_id,
                ),
            )
        except ServiceError:
            return None

        if existing is None:
            return None
        priv = (existing.get("extendedProperties") or {}).get("private") or {}
        if priv.get("sc_op") != op_record.recovery_marker:
            return None

        meta = await self.storage.get_event_meta(
            self.settings.shared_calendar_id, op_record.provider_event_id
        )
        return await self._finalize_patch_success(
            actor=actor,
            op_record=op_record,
            google_event=existing,
            zone_name=zone_name,
            existing_meta=meta,
        )

    async def _reconcile_delete_timeout(
        self,
        *,
        actor: ActorContext,
        op_record: OperationRecord,
        existing_meta: EventMetaRecord | None,
    ) -> ServiceResult | None:
        try:
            existing = await self._call_google_read(
                actor=actor,
                fn=lambda token: self.google_client.get_event(
                    access_token=token,
                    calendar_id=self.settings.shared_calendar_id,
                    event_id=op_record.provider_event_id,
                ),
            )
        except ServiceError:
            return None

        if existing is not None:
            return None
        return await self._finalize_delete_success(
            actor=actor,
            op_record=op_record,
            event_id=op_record.provider_event_id,
            existing_meta=existing_meta,
        )

    async def _finalize_create_success(
        self,
        *,
        actor: ActorContext,
        op_record: OperationRecord,
        google_event: dict[str, Any],
        zone_name: str,
    ) -> ServiceResult:
        now = self.now()
        event_id = str(google_event["id"])
        meta = EventMetaRecord(
            calendar_id=self.settings.shared_calendar_id,
            event_id=event_id,
            creator_sub=actor.sub,
            creator_label=actor.displayName,
            source="mcp" if actor.authType == "mcp" else "web",
            google_etag=str(google_event.get("etag") or ""),
            created_at=now,
            updated_at=now,
        )
        await self.storage.upsert_event_meta(meta)
        normalized = self._normalize_event(
            raw=google_event, meta=meta, actor=actor, display_zone=zone_name
        )
        assert normalized is not None
        body = normalized.model_dump()
        op_record.status = "completed"
        op_record.http_status = 201
        op_record.response_body = body
        op_record.provider_event_id = event_id
        op_record.updated_at = now
        await self.storage.update_operation(op_record)
        return ServiceResult(status_code=201, body=body)

    async def _finalize_patch_success(
        self,
        *,
        actor: ActorContext,
        op_record: OperationRecord,
        google_event: dict[str, Any],
        zone_name: str,
        existing_meta: EventMetaRecord | None,
    ) -> ServiceResult:
        now = self.now()
        event_id = str(google_event["id"])
        meta = EventMetaRecord(
            calendar_id=self.settings.shared_calendar_id,
            event_id=event_id,
            creator_sub=existing_meta.creator_sub if existing_meta else actor.sub,
            creator_label=existing_meta.creator_label if existing_meta else actor.displayName,
            source="mcp" if actor.authType == "mcp" else "web",
            google_etag=str(google_event.get("etag") or ""),
            created_at=existing_meta.created_at if existing_meta else now,
            updated_at=now,
        )
        await self.storage.upsert_event_meta(meta)
        normalized = self._normalize_event(
            raw=google_event, meta=meta, actor=actor, display_zone=zone_name
        )
        assert normalized is not None
        body = normalized.model_dump()
        op_record.status = "completed"
        op_record.http_status = 200
        op_record.response_body = body
        op_record.updated_at = now
        await self.storage.update_operation(op_record)
        return ServiceResult(status_code=200, body=body)

    async def _finalize_delete_success(
        self,
        *,
        actor: ActorContext,
        op_record: OperationRecord,
        event_id: str,
        existing_meta: EventMetaRecord | None,
    ) -> ServiceResult:
        now = self.now()
        if existing_meta is not None:
            existing_meta.deleted_at = now
            existing_meta.updated_at = now
            await self.storage.upsert_event_meta(existing_meta)
        op_record.status = "completed"
        op_record.http_status = 204
        op_record.response_body = None
        op_record.updated_at = now
        await self.storage.update_operation(op_record)
        return ServiceResult(status_code=204, body=None)

    async def _finalize_failed_operation(
        self,
        *,
        op_record: OperationRecord,
        status_code: int,
        code: str,
        message: str,
        request_id: str,
    ) -> None:
        now = self.now()
        op_record.status = "failed"
        op_record.http_status = status_code
        op_record.response_body = {
            "code": code,
            "message": message,
            "requestId": request_id,
        }
        op_record.updated_at = now
        await self.storage.update_operation(op_record)

    async def _record_conflict_outcome(
        self,
        *,
        actor: ActorContext,
        op_record: OperationRecord,
        conflicts: list[TimeInterval],
        alternatives: list[Any],
        requested_start: str,
        requested_end: str,
        requested_zone: str,
        request_id: str,
    ) -> ScheduleConflictDetail:
        cal_zone = ZoneInfo(self.settings.calendar_time_zone)
        conflict_entries = [
            ConflictEntry(
                eventId=c.event_id,
                ownerLabel=c.owner_label,
                start=c.start.astimezone(cal_zone).isoformat(),
                end=c.end.astimezone(cal_zone).isoformat(),
            )
            for c in conflicts
        ]
        alt_entries = [
            AlternativeSlot(**alt.to_iso_dict()) for alt in alternatives
        ]
        first = conflict_entries[0]
        msg = (
            f"Requested interval overlaps with {first.ownerLabel}'s booking "
            f"({first.start} to {first.end})."
        )
        detail = ScheduleConflictDetail(
            message=msg,
            conflicts=conflict_entries,
            alternatives=alt_entries,
            requestedInterval=RequestedInterval(
                start=requested_start,
                end=requested_end,
                timeZone=requested_zone,
            ),
            requestId=request_id,
        )

        now = self.now()
        await self.storage.log_conflict(
            ConflictLogRecord(
                request_id=request_id,
                actor_sub=actor.sub,
                actor_label=actor.displayName,
                attempted_start=requested_start,
                attempted_end=requested_end,
                conflicting_ids=[c.event_id for c in conflicts],
                outcome="409_SCHEDULE_CONFLICT",
                alternatives=[a.model_dump() for a in alt_entries],
                created_at=now,
            )
        )
        op_record.status = "failed"
        op_record.http_status = 409
        op_record.response_body = detail.model_dump()
        op_record.updated_at = now
        await self.storage.update_operation(op_record)
        return detail


def _canonical_hash(data: dict[str, Any]) -> str:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _operation_id(actor_sub: str, operation: str, idempotency_key: str) -> str:
    digest = hashlib.sha256(
        f"{actor_sub}:{operation}:{idempotency_key}".encode("utf-8")
    ).hexdigest()
    return f"{operation}_{digest[:32]}"
