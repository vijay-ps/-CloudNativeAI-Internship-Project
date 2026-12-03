from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime
from typing import Any

from backend.scheduling.conflict import parse_rfc3339_instant
from backend.scheduling.google_client import GoogleUpstreamError, RefreshedToken


class FakeGoogleCalendarClient:
    """In-memory Google Calendar fake supporting pagination, ETags, timeouts, and faults."""

    def __init__(self, page_size: int = 50) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self.page_size = page_size
        self.etag_counter = 1
        self.valid_tokens: set[str] = {"token_user_a", "token_user_b", "token_readonly"}
        self.revoked_refresh_tokens: set[str] = set()
        self.refresh_calls: int = 0

        # Fault injection hooks
        self.timeout_on_next_insert_after_commit: bool = False
        self.timeout_on_next_insert_without_commit: bool = False
        self.timeout_on_next_patch_after_commit: bool = False
        self.timeout_on_next_delete_after_commit: bool = False
        self.insert_delay_seconds: float = 0.0
        self.force_401_once: bool = False

    def next_etag(self) -> str:
        self.etag_counter += 1
        return f'"etag-{self.etag_counter}"'

    def seed_event(self, event: dict[str, Any]) -> dict[str, Any]:
        copy = deepcopy(event)
        copy.setdefault("etag", self.next_etag())
        copy.setdefault("status", "confirmed")
        self.events[copy["id"]] = copy
        return deepcopy(copy)

    async def refresh_access_token(
        self,
        refresh_token: str,
        client_id: str,
        client_secret: str,
    ) -> RefreshedToken:
        self.refresh_calls += 1
        if refresh_token in self.revoked_refresh_tokens:
            raise GoogleUpstreamError(
                "Google OAuth grant revoked.",
                status_code=401,
                code="GOOGLE_RELINK_REQUIRED",
                needs_relink=True,
            )
        new_tok = f"refreshed_{refresh_token}_{self.refresh_calls}"
        self.valid_tokens.add(new_tok)
        return RefreshedToken(access_token=new_tok, expires_in=3600)

    def _check_token(self, access_token: str) -> None:
        if self.force_401_once:
            self.force_401_once = False
            raise GoogleUpstreamError("Expired token", status_code=401, code="GOOGLE_TOKEN_EXPIRED")
        if access_token not in self.valid_tokens:
            raise GoogleUpstreamError("Invalid token", status_code=401, code="GOOGLE_TOKEN_EXPIRED")

    async def list_events(
        self,
        *,
        access_token: str,
        calendar_id: str,
        time_min: str,
        time_max: str,
        single_events: bool = True,
    ) -> list[dict[str, Any]]:
        self._check_token(access_token)
        q_min = parse_rfc3339_instant(time_min, "timeMin")
        q_max = parse_rfc3339_instant(time_max, "timeMax")

        matched: list[dict[str, Any]] = []
        for ev in self.events.values():
            start_obj = ev.get("start") or {}
            end_obj = ev.get("end") or {}
            if "dateTime" in start_obj and "dateTime" in end_obj:
                s = parse_rfc3339_instant(start_obj["dateTime"], "s")
                e = parse_rfc3339_instant(end_obj["dateTime"], "e")
                if s < q_max and q_min < e:
                    matched.append(deepcopy(ev))
            elif "date" in start_obj and "date" in end_obj:
                matched.append(deepcopy(ev))

        # Simulate multi-page retrieval internally
        pages: list[list[dict[str, Any]]] = [
            matched[i : i + self.page_size] for i in range(0, len(matched), self.page_size)
        ]
        result: list[dict[str, Any]] = []
        for page in pages:
            result.extend(page)
        return result

    async def get_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
    ) -> dict[str, Any] | None:
        self._check_token(access_token)
        ev = self.events.get(event_id)
        if ev is None or ev.get("status") == "cancelled":
            return None
        return deepcopy(ev)

    async def insert_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        self._check_token(access_token)
        if self.insert_delay_seconds > 0:
            await asyncio.sleep(self.insert_delay_seconds)

        if self.timeout_on_next_insert_without_commit:
            self.timeout_on_next_insert_without_commit = False
            raise GoogleUpstreamError(
                "Timed out", status_code=503, code="GOOGLE_TIMEOUT", is_timeout=True
            )

        ev = deepcopy(body)
        ev["etag"] = self.next_etag()
        ev["status"] = "confirmed"
        self.events[ev["id"]] = ev

        if self.timeout_on_next_insert_after_commit:
            self.timeout_on_next_insert_after_commit = False
            raise GoogleUpstreamError(
                "Timed out after Google committed",
                status_code=503,
                code="GOOGLE_TIMEOUT",
                is_timeout=True,
            )

        return deepcopy(ev)

    async def patch_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        body: dict[str, Any],
        if_match: str,
    ) -> dict[str, Any]:
        self._check_token(access_token)
        ev = self.events.get(event_id)
        if ev is None or ev.get("status") == "cancelled":
            raise GoogleUpstreamError("Not found", status_code=404, code="EVENT_NOT_FOUND")
        if ev.get("etag") != if_match:
            raise GoogleUpstreamError("Stale ETag", status_code=412, code="STALE_ETAG")

        ev.update(deepcopy(body))
        ev["etag"] = self.next_etag()

        if self.timeout_on_next_patch_after_commit:
            self.timeout_on_next_patch_after_commit = False
            raise GoogleUpstreamError(
                "Timed out after patch",
                status_code=503,
                code="GOOGLE_TIMEOUT",
                is_timeout=True,
            )

        return deepcopy(ev)

    async def delete_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        if_match: str,
    ) -> None:
        self._check_token(access_token)
        ev = self.events.get(event_id)
        if ev is None or ev.get("status") == "cancelled":
            raise GoogleUpstreamError("Not found", status_code=404, code="EVENT_NOT_FOUND")
        if ev.get("etag") != if_match:
            raise GoogleUpstreamError("Stale ETag", status_code=412, code="STALE_ETAG")

        del self.events[event_id]

        if self.timeout_on_next_delete_after_commit:
            self.timeout_on_next_delete_after_commit = False
            raise GoogleUpstreamError(
                "Timed out after delete",
                status_code=503,
                code="GOOGLE_TIMEOUT",
                is_timeout=True,
            )
