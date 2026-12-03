---
name: shared-calendar
description: Manage a multi-user shared Google Calendar via the SharedCalendarMCP server inside Google Gemini (Gemini API or Gemini Apps custom MCP connector). Supports voice-driven add, edit, and remove operations, exact ETag lookups, and two-turn conflict resolution using API-computed same-day alternatives.
---

# Shared Google Calendar Scheduling Skill

See [SKILL.md](../../.agents/skills/shared-calendar/SKILL.md) for the canonical Gemini Skill specification (kept synchronized for hosts reading either `.agents/skills/` or `skills/`).

## Mandatory Tool Order

1. Call `whoami` first at session start and before resolving any relative date (`today`, `tomorrow`).
2. Call `list_events` before `update_event` or `delete_event` to obtain exact `event_id` and `if_match` (`etag`). Ask for clarification if multiple events match, and never modify events where `canEdit === false`.
3. When `create_event` or `update_event` returns `status: "conflict"`, report `conflicts[0].ownerLabel` and the overlapping range, present the API-provided `alternatives[]`, wait for the user's explicit selection, and re-submit the preserved draft to the API.
4. Never fabricate availability or auto-book an alternative slot without user confirmation.
