from __future__ import annotations

import uuid
from typing import Any

import httpx


class SchedulingApiClient:
    """Narrow async HTTP client calling the FastAPI scheduling service."""

    def __init__(
        self,
        *,
        base_url: str,
        bearer_token: str,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.bearer_token = bearer_token
        self.timeout_seconds = timeout_seconds
        self.transport = transport

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.bearer_token}",
            "Accept": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout_seconds,
            transport=self.transport,
        ) as client:
            resp = await client.request(
                method,
                path,
                params=params,
                json=json_body,
                headers=self._headers(extra_headers),
            )
            if resp.status_code == 204:
                return 204, None
            try:
                data = resp.json()
            except Exception:
                data = {"code": f"HTTP_{resp.status_code}", "message": resp.text}
            return resp.status_code, data

    async def whoami(self) -> dict[str, Any]:
        status, data = await self._request("GET", "/me")
        if status >= 400:
            return {"status": "error", "httpStatus": status, "error": data}
        return {"status": "ok", **data}

    async def list_events(
        self,
        *,
        from_ts: str,
        to_ts: str,
        display_zone: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {"from": from_ts, "to": to_ts}
        if display_zone:
            params["displayZone"] = display_zone
        status, data = await self._request("GET", "/events", params=params)
        if status >= 400:
            return {"status": "error", "httpStatus": status, "error": data}
        return {"status": "ok", **data}

    async def create_event(
        self,
        *,
        title: str,
        start: str,
        end: str,
        time_zone: str,
        description: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        key = idempotency_key or f"mcp-create-{uuid.uuid4()}"
        status, data = await self._request(
            "POST",
            "/events",
            json_body={
                "title": title,
                "start": start,
                "end": end,
                "timeZone": time_zone,
                "description": description,
            },
            extra_headers={"Idempotency-Key": key},
        )
        if status == 201:
            return {"status": "created", "event": data}
        if status == 409 and isinstance(data, dict) and data.get("code") == "SCHEDULE_CONFLICT":
            return {"status": "conflict", **data}
        return {"status": "error", "httpStatus": status, "error": data}

    async def update_event(
        self,
        *,
        event_id: str,
        if_match: str,
        title: str | None = None,
        start: str | None = None,
        end: str | None = None,
        time_zone: str | None = None,
        description: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        key = idempotency_key or f"mcp-patch-{uuid.uuid4()}"
        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        if start is not None:
            body["start"] = start
        if end is not None:
            body["end"] = end
        if time_zone is not None:
            body["timeZone"] = time_zone
        if description is not None:
            body["description"] = description

        status, data = await self._request(
            "PATCH",
            f"/events/{event_id}",
            json_body=body,
            extra_headers={"If-Match": if_match, "Idempotency-Key": key},
        )
        if status == 200:
            return {"status": "updated", "event": data}
        if status == 409 and isinstance(data, dict) and data.get("code") == "SCHEDULE_CONFLICT":
            return {"status": "conflict", **data}
        return {"status": "error", "httpStatus": status, "error": data}

    async def delete_event(
        self,
        *,
        event_id: str,
        if_match: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        key = idempotency_key or f"mcp-delete-{uuid.uuid4()}"
        status, data = await self._request(
            "DELETE",
            f"/events/{event_id}",
            extra_headers={"If-Match": if_match, "Idempotency-Key": key},
        )
        if status == 204:
            return {"status": "deleted", "eventId": event_id}
        return {"status": "error", "httpStatus": status, "error": data}
