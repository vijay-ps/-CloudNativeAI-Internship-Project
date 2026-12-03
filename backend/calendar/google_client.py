from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from typing import Any, Protocol

import httpx


class GoogleUpstreamError(Exception):
    """Raised when Google Calendar API returns an error or times out."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 503,
        code: str = "GOOGLE_UPSTREAM_ERROR",
        is_timeout: bool = False,
        needs_relink: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.is_timeout = is_timeout
        self.needs_relink = needs_relink


@dataclass(frozen=True)
class RefreshedToken:
    access_token: str
    expires_in: int


def deterministic_google_event_id(
    calendar_id: str,
    actor_sub: str,
    idempotency_key: str,
) -> str:
    """Generate a deterministic Google-compatible event ID (base32hex: [0-9a-v], 5-1024 chars)."""
    digest = hashlib.sha256(
        f"{calendar_id}:{actor_sub}:{idempotency_key}".encode("utf-8")
    ).digest()
    return base64.b32hexencode(digest).decode("ascii").rstrip("=").lower()


class GoogleCalendarClient(Protocol):
    """Protocol abstracting Google Calendar HTTP & OAuth refresh calls for testability."""

    async def refresh_access_token(
        self,
        refresh_token: str,
        client_id: str,
        client_secret: str,
    ) -> RefreshedToken: ...

    async def list_events(
        self,
        *,
        access_token: str,
        calendar_id: str,
        time_min: str,
        time_max: str,
        single_events: bool = True,
    ) -> list[dict[str, Any]]: ...

    async def get_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
    ) -> dict[str, Any] | None: ...

    async def insert_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        body: dict[str, Any],
    ) -> dict[str, Any]: ...

    async def patch_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        body: dict[str, Any],
        if_match: str,
    ) -> dict[str, Any]: ...

    async def delete_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        if_match: str,
    ) -> None: ...


class HttpxGoogleCalendarClient:
    """Async Google Calendar v3 & OAuth2 HTTP client with bounded timeouts."""

    GOOGLE_CALENDAR_BASE = "https://www.googleapis.com/calendar/v3"
    GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

    def __init__(self, timeout_seconds: float = 10.0) -> None:
        self._timeout = httpx.Timeout(timeout_seconds, connect=min(5.0, timeout_seconds))
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    async def refresh_access_token(
        self,
        refresh_token: str,
        client_id: str,
        client_secret: str,
    ) -> RefreshedToken:
        client = self._get_client()
        try:
            resp = await client.post(
                self.GOOGLE_TOKEN_URL,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
        except httpx.TimeoutException as exc:
            raise GoogleUpstreamError(
                "Timed out refreshing Google access token.",
                status_code=503,
                code="GOOGLE_TIMEOUT",
                is_timeout=True,
            ) from exc
        except httpx.RequestError as exc:
            raise GoogleUpstreamError(
                f"Network error refreshing Google token: {exc}",
                status_code=503,
                code="GOOGLE_NETWORK_ERROR",
            ) from exc

        if resp.status_code in (400, 401):
            payload = _safe_json(resp)
            err = str(payload.get("error") or "")
            if err in ("invalid_grant", "unauthorized_client"):
                raise GoogleUpstreamError(
                    "Google OAuth grant expired or was revoked. Please sign in again to relink.",
                    status_code=401,
                    code="GOOGLE_RELINK_REQUIRED",
                    needs_relink=True,
                )
            raise GoogleUpstreamError(
                f"Google token refresh rejected ({resp.status_code}).",
                status_code=401,
                code="GOOGLE_AUTH_FAILED",
                needs_relink=True,
            )

        if resp.status_code >= 500 or resp.status_code == 429:
            raise GoogleUpstreamError(
                "Google OAuth endpoint temporarily unavailable.",
                status_code=503,
                code="GOOGLE_UPSTREAM_UNAVAILABLE",
            )

        data = resp.json()
        return RefreshedToken(
            access_token=data["access_token"],
            expires_in=int(data.get("expires_in", 3500)),
        )

    async def list_events(
        self,
        *,
        access_token: str,
        calendar_id: str,
        time_min: str,
        time_max: str,
        single_events: bool = True,
    ) -> list[dict[str, Any]]:
        client = self._get_client()
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        url = f"{self.GOOGLE_CALENDAR_BASE}/calendars/{_encode_segment(calendar_id)}/events"

        while True:
            params: dict[str, str] = {
                "timeMin": time_min,
                "timeMax": time_max,
                "singleEvents": "true" if single_events else "false",
                "maxResults": "250",
                "showDeleted": "false",
            }
            if single_events:
                params["orderBy"] = "startTime"
            if page_token:
                params["pageToken"] = page_token

            resp = await self._request(
                client,
                "GET",
                url,
                access_token=access_token,
                params=params,
            )
            payload = resp.json()
            items.extend(payload.get("items") or [])
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        return items

    async def get_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
    ) -> dict[str, Any] | None:
        client = self._get_client()
        url = (
            f"{self.GOOGLE_CALENDAR_BASE}/calendars/{_encode_segment(calendar_id)}"
            f"/events/{_encode_segment(event_id)}"
        )
        try:
            resp = await self._request(client, "GET", url, access_token=access_token)
            data = resp.json()
            if data.get("status") == "cancelled":
                return None
            return data
        except GoogleUpstreamError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def insert_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        client = self._get_client()
        url = f"{self.GOOGLE_CALENDAR_BASE}/calendars/{_encode_segment(calendar_id)}/events"
        resp = await self._request(
            client,
            "POST",
            url,
            access_token=access_token,
            json=body,
        )
        return resp.json()

    async def patch_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        body: dict[str, Any],
        if_match: str,
    ) -> dict[str, Any]:
        client = self._get_client()
        url = (
            f"{self.GOOGLE_CALENDAR_BASE}/calendars/{_encode_segment(calendar_id)}"
            f"/events/{_encode_segment(event_id)}"
        )
        resp = await self._request(
            client,
            "PATCH",
            url,
            access_token=access_token,
            json=body,
            extra_headers={"If-Match": if_match},
        )
        return resp.json()

    async def delete_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        if_match: str,
    ) -> None:
        client = self._get_client()
        url = (
            f"{self.GOOGLE_CALENDAR_BASE}/calendars/{_encode_segment(calendar_id)}"
            f"/events/{_encode_segment(event_id)}"
        )
        await self._request(
            client,
            "DELETE",
            url,
            access_token=access_token,
            extra_headers={"If-Match": if_match},
        )

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        access_token: str,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        try:
            resp = await client.request(
                method, url, params=params, json=json, headers=headers
            )
        except httpx.TimeoutException as exc:
            raise GoogleUpstreamError(
                f"Google Calendar request timed out ({method}).",
                status_code=503,
                code="GOOGLE_TIMEOUT",
                is_timeout=True,
            ) from exc
        except httpx.RequestError as exc:
            raise GoogleUpstreamError(
                f"Google Calendar network error ({method}): {exc}",
                status_code=503,
                code="GOOGLE_NETWORK_ERROR",
            ) from exc

        if resp.status_code == 401:
            raise GoogleUpstreamError(
                "Google access token rejected (401).",
                status_code=401,
                code="GOOGLE_TOKEN_EXPIRED",
            )
        if resp.status_code == 403:
            raise GoogleUpstreamError(
                "Google Calendar access forbidden (403). Verify shared calendar permissions.",
                status_code=403,
                code="GOOGLE_FORBIDDEN",
            )
        if resp.status_code == 404:
            raise GoogleUpstreamError(
                "Event or calendar not found in Google Calendar.",
                status_code=404,
                code="EVENT_NOT_FOUND",
            )
        if resp.status_code == 409:
            raise GoogleUpstreamError(
                "Google Calendar resource conflict (409).",
                status_code=409,
                code="GOOGLE_EVENT_CONFLICT",
            )
        if resp.status_code == 412:
            raise GoogleUpstreamError(
                "Event was modified externally in Google Calendar (stale ETag).",
                status_code=412,
                code="STALE_ETAG",
            )
        if resp.status_code == 429 or resp.status_code >= 500:
            raise GoogleUpstreamError(
                f"Google Calendar temporarily unavailable ({resp.status_code}).",
                status_code=503,
                code="GOOGLE_UPSTREAM_UNAVAILABLE",
            )
        if resp.status_code >= 400:
            detail = _safe_json(resp).get("error", {}).get("message", resp.text[:200])
            raise GoogleUpstreamError(
                f"Google Calendar error ({resp.status_code}): {detail}",
                status_code=502,
                code="GOOGLE_BAD_RESPONSE",
            )
        return resp


def _encode_segment(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def _safe_json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}
