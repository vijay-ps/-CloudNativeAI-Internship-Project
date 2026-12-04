from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.auth.security import encrypt_secret, hash_token
from backend.config import Settings
from backend.storage.base import McpKeyRecord, SessionRecord, UserRecord
from backend.storage.memory_store import InMemoryStorage
from backend.tests.fake_google import FakeGoogleCalendarClient


class MutableClock:
    def __init__(self, initial: datetime) -> None:
        self.current = initial

    def __call__(self) -> datetime:
        return self.current


@pytest.fixture
def test_env():
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(
        app_env="test",
        frontend_origin="http://localhost:3000",
        api_base_url="http://localhost:8000",
        google_client_id="client-id",
        google_client_secret="client-secret",
        google_redirect_uri="http://localhost:8000/auth/google/callback",
        allowed_user_emails="usera@gmail.com,userb@gmail.com",
        readonly_user_emails="reviewer@gmail.com",
        user_labels_json='{"usera@gmail.com":"User A","userb@gmail.com":"User B"}',
        shared_calendar_id="shared-cal-123@group.calendar.google.com",
        shared_calendar_name="Shared Scheduler Demo",
        calendar_time_zone="Asia/Kolkata",
        storage_backend="memory",
        token_encryption_key=fernet_key,
        app_secret_salt="test-salt-1234",
    )
    storage = InMemoryStorage()
    fake_google = FakeGoogleCalendarClient(page_size=2)
    clock = MutableClock(datetime(2026, 12, 10, 3, 30, tzinfo=timezone.utc))  # 09:00 IST

    async def _seed():
        now = clock()
        for sub, email, name, role, tok, mcp_key, sess_tok in [
            ("sub_a", "usera@gmail.com", "User A", "member", "token_user_a", "mcp_key_a", "sess_a"),
            ("sub_b", "userb@gmail.com", "User B", "member", "token_user_b", "mcp_key_b", "sess_b"),
            ("sub_ro", "reviewer@gmail.com", "Reviewer", "readonly", "token_readonly", "mcp_key_ro", "sess_ro"),
        ]:
            await storage.upsert_user(
                UserRecord(
                    sub=sub,
                    email=email,
                    display_name=name,
                    role=role,  # type: ignore[arg-type]
                    encrypted_refresh_token=encrypt_secret(f"refresh_{sub}", settings),
                    encrypted_access_token=encrypt_secret(tok, settings),
                    access_token_expires_at=now + timedelta(hours=1),
                    needs_relink=False,
                    created_at=now,
                    updated_at=now,
                )
            )
            await storage.create_session(
                SessionRecord(
                    token_hash=hash_token(sess_tok, settings),
                    user_sub=sub,
                    scope="readonly" if role == "readonly" else "web",
                    expires_at=now + timedelta(days=7),
                    created_at=now,
                )
            )
            await storage.create_mcp_key(
                McpKeyRecord(
                    key_hash=hash_token(mcp_key, settings),
                    user_sub=sub,
                    label=f"{name} key",
                    scope="readonly" if role == "readonly" else "mcp",
                    expires_at=now + timedelta(days=30),
                    revoked=False,
                    created_at=now,
                )
            )

    asyncio.run(_seed())
    app = create_app(
        settings=settings,
        storage=storage,
        google_client=fake_google,
        clock=clock,
    )
    return app, settings, storage, fake_google, clock


def test_me_and_auth_enforcement(test_env) -> None:
    app, _, _, _, _ = test_env
    with TestClient(app) as client:
        assert client.get("/me").status_code == 401

        res_a = client.get("/me", headers={"Authorization": "Bearer mcp_key_a"})
        assert res_a.status_code == 200
        assert res_a.json()["displayName"] == "User A"
        assert res_a.json()["calendarZone"] == "Asia/Kolkata"

        res_b = client.get("/me", cookies={"sc_session": "sess_b"})
        assert res_b.status_code == 200
        assert res_b.json()["displayName"] == "User B"


def test_create_conflict_alternative_edit_and_delete_flow(test_env) -> None:
    app, _, _, fake_google, _ = test_env
    with TestClient(app) as client:
        # User A books 14:30-15:30 IST via MCP
        r1 = client.post(
            "/events",
            headers={
                "Authorization": "Bearer mcp_key_a",
                "Idempotency-Key": "op-a-1",
            },
            json={
                "title": "Architecture Review",
                "start": "2026-12-10T14:30:00+05:30",
                "end": "2026-12-10T15:30:00+05:30",
                "timeZone": "Asia/Kolkata",
                "description": "Deep dive",
            },
        )
        assert r1.status_code == 201
        ev_a = r1.json()
        assert ev_a["ownerLabel"] == "User A"
        assert ev_a["source"] == "mcp"
        assert ev_a["canEdit"] is True

        # User B attempts overlapping 14:00-15:00 IST -> 409 SCHEDULE_CONFLICT with 13:30 and 15:30
        r2 = client.post(
            "/events",
            headers={
                "Authorization": "Bearer mcp_key_b",
                "Idempotency-Key": "op-b-conflict",
            },
            json={
                "title": "Design Sync",
                "start": "2026-12-10T14:00:00+05:30",
                "end": "2026-12-10T15:00:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert r2.status_code == 409
        body = r2.json()
        assert body["code"] == "SCHEDULE_CONFLICT"
        assert body["conflicts"][0]["ownerLabel"] == "User A"
        assert len(body["alternatives"]) == 2
        assert body["alternatives"][0]["start"].startswith("2026-12-10T13:30:00")
        assert body["alternatives"][1]["start"].startswith("2026-12-10T15:30:00")

        # User B chooses the second alternative (15:30-16:30 IST) with a fresh key
        alt = body["alternatives"][1]
        r3 = client.post(
            "/events",
            headers={
                "Authorization": "Bearer mcp_key_b",
                "Idempotency-Key": "op-b-chosen",
            },
            json={
                "title": "Design Sync",
                "start": alt["start"],
                "end": alt["end"],
                "timeZone": alt["timeZone"],
            },
        )
        assert r3.status_code == 201
        ev_b = r3.json()
        assert ev_b["ownerLabel"] == "User B"

        # Cross-user edit forbidden: B cannot edit A's event
        r_forbid = client.patch(
            f"/events/{ev_a['id']}",
            headers={
                "Authorization": "Bearer mcp_key_b",
                "If-Match": ev_a["etag"],
                "Idempotency-Key": "op-b-forbid",
            },
            json={"title": "Hijacked"},
        )
        assert r_forbid.status_code == 403

        # Stale ETag on B's own event -> 412
        r_stale = client.patch(
            f"/events/{ev_b['id']}",
            headers={
                "Authorization": "Bearer mcp_key_b",
                "If-Match": '"wrong-etag"',
                "Idempotency-Key": "op-b-stale",
            },
            json={"title": "Updated Sync"},
        )
        assert r_stale.status_code == 412

        # Valid PATCH by B with correct ETag
        r_patch = client.patch(
            f"/events/{ev_b['id']}",
            headers={
                "Authorization": "Bearer mcp_key_b",
                "If-Match": ev_b["etag"],
                "Idempotency-Key": "op-b-patch-ok",
            },
            json={
                "title": "Updated Design Sync",
                "start": "2026-12-10T16:00:00+05:30",
                "end": "2026-12-10T17:00:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert r_patch.status_code == 200
        ev_b2 = r_patch.json()
        assert ev_b2["title"] == "Updated Design Sync"
        assert ev_b2["etag"] != ev_b["etag"]

        # Delete by B and replay same Idempotency-Key
        r_del = client.delete(
            f"/events/{ev_b2['id']}",
            headers={
                "Authorization": "Bearer mcp_key_b",
                "If-Match": ev_b2["etag"],
                "Idempotency-Key": "op-b-del",
            },
        )
        assert r_del.status_code == 204
        r_del_replay = client.delete(
            f"/events/{ev_b2['id']}",
            headers={
                "Authorization": "Bearer mcp_key_b",
                "If-Match": ev_b2["etag"],
                "Idempotency-Key": "op-b-del",
            },
        )
        assert r_del_replay.status_code == 204
        assert ev_b2["id"] not in fake_google.events


def test_csrf_origin_and_readonly_and_external_attribution(test_env) -> None:
    app, _, _, fake_google, _ = test_env
    # Seed an external third-party event and a transparent event
    fake_google.seed_event(
        {
            "id": "ext_1",
            "summary": "External Vendor Call",
            "start": {"dateTime": "2026-12-10T11:00:00+05:30"},
            "end": {"dateTime": "2026-12-10T12:00:00+05:30"},
            "creator": {"email": "someone@external.org"},
        }
    )

    with TestClient(app) as client:
        # Cookie mutation without Origin -> 403 CSRF
        r_no_origin = client.post(
            "/events",
            cookies={"sc_session": "sess_a"},
            headers={"Idempotency-Key": "csrf-1"},
            json={
                "title": "Blocked",
                "start": "2026-12-10T10:00:00+05:30",
                "end": "2026-12-10T10:30:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert r_no_origin.status_code == 403

        # Wrong Origin -> 403 CSRF
        r_bad_origin = client.post(
            "/events",
            cookies={"sc_session": "sess_a"},
            headers={"Idempotency-Key": "csrf-2", "Origin": "https://evil.example"},
            json={
                "title": "Blocked",
                "start": "2026-12-10T10:00:00+05:30",
                "end": "2026-12-10T10:30:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert r_bad_origin.status_code == 403

        # Read-only reviewer cannot write
        r_ro = client.post(
            "/events",
            headers={"Authorization": "Bearer mcp_key_ro", "Idempotency-Key": "ro-1"},
            json={
                "title": "Nope",
                "start": "2026-12-10T10:00:00+05:30",
                "end": "2026-12-10T10:30:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert r_ro.status_code == 403

        # GET /events shows external event as read-only "External / unknown"
        r_list = client.get(
            "/events",
            cookies={"sc_session": "sess_a"},
            params={
                "from": "2026-12-10T00:00:00+05:30",
                "to": "2026-12-11T00:00:00+05:30",
            },
        )
        assert r_list.status_code == 200
        ext = r_list.json()["events"][0]
        assert ext["ownerLabel"] == "External / unknown"
        assert ext["canEdit"] is False


def test_idempotency_replay_mismatch_and_timeout_recovery(test_env) -> None:
    app, _, _, fake_google, _ = test_env
    with TestClient(app) as client:
        # Simulate Google committing the event, then timing out before returning response
        fake_google.timeout_on_next_insert_after_commit = True
        r1 = client.post(
            "/events",
            headers={"Authorization": "Bearer mcp_key_a", "Idempotency-Key": "timeout-rec-1"},
            json={
                "title": "Recovered Event",
                "start": "2026-12-10T10:00:00+05:30",
                "end": "2026-12-10T11:00:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        # Bounded recovery sees sc_op marker on Google and returns 201 without duplicate insert!
        assert r1.status_code == 201
        assert len(fake_google.events) == 1

        # Replaying same key with same payload returns cached 201
        r2 = client.post(
            "/events",
            headers={"Authorization": "Bearer mcp_key_a", "Idempotency-Key": "timeout-rec-1"},
            json={
                "title": "Recovered Event",
                "start": "2026-12-10T10:00:00+05:30",
                "end": "2026-12-10T11:00:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert r2.status_code == 201
        assert r2.json()["id"] == r1.json()["id"]

        # Replaying same key with DIFFERENT payload -> 409 IDEMPOTENCY_KEY_MISMATCH
        r3 = client.post(
            "/events",
            headers={"Authorization": "Bearer mcp_key_a", "Idempotency-Key": "timeout-rec-1"},
            json={
                "title": "Changed Title",
                "start": "2026-12-10T10:00:00+05:30",
                "end": "2026-12-10T11:00:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert r3.status_code == 409
        assert r3.json()["code"] == "IDEMPOTENCY_KEY_MISMATCH"


def test_pagination_detects_later_page_collision(test_env) -> None:
    app, _, _, fake_google, _ = test_env
    # page_size=2 in fixture; seed 3 events so the 3rd lands on page 2
    for idx, hour in enumerate([9, 10, 15], start=1):
        fake_google.seed_event(
            {
                "id": f"paged_{idx}",
                "summary": f"Meeting {idx}",
                "start": {"dateTime": f"2026-12-10T{hour:02d}:00:00+05:30"},
                "end": {"dateTime": f"2026-12-10T{hour+1:02d}:00:00+05:30"},
                "creator": {"email": "usera@gmail.com"},
            }
        )
    with TestClient(app) as client:
        res = client.post(
            "/events",
            headers={"Authorization": "Bearer mcp_key_b", "Idempotency-Key": "paged-collide"},
            json={
                "title": "Overlaps Page 2 Event",
                "start": "2026-12-10T15:30:00+05:30",
                "end": "2026-12-10T16:30:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert res.status_code == 409
        assert res.json()["conflicts"][0]["eventId"] == "paged_3"


def test_concurrent_overlapping_creates_at_most_one_success(test_env) -> None:
    app, settings, storage, fake_google, clock = test_env
    service = app.state.calendar_service
    from backend.models import ActorContext, EventCreateRequest

    fake_google.insert_delay_seconds = 0.05
    actor_a = ActorContext(
        sub="sub_a", email="usera@gmail.com", displayName="User A", role="member", authType="mcp", scope="mcp"
    )
    actor_b = ActorContext(
        sub="sub_b", email="userb@gmail.com", displayName="User B", role="member", authType="mcp", scope="mcp"
    )

    async def _race():
        req_a = service.create_event(
            actor=actor_a,
            payload=EventCreateRequest(
                title="Race A",
                start="2026-12-10T11:00:00+05:30",
                end="2026-12-10T12:00:00+05:30",
                timeZone="Asia/Kolkata",
            ),
            idempotency_key="race-a",
            request_id="req-a",
        )
        req_b = service.create_event(
            actor=actor_b,
            payload=EventCreateRequest(
                title="Race B",
                start="2026-12-10T11:30:00+05:30",
                end="2026-12-10T12:30:00+05:30",
                timeZone="Asia/Kolkata",
            ),
            idempotency_key="race-b",
            request_id="req-b",
        )
        return await asyncio.gather(req_a, req_b, return_exceptions=True)

    results = asyncio.run(_race())
    success_count = sum(
        1 for r in results if not isinstance(r, Exception) and r.status_code == 201
    )
    assert success_count == 1


def test_token_refresh_and_revoked_relink(test_env) -> None:
    app, settings, storage, fake_google, clock = test_env
    fake_google.force_401_once = True

    with TestClient(app) as client:
        # 401 from Google triggers transparent single refresh and retry
        r_ok = client.get(
            "/events",
            headers={"Authorization": "Bearer mcp_key_a"},
            params={
                "from": "2026-12-10T00:00:00+05:30",
                "to": "2026-12-11T00:00:00+05:30",
            },
        )
        assert r_ok.status_code == 200
        assert fake_google.refresh_calls == 1

        # Now revoke User A's refresh token and force an expired access token
        fake_google.revoked_refresh_tokens.add("refresh_sub_a")
        user_a = asyncio.run(storage.get_user("sub_a"))
        assert user_a is not None
        user_a.access_token_expires_at = clock() - timedelta(minutes=5)
        asyncio.run(storage.upsert_user(user_a))

        r_relink = client.get(
            "/events",
            headers={"Authorization": "Bearer mcp_key_a"},
            params={
                "from": "2026-12-10T00:00:00+05:30",
                "to": "2026-12-11T00:00:00+05:30",
            },
        )
        assert r_relink.status_code == 401
        assert r_relink.json()["code"] == "GOOGLE_RELINK_REQUIRED"


def test_stale_lock_recovery_and_taken_suggestion_before_save(test_env) -> None:
    app, settings, storage, fake_google, clock = test_env
    from backend.scheduling.google_client import deterministic_google_event_id
    from backend.storage.base import CalendarLockRecord, OperationRecord

    # 1. Simulate a crashed earlier create whose Google write landed with sc_op marker
    #    while its calendar_lock expired without releasing.
    stale_op_id = "create_stale_op_123"
    stale_marker = f"sc:{stale_op_id}"
    stale_event_id = deterministic_google_event_id(
        settings.shared_calendar_id, "sub_a", "crashed-key-1"
    )
    fake_google.seed_event(
        {
            "id": stale_event_id,
            "summary": "Recovered After Crash",
            "start": {"dateTime": "2026-12-10T09:30:00+05:30"},
            "end": {"dateTime": "2026-12-10T10:30:00+05:30"},
            "extendedProperties": {
                "private": {
                    "sc_op": stale_marker,
                    "sc_actor": "sub_a",
                    "sc_source": "web",
                }
            },
        }
    )

    async def _seed_stale_lock():
        now = clock()
        await storage.create_or_get_pending_operation(
            OperationRecord(
                op_id=stale_op_id,
                idempotency_key="crashed-key-1",
                actor_sub="sub_a",
                operation="create",
                payload_hash="hash_stale",
                status="unresolved",
                provider_event_id=stale_event_id,
                recovery_marker=stale_marker,
                intended_summary={"timeZone": "Asia/Kolkata"},
                expires_at=now + timedelta(hours=24),
                created_at=now - timedelta(minutes=2),
                updated_at=now - timedelta(minutes=2),
            )
        )
        await storage.acquire_calendar_lock(
            calendar_id=settings.shared_calendar_id,
            operation_id=stale_op_id,
            actor_sub="sub_a",
            now=now - timedelta(minutes=2),
            ttl_seconds=25,
            pending_event_id=stale_event_id,
            pending_operation="create",
            recovery_marker=stale_marker,
        )

    asyncio.run(_seed_stale_lock())

    with TestClient(app) as client:
        # User A creates 14:30-15:30; this first recovers & unlocks the stale lock, then succeeds!
        r_a = client.post(
            "/events",
            headers={"Authorization": "Bearer mcp_key_a", "Idempotency-Key": "after-recovery-a"},
            json={
                "title": "A Core Slot",
                "start": "2026-12-10T14:30:00+05:30",
                "end": "2026-12-10T15:30:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert r_a.status_code == 201
        stale_op_after = asyncio.run(storage.get_operation(stale_op_id))
        assert stale_op_after is not None and stale_op_after.status == "completed"

        # 2. Taken suggestion before save: B conflicts at 14:00-15:00 and gets 13:30 & 15:30.
        r_b_conflict = client.post(
            "/events",
            headers={"Authorization": "Bearer mcp_key_b", "Idempotency-Key": "b-conflict-1"},
            json={
                "title": "B Sync",
                "start": "2026-12-10T14:00:00+05:30",
                "end": "2026-12-10T15:00:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert r_b_conflict.status_code == 409
        alt_1530 = r_b_conflict.json()["alternatives"][1]

        # Before B confirms, A snatches 15:30-16:30!
        r_a_snatch = client.post(
            "/events",
            headers={"Authorization": "Bearer mcp_key_a", "Idempotency-Key": "a-snatch"},
            json={
                "title": "A Snatched",
                "start": alt_1530["start"],
                "end": alt_1530["end"],
                "timeZone": alt_1530["timeZone"],
            },
        )
        assert r_a_snatch.status_code == 201

        # B submits the stale/unreserved suggestion -> live check rejects with fresh 409!
        r_b_retry = client.post(
            "/events",
            headers={"Authorization": "Bearer mcp_key_b", "Idempotency-Key": "b-taken-alt"},
            json={
                "title": "B Sync",
                "start": alt_1530["start"],
                "end": alt_1530["end"],
                "timeZone": alt_1530["timeZone"],
            },
        )
        assert r_b_retry.status_code == 409
        assert r_b_retry.json()["code"] == "SCHEDULE_CONFLICT"
        assert all(
            a["start"] != alt_1530["start"] for a in r_b_retry.json()["alternatives"]
        )


def test_demo_reviewer_readonly_flow(test_env) -> None:
    app, settings, _storage, fake_google, _clock = test_env
    settings.demo_viewer_enabled = True
    settings.demo_viewer_user_sub = "sub_a"
    fake_google.seed_event(
        {
            "id": "demo_evt_1",
            "summary": "A Scheduled Sync",
            "start": {"dateTime": "2026-12-10T11:00:00+05:30"},
            "end": {"dateTime": "2026-12-10T12:00:00+05:30"},
        }
    )

    with TestClient(app) as client:
        r_demo = client.post(
            "/auth/demo",
            headers={"Origin": settings.frontend_origin},
        )
        assert r_demo.status_code == 204
        assert settings.session_cookie_name in client.cookies

        r_me = client.get("/me")
        assert r_me.status_code == 200
        me = r_me.json()
        assert me["role"] == "readonly"
        assert me["displayName"] == "Demo Reviewer"
        assert me["email"] == ""

        r_events = client.get(
            "/events",
            params={
                "from": "2026-12-10T00:00:00+05:30",
                "to": "2026-12-11T00:00:00+05:30",
            },
        )
        assert r_events.status_code == 200
        evts = r_events.json()["events"]
        assert len(evts) == 1
        assert evts[0]["canEdit"] is False

        r_create = client.post(
            "/events",
            headers={
                "Origin": settings.frontend_origin,
                "Idempotency-Key": "demo-write-1",
            },
            json={
                "title": "Blocked Demo Write",
                "start": "2026-12-10T14:00:00+05:30",
                "end": "2026-12-10T15:00:00+05:30",
                "timeZone": "Asia/Kolkata",
            },
        )
        assert r_create.status_code == 403
