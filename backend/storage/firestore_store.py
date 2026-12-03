from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from google.cloud import firestore
from google.oauth2 import service_account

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


def _doc_id(raw: str) -> str:
    """Create a Firestore-safe document ID (no slashes, bounded length)."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class FirestoreStorage:
    """Google Cloud Firestore persistence backend using transactional coordination."""

    def __init__(
        self,
        *,
        project_id: str,
        credentials_json: str = "",
        credentials_path: str = "",
    ) -> None:
        self._project_id = project_id
        self._credentials_json = credentials_json
        self._credentials_path = credentials_path
        self._client: firestore.AsyncClient | None = None

    @property
    def _db(self) -> firestore.AsyncClient:
        if self._client is None:
            if self._credentials_json.strip():
                info = json.loads(self._credentials_json)
                creds = service_account.Credentials.from_service_account_info(info)
                self._client = firestore.AsyncClient(
                    project=self._project_id, credentials=creds
                )
            elif self._credentials_path.strip():
                creds = service_account.Credentials.from_service_account_file(
                    self._credentials_path.strip()
                )
                self._client = firestore.AsyncClient(
                    project=self._project_id or creds.project_id, credentials=creds
                )
            else:
                self._client = firestore.AsyncClient(project=self._project_id or None)
        return self._client

    async def ping(self) -> bool:
        # Lightweight query against calendar_locks collection
        docs = [doc async for doc in self._db.collection("calendar_locks").limit(1).stream()]
        _ = docs
        return True

    # --- Users ---
    async def get_user(self, sub: str) -> UserRecord | None:
        snap = await self._db.collection("users").document(sub).get()
        if not snap.exists:
            return None
        return _dict_to_user(snap.to_dict() or {})

    async def get_user_by_email(self, email: str) -> UserRecord | None:
        target = email.strip().lower()
        query = self._db.collection("users").where("email", "==", target).limit(1)
        async for snap in query.stream():
            return _dict_to_user(snap.to_dict() or {})
        return None

    async def upsert_user(self, user: UserRecord) -> None:
        await self._db.collection("users").document(user.sub).set(
            {
                "sub": user.sub,
                "email": user.email.strip().lower(),
                "display_name": user.display_name,
                "role": user.role,
                "encrypted_refresh_token": user.encrypted_refresh_token,
                "encrypted_access_token": user.encrypted_access_token,
                "access_token_expires_at": _to_utc(user.access_token_expires_at),
                "needs_relink": user.needs_relink,
                "created_at": _to_utc(user.created_at),
                "updated_at": _to_utc(user.updated_at),
            }
        )

    # --- Sessions ---
    async def create_session(self, session: SessionRecord) -> None:
        await self._db.collection("sessions").document(session.token_hash).set(
            {
                "token_hash": session.token_hash,
                "user_sub": session.user_sub,
                "scope": session.scope,
                "expires_at": _to_utc(session.expires_at),
                "created_at": _to_utc(session.created_at),
            }
        )

    async def get_session(self, token_hash: str) -> SessionRecord | None:
        snap = await self._db.collection("sessions").document(token_hash).get()
        if not snap.exists:
            return None
        d = snap.to_dict() or {}
        return SessionRecord(
            token_hash=d["token_hash"],
            user_sub=d["user_sub"],
            scope=d["scope"],
            expires_at=_to_utc(d["expires_at"]) or datetime.now(timezone.utc),
            created_at=_to_utc(d["created_at"]) or datetime.now(timezone.utc),
        )

    async def delete_session(self, token_hash: str) -> None:
        await self._db.collection("sessions").document(token_hash).delete()

    # --- MCP Keys ---
    async def create_mcp_key(self, record: McpKeyRecord) -> None:
        await self._db.collection("mcp_keys").document(record.key_hash).set(
            {
                "key_hash": record.key_hash,
                "user_sub": record.user_sub,
                "label": record.label,
                "scope": record.scope,
                "expires_at": _to_utc(record.expires_at),
                "revoked": record.revoked,
                "created_at": _to_utc(record.created_at),
            }
        )

    async def get_mcp_key(self, key_hash: str) -> McpKeyRecord | None:
        snap = await self._db.collection("mcp_keys").document(key_hash).get()
        if not snap.exists:
            return None
        d = snap.to_dict() or {}
        return McpKeyRecord(
            key_hash=d["key_hash"],
            user_sub=d["user_sub"],
            label=d.get("label", ""),
            scope=d.get("scope", "mcp"),
            expires_at=_to_utc(d["expires_at"]) or datetime.now(timezone.utc),
            revoked=bool(d.get("revoked", False)),
            created_at=_to_utc(d.get("created_at")),
        )

    # --- OAuth States ---
    async def save_oauth_state(self, state: OAuthStateRecord) -> None:
        await self._db.collection("oauth_states").document(_doc_id(state.state)).set(
            {
                "state": state.state,
                "nonce": state.nonce,
                "code_verifier": state.code_verifier,
                "redirect_to": state.redirect_to,
                "expires_at": _to_utc(state.expires_at),
            }
        )

    async def consume_oauth_state(self, state: str, now: datetime) -> OAuthStateRecord | None:
        ref = self._db.collection("oauth_states").document(_doc_id(state))
        tx = self._db.transaction()

        @firestore.async_transactional
        async def _consume(transaction: firestore.AsyncTransaction) -> OAuthStateRecord | None:
            snap = await ref.get(transaction=transaction)
            if not snap.exists:
                return None
            d = snap.to_dict() or {}
            transaction.delete(ref)
            exp = _to_utc(d.get("expires_at"))
            if exp is None or exp <= _to_utc(now):
                return None
            return OAuthStateRecord(
                state=d["state"],
                nonce=d["nonce"],
                code_verifier=d["code_verifier"],
                redirect_to=d.get("redirect_to", "/"),
                expires_at=exp,
            )

        return await _consume(tx)

    # --- Event Metadata ---
    async def get_event_meta(self, calendar_id: str, event_id: str) -> EventMetaRecord | None:
        ref = self._db.collection("event_meta").document(_doc_id(f"{calendar_id}__{event_id}"))
        snap = await ref.get()
        if not snap.exists:
            return None
        return _dict_to_event_meta(snap.to_dict() or {})

    async def list_event_meta(
        self, calendar_id: str, event_ids: list[str]
    ) -> dict[str, EventMetaRecord]:
        if not event_ids:
            return {}
        refs = [
            self._db.collection("event_meta").document(_doc_id(f"{calendar_id}__{eid}"))
            for eid in event_ids
        ]
        out: dict[str, EventMetaRecord] = {}
        async for snap in self._db.get_all(refs):
            if snap.exists:
                rec = _dict_to_event_meta(snap.to_dict() or {})
                out[rec.event_id] = rec
        return out

    async def upsert_event_meta(self, meta: EventMetaRecord) -> None:
        ref = self._db.collection("event_meta").document(
            _doc_id(f"{meta.calendar_id}__{meta.event_id}")
        )
        await ref.set(
            {
                "calendar_id": meta.calendar_id,
                "event_id": meta.event_id,
                "creator_sub": meta.creator_sub,
                "creator_label": meta.creator_label,
                "source": meta.source,
                "google_etag": meta.google_etag,
                "created_at": _to_utc(meta.created_at),
                "updated_at": _to_utc(meta.updated_at),
                "deleted_at": _to_utc(meta.deleted_at),
            }
        )

    # --- Operations / Idempotency ---
    async def get_operation(self, op_id: str) -> OperationRecord | None:
        snap = await self._db.collection("operations").document(_doc_id(op_id)).get()
        if not snap.exists:
            return None
        return _dict_to_operation(snap.to_dict() or {})

    async def create_or_get_pending_operation(
        self, record: OperationRecord
    ) -> tuple[OperationRecord, bool]:
        ref = self._db.collection("operations").document(_doc_id(record.op_id))
        tx = self._db.transaction()

        @firestore.async_transactional
        async def _txn(transaction: firestore.AsyncTransaction) -> tuple[OperationRecord, bool]:
            snap = await ref.get(transaction=transaction)
            if snap.exists:
                return _dict_to_operation(snap.to_dict() or {}), False
            transaction.set(ref, _operation_to_dict(record))
            return record, True

        return await _txn(tx)

    async def update_operation(self, record: OperationRecord) -> None:
        ref = self._db.collection("operations").document(_doc_id(record.op_id))
        await ref.set(_operation_to_dict(record))

    # --- Conflict Logs ---
    async def log_conflict(self, record: ConflictLogRecord) -> None:
        await self._db.collection("conflicts").document(record.request_id).set(
            {
                "request_id": record.request_id,
                "actor_sub": record.actor_sub,
                "actor_label": record.actor_label,
                "attempted_start": record.attempted_start,
                "attempted_end": record.attempted_end,
                "conflicting_ids": record.conflicting_ids,
                "outcome": record.outcome,
                "alternatives": record.alternatives,
                "created_at": _to_utc(record.created_at),
            }
        )

    # --- Calendar Locks (Transactional, no network calls inside callback) ---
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
        ref = self._db.collection("calendar_locks").document(_doc_id(calendar_id))
        tx = self._db.transaction()
        now_utc = _to_utc(now) or datetime.now(timezone.utc)

        @firestore.async_transactional
        async def _acquire(transaction: firestore.AsyncTransaction) -> CalendarLockRecord:
            snap = await ref.get(transaction=transaction)
            if snap.exists:
                existing = _dict_to_lock(snap.to_dict() or {})
                if existing.recovery_state != "unlocked":
                    if existing.recovery_state == "recovery_required":
                        raise LockRecoveryRequiredError(existing)
                    if now_utc < existing.expires_at:
                        raise CalendarBusyError()
                    # Expired active lock -> transition to recovery_required without overwriting
                    transaction.update(ref, {"recovery_state": "recovery_required"})
                    existing.recovery_state = "recovery_required"
                    raise LockRecoveryRequiredError(existing)

            new_lock = CalendarLockRecord(
                calendar_id=calendar_id,
                owner_operation_id=operation_id,
                actor_sub=actor_sub,
                acquired_at=now_utc,
                expires_at=now_utc + timedelta(seconds=ttl_seconds),
                recovery_state="active",
                pending_event_id=pending_event_id,
                pending_operation=pending_operation,
                recovery_marker=recovery_marker,
            )
            transaction.set(
                ref,
                {
                    "calendar_id": new_lock.calendar_id,
                    "owner_operation_id": new_lock.owner_operation_id,
                    "actor_sub": new_lock.actor_sub,
                    "acquired_at": new_lock.acquired_at,
                    "expires_at": new_lock.expires_at,
                    "recovery_state": new_lock.recovery_state,
                    "pending_event_id": new_lock.pending_event_id,
                    "pending_operation": new_lock.pending_operation,
                    "recovery_marker": new_lock.recovery_marker,
                },
            )
            return new_lock

        return await _acquire(tx)

    async def get_calendar_lock(self, calendar_id: str) -> CalendarLockRecord | None:
        snap = await self._db.collection("calendar_locks").document(_doc_id(calendar_id)).get()
        if not snap.exists:
            return None
        return _dict_to_lock(snap.to_dict() or {})

    async def release_calendar_lock(self, *, calendar_id: str, operation_id: str) -> bool:
        ref = self._db.collection("calendar_locks").document(_doc_id(calendar_id))
        tx = self._db.transaction()

        @firestore.async_transactional
        async def _release(transaction: firestore.AsyncTransaction) -> bool:
            snap = await ref.get(transaction=transaction)
            if not snap.exists:
                return False
            d = snap.to_dict() or {}
            if d.get("owner_operation_id") != operation_id:
                return False
            transaction.update(ref, {"recovery_state": "unlocked"})
            return True

        return await _release(tx)

    async def mark_lock_recovery_required(
        self, *, calendar_id: str, operation_id: str
    ) -> CalendarLockRecord | None:
        ref = self._db.collection("calendar_locks").document(_doc_id(calendar_id))
        tx = self._db.transaction()

        @firestore.async_transactional
        async def _mark(transaction: firestore.AsyncTransaction) -> CalendarLockRecord | None:
            snap = await ref.get(transaction=transaction)
            if not snap.exists:
                return None
            existing = _dict_to_lock(snap.to_dict() or {})
            if existing.owner_operation_id != operation_id:
                return None
            transaction.update(ref, {"recovery_state": "recovery_required"})
            existing.recovery_state = "recovery_required"
            return existing

        return await _mark(tx)

    async def unlock_recovered_lock(
        self, *, calendar_id: str, expected_operation_id: str
    ) -> bool:
        ref = self._db.collection("calendar_locks").document(_doc_id(calendar_id))
        tx = self._db.transaction()

        @firestore.async_transactional
        async def _unlock(transaction: firestore.AsyncTransaction) -> bool:
            snap = await ref.get(transaction=transaction)
            if not snap.exists:
                return False
            d = snap.to_dict() or {}
            if d.get("owner_operation_id") != expected_operation_id:
                return False
            transaction.update(ref, {"recovery_state": "unlocked"})
            return True

        return await _unlock(tx)


def _dict_to_user(d: dict[str, Any]) -> UserRecord:
    return UserRecord(
        sub=d["sub"],
        email=d["email"],
        display_name=d["display_name"],
        role=d.get("role", "member"),
        encrypted_refresh_token=d.get("encrypted_refresh_token", ""),
        encrypted_access_token=d.get("encrypted_access_token", ""),
        access_token_expires_at=_to_utc(d.get("access_token_expires_at")),
        needs_relink=bool(d.get("needs_relink", False)),
        created_at=_to_utc(d.get("created_at")),
        updated_at=_to_utc(d.get("updated_at")),
    )


def _dict_to_event_meta(d: dict[str, Any]) -> EventMetaRecord:
    return EventMetaRecord(
        calendar_id=d["calendar_id"],
        event_id=d["event_id"],
        creator_sub=d["creator_sub"],
        creator_label=d["creator_label"],
        source=d.get("source", "google"),
        google_etag=d.get("google_etag", ""),
        created_at=_to_utc(d["created_at"]) or datetime.now(timezone.utc),
        updated_at=_to_utc(d["updated_at"]) or datetime.now(timezone.utc),
        deleted_at=_to_utc(d.get("deleted_at")),
    )


def _operation_to_dict(rec: OperationRecord) -> dict[str, Any]:
    return {
        "op_id": rec.op_id,
        "idempotency_key": rec.idempotency_key,
        "actor_sub": rec.actor_sub,
        "operation": rec.operation,
        "payload_hash": rec.payload_hash,
        "status": rec.status,
        "http_status": rec.http_status,
        "response_body": rec.response_body,
        "provider_event_id": rec.provider_event_id,
        "recovery_marker": rec.recovery_marker,
        "intended_summary": rec.intended_summary,
        "expires_at": _to_utc(rec.expires_at),
        "created_at": _to_utc(rec.created_at),
        "updated_at": _to_utc(rec.updated_at),
    }


def _dict_to_operation(d: dict[str, Any]) -> OperationRecord:
    return OperationRecord(
        op_id=d["op_id"],
        idempotency_key=d["idempotency_key"],
        actor_sub=d["actor_sub"],
        operation=d["operation"],
        payload_hash=d["payload_hash"],
        status=d["status"],
        http_status=d.get("http_status"),
        response_body=d.get("response_body"),
        provider_event_id=d.get("provider_event_id", ""),
        recovery_marker=d.get("recovery_marker", ""),
        intended_summary=d.get("intended_summary") or {},
        expires_at=_to_utc(d.get("expires_at")),
        created_at=_to_utc(d.get("created_at")),
        updated_at=_to_utc(d.get("updated_at")),
    )


def _dict_to_lock(d: dict[str, Any]) -> CalendarLockRecord:
    return CalendarLockRecord(
        calendar_id=d["calendar_id"],
        owner_operation_id=d["owner_operation_id"],
        actor_sub=d["actor_sub"],
        acquired_at=_to_utc(d["acquired_at"]) or datetime.now(timezone.utc),
        expires_at=_to_utc(d["expires_at"]) or datetime.now(timezone.utc),
        recovery_state=d.get("recovery_state", "active"),
        pending_event_id=d.get("pending_event_id", ""),
        pending_operation=d.get("pending_operation", ""),
        recovery_marker=d.get("recovery_marker", ""),
    )
