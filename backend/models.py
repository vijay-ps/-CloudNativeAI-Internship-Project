from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class EventCreateRequest(BaseModel):
    """Payload to create a new event on the shared calendar."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "title": "Design Sync",
                "start": "2026-12-04T14:00:00+05:30",
                "end": "2026-12-04T15:00:00+05:30",
                "timeZone": "Asia/Kolkata",
                "description": "Review API contracts and conflict UX",
            }
        }
    )

    title: str = Field(..., min_length=1, max_length=200)
    start: str = Field(..., description="RFC3339 instant with explicit offset")
    end: str = Field(..., description="RFC3339 instant with explicit offset")
    timeZone: str = Field(default="Asia/Kolkata", description="IANA timezone name")
    description: str = Field(default="", max_length=2000)


class EventUpdateRequest(BaseModel):
    """Partial update payload for an existing event."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "start": "2026-12-04T15:30:00+05:30",
                "end": "2026-12-04T16:30:00+05:30",
                "timeZone": "Asia/Kolkata",
            }
        }
    )

    title: str | None = Field(default=None, min_length=1, max_length=200)
    start: str | None = Field(default=None, description="RFC3339 instant with explicit offset")
    end: str | None = Field(default=None, description="RFC3339 instant with explicit offset")
    timeZone: str | None = Field(default=None, description="IANA timezone name")
    description: str | None = Field(default=None, max_length=2000)


class NormalizedEvent(BaseModel):
    """Canonical event representation returned to both web UI and MCP clients."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "id": "sc_evt_01j9x7m2k3p4q5r6s7t8u9v0",
                "title": "Design Sync",
                "start": "2026-12-04T14:00:00+05:30",
                "end": "2026-12-04T15:00:00+05:30",
                "timeZone": "Asia/Kolkata",
                "description": "Review API contracts and conflict UX",
                "ownerLabel": "User A",
                "source": "web",
                "etag": '"etag-42"',
                "allDay": False,
                "canEdit": True,
            }
        }
    )

    id: str
    title: str
    start: str
    end: str
    timeZone: str
    description: str = ""
    ownerLabel: str
    source: Literal["web", "mcp", "google", "unknown"] = "google"
    etag: str
    allDay: bool = False
    canEdit: bool = False


class EventsListResponse(BaseModel):
    """Response for GET /events."""

    events: list[NormalizedEvent]
    calendarId: str
    calendarName: str
    calendarZone: str
    displayZone: str
    fetchedAt: str


class ConflictEntry(BaseModel):
    """A single existing event that overlaps the requested interval."""

    eventId: str
    ownerLabel: str
    start: str
    end: str


class AlternativeSlot(BaseModel):
    """An unreserved same-day alternative time slot."""

    start: str
    end: str
    timeZone: str


class RequestedInterval(BaseModel):
    """The normalized interval requested by the caller."""

    start: str
    end: str
    timeZone: str


class ScheduleConflictDetail(BaseModel):
    """Structured 409 SCHEDULE_CONFLICT payload."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "code": "SCHEDULE_CONFLICT",
                "message": "Requested interval overlaps with User A's booking (14:30-15:30 Asia/Kolkata).",
                "conflicts": [
                    {
                        "eventId": "evt_user_a_1",
                        "ownerLabel": "User A",
                        "start": "2026-12-04T14:30:00+05:30",
                        "end": "2026-12-04T15:30:00+05:30",
                    }
                ],
                "alternatives": [
                    {
                        "start": "2026-12-04T13:30:00+05:30",
                        "end": "2026-12-04T14:30:00+05:30",
                        "timeZone": "Asia/Kolkata",
                    },
                    {
                        "start": "2026-12-04T15:30:00+05:30",
                        "end": "2026-12-04T16:30:00+05:30",
                        "timeZone": "Asia/Kolkata",
                    },
                ],
                "requestedInterval": {
                    "start": "2026-12-04T14:00:00+05:30",
                    "end": "2026-12-04T15:00:00+05:30",
                    "timeZone": "Asia/Kolkata",
                },
                "requestId": "req_01J...",
            }
        }
    )

    code: Literal["SCHEDULE_CONFLICT"] = "SCHEDULE_CONFLICT"
    message: str
    conflicts: list[ConflictEntry]
    alternatives: list[AlternativeSlot]
    requestedInterval: RequestedInterval
    requestId: str


class ErrorResponse(BaseModel):
    """Standard non-conflict structured error payload."""

    code: str
    message: str
    requestId: str
    details: dict[str, Any] | None = None


class MeResponse(BaseModel):
    """Current authenticated actor and shared calendar context."""

    sub: str
    email: str
    displayName: str
    role: Literal["member", "readonly"]
    calendarId: str
    calendarName: str
    calendarZone: str
    currentLocalDateTime: str
    needsRelink: bool = False


class HealthResponse(BaseModel):
    """Lightweight liveness response."""

    status: Literal["ok"] = "ok"
    timestamp: str
    storageBackend: str


class DeepHealthResponse(BaseModel):
    """Authenticated readiness probe verifying Firestore & Google Calendar."""

    status: Literal["ok", "degraded"]
    firestoreOk: bool
    googleCalendarOk: bool
    calendarId: str
    timestamp: str
    detail: str | None = None


class ActorContext(BaseModel):
    """Authenticated identity attached to request handlers."""

    sub: str
    email: str
    displayName: str
    role: Literal["member", "readonly"]
    authType: Literal["session", "mcp"]
    scope: Literal["web", "mcp", "readonly"]
    needsRelink: bool = False
    issuedAt: datetime | None = None
