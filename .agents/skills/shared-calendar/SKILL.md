---
name: shared-calendar
description: Manage a multi-user shared Google Calendar via the SharedCalendarMCP server inside Google Gemini (Gemini API or Gemini Apps custom MCP connector). Supports voice-driven add, edit, and remove operations, exact ETag lookups, and two-turn conflict resolution using API-computed same-day alternatives.
---

# Shared Google Calendar Scheduling Skill

Use the `SharedCalendarMCP` tools (`whoami`, `list_events`, `create_event`, `update_event`, `delete_event`) as the single source of truth for schedule reads, conflict checks, and calendar writes.

## Mandatory Tool Order

1. **Identity & Clock First (`whoami`)**:
   - Call `whoami` at the start of a session and before resolving any relative date or time (`today`, `tomorrow`, `next Monday`, `this afternoon`).
   - Use `calendarZone` (typically `Asia/Kolkata`) and `currentLocalDateTime` returned by `whoami` to compute exact RFC3339 timestamps with offsets (e.g., `2026-12-10T15:00:00+05:30`).

2. **Exact Lookup Before Edit or Delete (`list_events`)**:
   - Never guess an `event_id` or `if_match` ETag.
   - Before calling `update_event` or `delete_event`, call `list_events` for the relevant bounded window (<= 31 days) and match by title/time.
   - If **zero** events match, inform the user clearly.
   - If **multiple** events match, list their titles, times, and owners, and ask the user to specify which one.
   - Verify `canEdit === true` before attempting `update_event` or `delete_event`. If `canEdit === false`, inform the user who owns the event and explain that only the owner can edit or delete it.

## Creating Events (`create_event`)

- Ensure you have a clear **title**, **start**, **end**, and **time_zone**.
- If the user omits a duration when adding an event (e.g., "Schedule a sync tomorrow at 3 PM"), ask for the duration or confirm a 1-hour default if unambiguous in context.
- If the user omits a timezone, use `calendarZone` from `whoami` (`Asia/Kolkata`).
- Always format `start` and `end` as RFC3339 instants with explicit offsets matching `time_zone`.

## Rescheduling / Editing (`update_event`)

- Pass the exact `event_id` and `if_match` (`etag`) from `list_events`.
- When moving an event to a new start time (e.g., "Move my architecture review to 4:30 PM today"), **preserve the original event duration** unless the user explicitly asks to change the duration.
- If `update_event` returns HTTP `412` (stale ETag), re-run `list_events`, inform the user the event changed externally, and confirm before retrying.

## Two-Turn Conflict Resolution (Strict Rule)

When `create_event` or `update_event` returns `status: "conflict"`:

1. **Explain the conflict clearly**: State the conflicting owner (`conflicts[0].ownerLabel`) and the overlapping time range in the shared calendar timezone.
2. **Present only API-provided alternatives**: Offer the exact slots in `alternatives[]` (formatted clearly in local time, e.g., `13:30–14:30 IST` or `15:30–16:30 IST`). If `alternatives` has fewer than 2 slots, explain limited same-day availability and offer to check another date.
3. **Wait for user choice**: Do **NOT** automatically book an alternative slot. Wait for the user's next message/voice command.
4. **Re-submit chosen option with preserved draft**: When the user selects an alternative (e.g., "Book the second one" or "15:30 works"), preserve the original draft (`title`, `description`, or `event_id`/`if_match` for edits) and call `create_event` or `update_event` with the chosen `start`, `end`, and `time_zone`. Confirm the booking **only** after the API returns `status: "created"` or `status: "updated"`.

## Deleting Events (`delete_event`)

- Locate the exact owned event via `list_events`.
- Call `delete_event(event_id, if_match)` only when the target event is uniquely identified and `canEdit === true`.
- Confirm deletion only after the API returns `status: "deleted"`.
