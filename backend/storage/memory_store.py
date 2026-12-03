from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta

from backend.storage.base import (
    CalendarBusyError,
    CalendarLockRecord,
    ConflictLogRecord,
    EventMetaRecord,
    LockRecoveryRequiredError,
    McpKeyRecord,
    OAuthStateRecord,
    OperationRecord,
    SessionRecord,
    UserRecord,
)


class InMemoryStorage:
    """Async-safe in-memory storage backend for unit and integration tests."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.users: dict[str, UserRecord] = {}
        self.sessions: dict[str, SessionRecord] = {}
        self.mcp_keys: dict[str, McpKeyRecord] = {}
        self.oauth_states: dict[str, OAuthStateRecord] = {}
        self.event_meta: dict[str, EventMetaRecord] = {}
        self.operations: dict[str, OperationRecord] = {}
        self.conflicts: list[ConflictLogRecord] = []
        self.calendar_locks: dict[str, CalendarLockRecord] = {}

    async def ping(self) -> bool:
        return True

    async def get_user(self, sub: str) -> UserRecord | None:
        async with self._lock:
            u = self.users.get(sub)
            return deepcopy(u) if u else None

    async def get_user_by_email(self, email: str) -> UserRecord | None:
        target = email.strip().lower()
        async with self._lock:
            for user in self.users.values():
                if user.email.strip().lower() == target:
                    return deepcopy(user)
            return None

    async def upsert_user(self, user: UserRecord) -> None:
        async with self._lock:
            self.users[user.sub] = deepcopy(user)

    async def create_session(self, session: SessionRecord) -> None:
        async with self._lock:
            self.sessions[session.token_hash] = deepcopy(session)

    async def get_session(self, token_hash: str) -> SessionRecord | None:
        async with self._lock:
            s = self.sessions.get(token_hash)
            return deepcopy(s) if s else None

    async def delete_session(self, token_hash: str) -> None:
        async with self._lock:
            self.sessions.pop(token_hash, None)

    async def create_mcp_key(self, record: McpKeyRecord) -> None:
        async with self._lock:
            self.mcp_keys[record.key_hash] = deepcopy(record)

    async def get_mcp_key(self, key_hash: str) -> McpKeyRecord | None:
        async with self._lock:
            rec = self.mcp_keys.get(key_hash)
            return deepcopy(rec) if rec else None

    async def save_oauth_state(self, state: OAuthStateRecord) -> None:
        async with self._lock:
            self.oauth_states[state.state] = deepcopy(state)

    async def consume_oauth_state(self, state: str, now: datetime) -> OAuthStateRecord | None:
        async with self._lock:
            rec = self.oauth_states.pop(state, None)
            if rec is None or rec.expires_at <= now:
                return None
            return deepcopy(rec)

    @staticmethod
    def _meta_key(calendar_id: str, event_id: str) -> str:
        return f"{calendar_id}__{event_id}"

    async def get_event_meta(self, calendar_id: str, event_id: str) -> EventMetaRecord | None:
        async with self._lock:
            rec = self.event_meta.get(self._meta_key(calendar_id, event_id))
            return deepcopy(rec) if rec else None

    async def list_event_meta(
        self, calendar_id: str, event_ids: list[str]
    ) -> dict[str, EventMetaRecord]:
        async with self._lock:
            out: dict[str, EventMetaRecord] = {}
            for eid in event_ids:
                rec = self.event_meta.get(self._meta_key(calendar_id, eid))
                if rec is not None:
                    out[eid] = deepcopy(rec)
            return out

    async def upsert_event_meta(self, meta: EventMetaRecord) -> None:
        async with self._lock:
            self.event_meta[self._meta_key(meta.calendar_id, meta.event_id)] = deepcopy(meta)

    async def get_operation(self, op_id: str) -> OperationRecord | None:
        async with self._lock:
            rec = self.operations.get(op_id)
            return deepcopy(rec) if rec else None

    async def create_or_get_pending_operation(
        self, record: OperationRecord
    ) -> tuple[OperationRecord, bool]:
        async with self._lock:
            existing = self.operations.get(record.op_id)
            if existing is not None:
                return deepcopy(existing), False
            self.operations[record.op_id] = deepcopy(record)
            return deepcopy(record), True

    async def update_operation(self, record: OperationRecord) -> None:
        async with self._lock:
            self.operations[record.op_id] = deepcopy(record)

    async def log_conflict(self, record: ConflictLogRecord) -> None:
        async with self._lock:
            self.conflicts.append(deepcopy(record))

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
    ) -> CalendarLockRecord:
        async with self._lock:
            existing = self.calendar_locks.get(calendar_id)
            if existing is not None and existing.recovery_state != "unlocked":
                if existing.recovery_state == "recovery_required":
                    raise LockRecoveryRequiredError(deepcopy(existing))
                if now < existing.expires_at:
                    raise CalendarBusyError()
                # Lock expired without clean release: transition to recovery_required
                existing.recovery_state = "recovery_required"
                raise LockRecoveryRequiredError(deepcopy(existing))

            lock = CalendarLockRecord(
                calendar_id=calendar_id,
                owner_operation_id=operation_id,
                actor_sub=actor_sub,
                acquired_at=now,
                expires_at=now + timedelta(seconds=ttl_seconds),
                recovery_state="active",
                pending_event_id=pending_event_id,
                pending_operation=pending_operation,
                recovery_marker=recovery_marker,
            )
            self.calendar_locks[calendar_id] = deepcopy(lock)
            return deepcopy(lock)

    async def get_calendar_lock(self, calendar_id: str) -> CalendarLockRecord | None:
        async with self._lock:
            rec = self.calendar_locks.get(calendar_id)
            return deepcopy(rec) if rec else None

    async def release_calendar_lock(
        self,
        *,
        calendar_id: str,
        operation_id: str,
    ) -> bool:
        async with self._lock:
            existing = self.calendar_locks.get(calendar_id)
            if existing is None or existing.owner_operation_id != operation_id:
                return False
            existing.recovery_state = "unlocked"
            return True

    async def mark_lock_recovery_required(
        self,
        *,
        calendar_id: str,
        operation_id: str,
    ) -> CalendarLockRecord | None:
        async with self._lock:
            existing = self.calendar_locks.get(calendar_id)
            if existing is None or existing.owner_operation_id != operation_id:
                return None
            existing.recovery_state = "recovery_required"
            return deepcopy(existing)

    async def unlock_recovered_lock(
        self,
        *,
        calendar_id: str,
        expected_operation_id: str,
    ) -> bool:
        async with self._lock:
            existing = self.calendar_locks.get(calendar_id)
            if existing is None or existing.owner_operation_id != expected_operation_id:
                return False
            existing.recovery_state = "unlocked"
            return True
