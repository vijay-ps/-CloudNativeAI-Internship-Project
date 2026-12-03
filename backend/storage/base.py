from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol


@dataclass
class UserRecord:
    sub: str
    email: str
    display_name: str
    role: Literal["member", "readonly"]
    encrypted_refresh_token: str = ""
    encrypted_access_token: str = ""
    access_token_expires_at: datetime | None = None
    needs_relink: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass
class SessionRecord:
    token_hash: str
    user_sub: str
    scope: Literal["web", "readonly"]
    expires_at: datetime
    created_at: datetime


@dataclass
class McpKeyRecord:
    key_hash: str
    user_sub: str
    label: str
    scope: Literal["mcp", "readonly"]
    expires_at: datetime
    revoked: bool = False
    created_at: datetime | None = None


@dataclass
class OAuthStateRecord:
    state: str
    nonce: str
    code_verifier: str
    redirect_to: str
    expires_at: datetime


@dataclass
class EventMetaRecord:
    calendar_id: str
    event_id: str
    creator_sub: str
    creator_label: str
    source: Literal["web", "mcp", "google", "unknown"]
    google_etag: str
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None


@dataclass
class OperationRecord:
    op_id: str
    idempotency_key: str
    actor_sub: str
    operation: Literal["create", "patch", "delete"]
    payload_hash: str
    status: Literal["pending", "completed", "failed", "unresolved"]
    http_status: int | None = None
    response_body: dict[str, Any] | None = None
    provider_event_id: str = ""
    recovery_marker: str = ""
    intended_summary: dict[str, Any] = field(default_factory=dict)
    expires_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass
class ConflictLogRecord:
    request_id: str
    actor_sub: str
    actor_label: str
    attempted_start: str
    attempted_end: str
    conflicting_ids: list[str]
    outcome: str
    alternatives: list[dict[str, str]]
    created_at: datetime


@dataclass
class CalendarLockRecord:
    calendar_id: str
    owner_operation_id: str
    actor_sub: str
    acquired_at: datetime
    expires_at: datetime
    recovery_state: Literal["active", "recovery_required", "unlocked"] = "active"
    pending_event_id: str = ""
    pending_operation: str = ""
    recovery_marker: str = ""


class CalendarBusyError(Exception):
    """Raised when the shared calendar lock is actively held by another operation."""

    def __init__(self, message: str = "Calendar is busy with another write operation.") -> None:
        super().__init__(message)


class LockRecoveryRequiredError(Exception):
    """Raised when a stale lock requires upstream verification before unlocking."""

    def __init__(self, lock: CalendarLockRecord) -> None:
        super().__init__("Previous calendar write left a stale lock requiring recovery.")
        self.lock = lock


class StorageBackend(Protocol):
    """Abstract storage interface implemented by InMemoryStorage and FirestoreStorage."""

    async def ping(self) -> bool: ...

    # Users
    async def get_user(self, sub: str) -> UserRecord | None: ...
    async def get_user_by_email(self, email: str) -> UserRecord | None: ...
    async def upsert_user(self, user: UserRecord) -> None: ...

    # Sessions
    async def create_session(self, session: SessionRecord) -> None: ...
    async def get_session(self, token_hash: str) -> SessionRecord | None: ...
    async def delete_session(self, token_hash: str) -> None: ...

    # MCP keys
    async def create_mcp_key(self, record: McpKeyRecord) -> None: ...
    async def get_mcp_key(self, key_hash: str) -> McpKeyRecord | None: ...

    # OAuth state
    async def save_oauth_state(self, state: OAuthStateRecord) -> None: ...
    async def consume_oauth_state(self, state: str, now: datetime) -> OAuthStateRecord | None: ...

    # Event metadata
    async def get_event_meta(self, calendar_id: str, event_id: str) -> EventMetaRecord | None: ...
    async def list_event_meta(self, calendar_id: str, event_ids: list[str]) -> dict[str, EventMetaRecord]: ...
    async def upsert_event_meta(self, meta: EventMetaRecord) -> None: ...

    # Operations / Idempotency
    async def get_operation(self, op_id: str) -> OperationRecord | None: ...
    async def create_or_get_pending_operation(
        self, record: OperationRecord
    ) -> tuple[OperationRecord, bool]:
        """Atomically create a pending operation or return existing record.

        Returns (record, created_new).
        """
        ...

    async def update_operation(self, record: OperationRecord) -> None: ...

    # Conflict logs
    async def log_conflict(self, record: ConflictLogRecord) -> None: ...

    # Calendar locks (transactional)
    async def acquire_calendar_lock(
        self,
        *,
        calendar_id: str,
        operation_id: str,
        actor_sub: str,
        now: datetime,
        ttl_seconds: int,
        pending_event_id: str = "",
        pending_operation: str = "",
        recovery_marker: str = "",
    ) -> CalendarLockRecord: ...

    async def get_calendar_lock(self, calendar_id: str) -> CalendarLockRecord | None: ...

    async def release_calendar_lock(
        self,
        *,
        calendar_id: str,
        operation_id: str,
    ) -> bool: ...

    async def mark_lock_recovery_required(
        self,
        *,
        calendar_id: str,
        operation_id: str,
    ) -> CalendarLockRecord | None: ...

    async def unlock_recovered_lock(
        self,
        *,
        calendar_id: str,
        expected_operation_id: str,
    ) -> bool: ...
