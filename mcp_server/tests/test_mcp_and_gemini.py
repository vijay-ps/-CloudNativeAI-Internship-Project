from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from cryptography.fernet import Fernet
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from backend.app import create_app
from backend.auth.security import encrypt_secret, hash_token
from backend.config import Settings
from backend.storage.base import McpKeyRecord, UserRecord
from backend.storage.memory_store import InMemoryStorage
from backend.tests.fake_google import FakeGoogleCalendarClient
from mcp_server.gemini_agent import GeminiCalendarAgent, load_skill_instructions
from mcp_server.http_server import create_mcp_http_app


async def _build_backend_and_mcp():
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(
        app_env="test",
        frontend_origin="http://localhost:3000",
        api_base_url="http://backend.test",
        google_client_id="client-id",
        google_client_secret="client-secret",
        google_redirect_uri="http://backend.test/auth/google/callback",
        allowed_user_emails="usera@gmail.com,userb@gmail.com",
        user_labels_json='{"usera@gmail.com":"User A","userb@gmail.com":"User B"}',
        shared_calendar_id="shared-cal@group.calendar.google.com",
        shared_calendar_name="Shared Scheduler Demo",
        calendar_time_zone="Asia/Kolkata",
        storage_backend="memory",
        token_encryption_key=fernet_key,
        app_secret_salt="mcp-test-salt",
    )
    storage = InMemoryStorage()
    fake_google = FakeGoogleCalendarClient()
    fixed_now = datetime(2026, 12, 10, 3, 30, tzinfo=timezone.utc)  # 09:00 IST

    async def _seed():
        for sub, email, name, tok, key in [
            ("sub_a", "usera@gmail.com", "User A", "token_user_a", "mcp_key_a"),
            ("sub_b", "userb@gmail.com", "User B", "token_user_b", "mcp_key_b"),
        ]:
            await storage.upsert_user(
                UserRecord(
                    sub=sub,
                    email=email,
                    display_name=name,
                    role="member",
                    encrypted_refresh_token=encrypt_secret(f"refresh_{sub}", settings),
                    encrypted_access_token=encrypt_secret(tok, settings),
                    access_token_expires_at=fixed_now + timedelta(hours=1),
                    needs_relink=False,
                    created_at=fixed_now,
                    updated_at=fixed_now,
                )
            )
            await storage.create_mcp_key(
                McpKeyRecord(
                    key_hash=hash_token(key, settings),
                    user_sub=sub,
                    label=f"{name} key",
                    scope="mcp",
                    expires_at=fixed_now + timedelta(days=30),
                    revoked=False,
                    created_at=fixed_now,
                )
            )

    await _seed()
    backend_app = create_app(
        settings=settings,
        storage=storage,
        google_client=fake_google,
        clock=lambda: fixed_now,
    )
    backend_transport = httpx.ASGITransport(app=backend_app)
    mcp_app = create_mcp_http_app(
        api_base_url="http://backend.test",
        transport=backend_transport,
    )
    return mcp_app, backend_app, fake_google


def _parse_tool_json(result: Any) -> dict[str, Any]:
    text = result.content[0].text
    return json.loads(text)


@pytest.mark.asyncio
async def test_mcp_http_requires_bearer_token() -> None:
    mcp_app, _, _ = await _build_backend_and_mcp()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app),
        base_url="http://mcp.test",
    ) as client:
        health = await client.get("/healthz")
        assert health.status_code == 200
        unauth = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert unauth.status_code == 401
        assert unauth.json()["code"] == "MISSING_CREDENTIALS"


@pytest.mark.asyncio
async def test_mcp_streamable_http_full_two_user_workflow() -> None:
    mcp_app, _, _ = await _build_backend_and_mcp()
    mcp_transport = httpx.ASGITransport(app=mcp_app)

    def factory_for(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(
            transport=mcp_transport,
            headers=headers,
            timeout=timeout,
            auth=auth,
        )

    # Start ASGI lifespan on mcp_app by sending lifespan or using FastMCP session_manager directly:
    # Note: httpx.ASGITransport does not drive ASGI lifespan automatically, so we run a real
    # local uvicorn or enter lifespan? Let's test via in-process asgi-lifespan or uvicorn!
    import socket
    import threading
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(mcp_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        await asyncio.sleep(0.02)

    try:
        mcp_url = f"http://127.0.0.1:{port}/mcp"

        # 1. User A session: whoami + create 14:30-15:30 IST booking
        async with streamablehttp_client(
            url=mcp_url, headers={"Authorization": "Bearer mcp_key_a"}
        ) as (r_a, w_a, _):
            async with ClientSession(r_a, w_a) as sess_a:
                await sess_a.initialize()
                tools_res = await sess_a.list_tools()
                tool_names = {t.name for t in tools_res.tools}
                assert tool_names == {
                    "whoami",
                    "list_events",
                    "create_event",
                    "update_event",
                    "delete_event",
                }

                who_a = _parse_tool_json(await sess_a.call_tool("whoami", {}))
                assert who_a["displayName"] == "User A"
                assert who_a["calendarZone"] == "Asia/Kolkata"

                created_a = _parse_tool_json(
                    await sess_a.call_tool(
                        "create_event",
                        {
                            "title": "Architecture Review",
                            "start": "2026-12-10T14:30:00+05:30",
                            "end": "2026-12-10T15:30:00+05:30",
                            "time_zone": "Asia/Kolkata",
                        },
                    )
                )
                assert created_a["status"] == "created"
                event_a = created_a["event"]

        # 2. User B session: overlapping 14:00-15:00 IST -> conflict -> picks 15:30-16:30 -> moves -> deletes
        async with streamablehttp_client(
            url=mcp_url, headers={"Authorization": "Bearer mcp_key_b"}
        ) as (r_b, w_b, _):
            async with ClientSession(r_b, w_b) as sess_b:
                await sess_b.initialize()
                who_b = _parse_tool_json(await sess_b.call_tool("whoami", {}))
                assert who_b["displayName"] == "User B"

                conflict_b = _parse_tool_json(
                    await sess_b.call_tool(
                        "create_event",
                        {
                            "title": "Design Sync",
                            "start": "2026-12-10T14:00:00+05:30",
                            "end": "2026-12-10T15:00:00+05:30",
                            "time_zone": "Asia/Kolkata",
                        },
                    )
                )
                assert conflict_b["status"] == "conflict"
                assert conflict_b["conflicts"][0]["ownerLabel"] == "User A"
                assert len(conflict_b["alternatives"]) == 2
                chosen = conflict_b["alternatives"][1]

                booked_b = _parse_tool_json(
                    await sess_b.call_tool(
                        "create_event",
                        {
                            "title": "Design Sync",
                            "start": chosen["start"],
                            "end": chosen["end"],
                            "time_zone": chosen["timeZone"],
                        },
                    )
                )
                assert booked_b["status"] == "created"
                ev_b = booked_b["event"]

                listed = _parse_tool_json(
                    await sess_b.call_tool(
                        "list_events",
                        {
                            "from_ts": "2026-12-10T00:00:00+05:30",
                            "to_ts": "2026-12-11T00:00:00+05:30",
                            "title_query": "Design Sync",
                        },
                    )
                )
                assert len(listed["events"]) == 1
                assert listed["events"][0]["id"] == ev_b["id"]

                updated_b = _parse_tool_json(
                    await sess_b.call_tool(
                        "update_event",
                        {
                            "event_id": ev_b["id"],
                            "if_match": ev_b["etag"],
                            "start": "2026-12-10T16:30:00+05:30",
                            "end": "2026-12-10T17:30:00+05:30",
                            "time_zone": "Asia/Kolkata",
                        },
                    )
                )
                assert updated_b["status"] == "updated"

                deleted_b = _parse_tool_json(
                    await sess_b.call_tool(
                        "delete_event",
                        {
                            "event_id": updated_b["event"]["id"],
                            "if_match": updated_b["event"]["etag"],
                        },
                    )
                )
                assert deleted_b["status"] == "deleted"

        # 3. User A cleans up A's event
        async with streamablehttp_client(
            url=mcp_url, headers={"Authorization": "Bearer mcp_key_a"}
        ) as (r_a2, w_a2, _):
            async with ClientSession(r_a2, w_a2) as sess_a2:
                await sess_a2.initialize()
                del_a = _parse_tool_json(
                    await sess_a2.call_tool(
                        "delete_event",
                        {"event_id": event_a["id"], "if_match": event_a["etag"]},
                    )
                )
                assert del_a["status"] == "deleted"
    finally:
        server.should_exit = True
        thread.join(timeout=3)


@pytest.mark.asyncio
async def test_gemini_agent_loads_skill_and_wires_mcp_session() -> None:
    captured: dict[str, Any] = {}

    class FakeChat:
        async def send_message(self, prompt: str):
            captured["prompt"] = prompt
            return SimpleNamespace(text="14:00-15:00 overlaps with User A's 14:30-15:30 booking.")

    class FakeChats:
        def create(self, *, model: str, config: Any):
            captured["model"] = model
            captured["config"] = config
            return FakeChat()

    fake_genai_client = SimpleNamespace(aio=SimpleNamespace(chats=FakeChats()))
    fake_session = MagicMock(spec=ClientSession)
    fake_session.list_tools = AsyncMock(return_value=SimpleNamespace(tools=[]))

    skill_text = load_skill_instructions()
    assert "Two-Turn Conflict Resolution" in skill_text

    agent = GeminiCalendarAgent(
        gemini_client=fake_genai_client,  # type: ignore[arg-type]
        mcp_session=fake_session,
    )
    reply = await agent.send_message("Schedule Design Sync from 2 to 3 PM")
    assert "User A" in reply
    assert captured["model"] == "gemini-3.5-flash-lite"
    assert len(captured["config"].tools) == 1
    assert "whoami" in captured["config"].system_instruction


@pytest.mark.asyncio
async def test_gemini_agent_retries_and_falls_back_on_503() -> None:
    attempts: list[str] = []

    class FlakyChat:
        def __init__(self, model_name: str, history=None) -> None:
            self.model_name = model_name
            self.history = history or ["prior_turn"]

        def get_history(self, curated: bool = True):
            return self.history

        async def send_message(self, prompt: str):
            attempts.append(self.model_name)
            if self.model_name == "gemini-3.5-flash-lite":
                raise RuntimeError("503 UNAVAILABLE: high demand")
            return SimpleNamespace(text=f"Booked via {self.model_name}: {prompt}")

    class FakeChats:
        def create(self, *, model: str, config: Any, history: Any = None):
            return FlakyChat(model, history=history)

    fake_genai_client = SimpleNamespace(aio=SimpleNamespace(chats=FakeChats()))
    fake_session = MagicMock(spec=ClientSession)
    fake_session.list_tools = AsyncMock(return_value=SimpleNamespace(tools=[]))

    agent = GeminiCalendarAgent(
        gemini_client=fake_genai_client,  # type: ignore[arg-type]
        mcp_session=fake_session,
        retry_delay_seconds=0.0,
    )
    reply = await agent.send_message("2")
    assert attempts == [
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    assert reply == "Booked via gemini-3.1-flash-lite: 2"
