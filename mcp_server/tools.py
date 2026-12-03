from __future__ import annotations

from typing import Any, Callable

from mcp.server.fastmcp import FastMCP

from mcp_server.client import SchedulingApiClient

MCP_INSTRUCTIONS = (
    "Shared Google Calendar scheduling tools for User A and User B. "
    "Always call whoami first at the start of a session or when handling relative dates "
    "like 'today' or 'tomorrow'. Always call list_events before update_event or delete_event "
    "to obtain the exact event id and current etag, and ask for clarification if multiple "
    "events match. Never invent availability or auto-book an alternative slot without the "
    "user's explicit confirmation after a conflict."
)


def register_calendar_tools(
    mcp: FastMCP,
    get_client: Callable[[], SchedulingApiClient],
) -> None:
    """Register the five shared-calendar scheduling tools on a FastMCP instance."""

    @mcp.tool(
        name="whoami",
        description=(
            "Return the currently linked Google user, role, shared calendar name, "
            "calendar timezone, and current local date/time. Call this first at the "
            "start of a session or before resolving relative dates like today/tomorrow."
        ),
    )
    async def whoami() -> dict[str, Any]:
        return await get_client().whoami()

    @mcp.tool(
        name="list_events",
        description=(
            "Fetch events in a bounded window (<= 31 days) from the shared calendar, "
            "returning event IDs, ETags, ownerLabel, canEdit, start, end, title, and "
            "description. Optionally filter by title_query (case-insensitive substring). "
            "Use this before update_event or delete_event; if multiple events match, ask "
            "the user to clarify which one."
        ),
    )
    async def list_events(
        from_ts: str,
        to_ts: str,
        display_zone: str | None = None,
        title_query: str | None = None,
    ) -> dict[str, Any]:
        res = await get_client().list_events(
            from_ts=from_ts,
            to_ts=to_ts,
            display_zone=display_zone,
        )
        if res.get("status") == "ok" and title_query:
            needle = title_query.strip().lower()
            events = [
                ev
                for ev in res.get("events", [])
                if needle in str(ev.get("title", "")).lower()
            ]
            res["events"] = events
            res["filteredByTitle"] = title_query
        return res

    @mcp.tool(
        name="create_event",
        description=(
            "Create an event on the shared Google Calendar. Requires explicit title, "
            "start (RFC3339 with offset, e.g. 2026-12-10T14:00:00+05:30), "
            "end (RFC3339 with offset), and IANA time_zone (e.g. Asia/Kolkata). "
            "Returns status='created' with the saved event, or status='conflict' with "
            "conflicts[{eventId, ownerLabel, start, end}] and same-day alternatives[]. "
            "Never book an alternative without presenting the options and waiting for the user."
        ),
    )
    async def create_event(
        title: str,
        start: str,
        end: str,
        time_zone: str = "Asia/Kolkata",
        description: str = "",
    ) -> dict[str, Any]:
        return await get_client().create_event(
            title=title,
            start=start,
            end=end,
            time_zone=time_zone,
            description=description,
        )

    @mcp.tool(
        name="update_event",
        description=(
            "Update or reschedule an owned event using its exact event_id and current "
            "if_match ETag (obtained from list_events). Only supply fields that change. "
            "When moving an event, preserve its original duration unless the user specifies "
            "a new duration. Returns status='updated', status='conflict' with alternatives, "
            "or an error (e.g. 403 if not owner, 412 if stale ETag)."
        ),
    )
    async def update_event(
        event_id: str,
        if_match: str,
        title: str | None = None,
        start: str | None = None,
        end: str | None = None,
        time_zone: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        return await get_client().update_event(
            event_id=event_id,
            if_match=if_match,
            title=title,
            start=start,
            end=end,
            time_zone=time_zone,
            description=description,
        )

    @mcp.tool(
        name="delete_event",
        description=(
            "Delete a uniquely identified owned event using its exact event_id and current "
            "if_match ETag (obtained from list_events). Ask for clarification if multiple "
            "events match the user's description."
        ),
    )
    async def delete_event(event_id: str, if_match: str) -> dict[str, Any]:
        return await get_client().delete_event(event_id=event_id, if_match=if_match)
