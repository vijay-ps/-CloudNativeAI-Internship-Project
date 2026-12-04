# Reviewer Access Guide

**Important Security Policy:** Per assessment security requirements, no Google account passwords, OAuth refresh tokens, or API keys are included in this repository or submitted separately.

## Option 1: Instant 1-Click Demo Reviewer Mode (Read-Only)
1. Open https://shared-calendar-web-alpha.vercel.app.
2. Click **View as Demo Reviewer (Read-Only)** right below **Sign in with Google**.
3. This creates an `HttpOnly` read-only session (`role = "readonly"`, zero Gmail passwords or tokens exposed) to inspect live events on `Shared Scheduler Demo`, timezone conversions, ownership badges, and automatic 5-second sync against Google Calendar. All write endpoints (`POST`/`PATCH`/`DELETE`) are strictly blocked (`403`).

## Option 2: Approved Read-Only Google OAuth Test User (Optional)
1. Provide a reviewer Gmail address.
2. The project owner adds the reviewer's Gmail address to:
   - GCP Console **OAuth Consent Screen -> Test Users**
   - `READONLY_USER_EMAILS` environment variable on the Vercel backend
   - Shared Google Calendar viewer list (*See all event details*)
3. Open the live Vercel frontend URL (https://shared-calendar-web-alpha.vercel.app) and click **Sign in with Google**.

## Option 3: Multi-User Verification
Full interactive two-user write behavior (User A & User B adding, editing, deleting, triggering cross-user 409 conflicts, and resolving via Gemini API + MCP) is verified through:
- Automated integration tests in `backend/tests/test_api_and_recovery.py` and `mcp_server/tests/test_mcp_and_gemini.py`
- The split-screen narrated video walkthrough (`docs/demo-script.md`) showing Google Gemini API, Official Google Calendar, and the Vercel UI updating simultaneously.
