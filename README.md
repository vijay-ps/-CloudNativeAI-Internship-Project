# Shared Google Calendar System (FastAPI + Next.js + Google Gemini API & Streamable HTTP MCP)

A multi-user Shared Google Calendar application with real-time timezone-aware conflict detection, deterministic same-day alternative slot computation, transactional Firestore write coordination, a Next.js/FullCalendar scheduling web app on Vercel, and a **Google Gemini API + Remote Streamable HTTP MCP** integration.

> **Strict UI Boundary:** The Next.js web application contains **zero** AI chatbots, prompt boxes, or LLM widgets. It is strictly a visual shared calendar and manual event scheduler. All natural-language and voice scheduling runs through **Google Gemini** (`google-genai` Gemini API client or Gemini Apps connected to `/mcp`) using the `shared-calendar` skill.

## Live Vercel Deployments
- **Frontend Web App**: https://shared-calendar-web-alpha.vercel.app
  - Includes **View as Demo Reviewer (Read-Only)** on the sign-in card for instant 1-click read-only inspection (no Google password or OAuth test-user wait required), alongside **Sign in with Google** for User A & User B.
- **Backend Scheduling API**: https://shared-calendar-api.vercel.app
- **Remote Streamable HTTP MCP Server**: https://shared-calendar-mcp.vercel.app/mcp

---

## Architecture

```
+-----------------------------------+      +----------------------------------------+
|  Next.js Calendar UI (Vercel)     |      |  Google Gemini API / Gemini Apps       |
|  Users A & B • FullCalendar       |      |  Voice Typing (Win+H) -> SKILL.md      |
|  Rewrites /api/backend/*          |      |  -> Streamable HTTP /mcp               |
+-----------------+-----------------+      +-------------------+--------------------+
                  |                                            |
                  |  HttpOnly Cookie + Origin                  |  Per-user Bearer Token
                  v                                            v
+-----------------------------------------------------------------------------------+
|                        FastAPI Scheduling API (Vercel)                            |
|   Google OAuth2 (PKCE) • Half-Open Conflict Engine • Idempotency & ETag Checks    |
+------------------------+-------------------------------------+--------------------+
                         |                                     |
                         v                                     v
           +---------------------------+         +----------------------------------+
           |   Google Calendar API     |         |         Cloud Firestore          |
           | Authoritative event store |         | users, sessions, mcp_keys,       |
           | (shared secondary cal)    |         | event_meta, conflicts,           |
           +---------------------------+         | operations, calendar_locks       |
                                                 +----------------------------------+
```

---

## Repository Layout

- `backend/` — FastAPI scheduling service (`app.py`, `config.py`, `models.py`, `auth/security.py`, `scheduling/conflict.py`, `scheduling/google_client.py`, `scheduling/service.py`, `storage/firestore_store.py`, `storage/memory_store.py`, `scripts/provision_mcp_key.py`, `tests/`)
- `frontend/` — Next.js 15 + React 19 + TypeScript + FullCalendar day/week scheduling UI (`src/components/CalendarApp.tsx`, `src/components/EventEditorModal.tsx`, `src/lib/api.ts`, `src/lib/timezone.ts`, `next.config.ts`)
- `mcp_server/` — Shared MCP tool module (`tools.py`, `client.py`), stateless Streamable HTTP `/mcp` ASGI server (`http_server.py`, `vercel.json`), and interactive **Google Gemini API** agent (`gemini_agent.py`)
- `.agents/skills/shared-calendar/SKILL.md` & `skills/shared-calendar/SKILL.md` — Gemini Skill specification
- `docs/` — AI Code Evaluation & Testing Report, 4m45s Split-Screen Demo Script, and Reviewer Access Guide
- `.github/workflows/ci.yml` — CI pipeline for backend tests, MCP tests, frontend lint, typecheck, and build

---

## Quickstart (Local Development)

### 1. Google Cloud & Shared Calendar Setup
1. User A creates a secondary Google Calendar (e.g. **Shared Scheduler Demo**) in `Asia/Kolkata`, shares it with User B with **Make changes to events** permission, and copies the Calendar ID (`...@group.calendar.google.com`).
2. Create a GCP Project (no billing card required for Standard Tier Google Calendar API), enable **Google Calendar API**, configure an **External** OAuth consent screen in **Testing** mode, and add User A and User B as **Test Users**.
3. Create a **Web application** OAuth 2.0 Client and register redirect URIs:
   - Local: `http://localhost:8000/auth/google/callback`
   - Production: `https://<your-frontend>.vercel.app/api/backend/auth/google/callback`
4. Provision a Cloud Firestore database and create a service account with Firestore permissions.

### 2. Environment Configuration
Copy `.env.example` to `.env` and fill in your credentials (never commit `.env`):
```bash
cp .env.example .env
```
Generate a Fernet `TOKEN_ENCRYPTION_KEY`:
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### 3. Run the FastAPI Backend
```bash
pip install -r backend/requirements.txt
uvicorn backend.app:app --reload --port 8000
```
Have User A and User B each sign in once via `http://localhost:8000/auth/google/start` (or via the frontend Sign-In button) so their encrypted refresh tokens are stored in Firestore.

### 4. Run the Next.js Frontend
```bash
cd frontend
npm install
npm run dev
```
Open `http://localhost:3000`. All API requests proxy through `/api/backend/*`.

### 5. Provision Per-User MCP Keys & Connect Claude Desktop or Gemini
Generate separate hashed MCP bearer tokens for User A and User B:
```bash
python -m backend.scripts.provision_mcp_key --email usera@gmail.com --label "User A MCP"
python -m backend.scripts.provision_mcp_key --email userb@gmail.com --label "User B MCP"
```

#### Option A: Claude Desktop (Recommended for Demo)
Point `claude_desktop_config.json` to `mcp_server/stdio_bridge.py` (bridges Claude Desktop `stdio` directly to `https://shared-calendar-mcp.vercel.app/mcp`) or `npx -y mcp-remote`:
```json
{
  "mcpServers": {
    "shared-calendar": {
      "command": "python",
      "args": ["-m", "mcp_server.stdio_bridge", "--env-file", ".env.user_a"],
      "env": { "PYTHONPATH": "." }
    }
  }
}
```
*(Or on any second machine without cloning the repo, use `npx -y mcp-remote https://shared-calendar-mcp.vercel.app/mcp --header "Authorization:${AUTH_HEADER}"` with `AUTH_HEADER="Bearer <MCP_API_KEY>"`.)*

#### Option B: Streamable HTTP `/mcp` + Gemini API Agent
Start the Streamable HTTP MCP server locally (or use `https://shared-calendar-mcp.vercel.app/mcp`):
```bash
pip install -r mcp_server/requirements.txt
uvicorn mcp_server.http_server:app --reload --port 8001
```
Run two separate **Google Gemini API** voice/chat terminals (User A and User B) and focus each window with Windows Voice Typing (`Win+H`):
```bash
# Terminal 1 (User A)
python -m mcp_server.gemini_agent --env-file .env.user_a

# Terminal 2 (User B)
python -m mcp_server.gemini_agent --env-file .env.user_b
```
*(Or pass `--mcp-url`, `--mcp-key`, `--gemini-key`, and `--model` directly; defaults to `gemini-3.5-flash-lite` with automatic fallback to `gemini-3.1-flash-lite` and `gemini-3-flash-preview`.)*
```

---

## Automated Verification

```bash
# Backend & MCP / Gemini integration tests
python -m pytest backend/tests mcp_server/tests -v

# Frontend lint, typecheck, and production build
cd frontend
npm run lint
npx tsc --noEmit
npm run build
```

---

## Deployment Notes (Vercel)

1. **Backend Project (`backend/`)**: Deploy as a Vercel Python project using `backend/vercel.json`. Set all backend environment variables (`FRONTEND_ORIGIN`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`, `SHARED_CALENDAR_ID`, `FIRESTORE_PROJECT_ID`, `FIRESTORE_CREDENTIALS_JSON`, `TOKEN_ENCRYPTION_KEY`, `APP_SECRET_SALT`, `ALLOWED_USER_EMAILS`, `USER_LABELS_JSON`).
2. **Frontend Project (`frontend/`)**: Deploy as a separate Vercel Next.js project. Set `BACKEND_INTERNAL_URL` to your deployed backend HTTPS URL (server-side only; never prefixed with `NEXT_PUBLIC_`).
3. **Cloud MCP Endpoint (`mcp_server/`)**: Deploy `mcp_server/http_server.py` (using `mcp_server/vercel.json` or Cloud Run/Railway) with `API_BASE_URL` pointing to your deployed backend HTTPS URL, then point `MCP_SERVER_URL` (or Gemini Apps remote MCP connector) to `https://<your-mcp-host>/mcp`.
