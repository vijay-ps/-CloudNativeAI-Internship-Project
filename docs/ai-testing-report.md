# AI Code Evaluation & Testing Report

## 1. Environment & Stack
- **Python**: `3.13.1` (`fastapi`, `pydantic`, `httpx`, `google-cloud-firestore`, `cryptography`, `mcp 1.26.0`, `google-genai 1.69.0`, `pytest 9.0.2`)
- **Frontend**: `Node v22.13.0`, `Next.js 15.1.6`, `React 19.0.0`, `TypeScript 5.7.3`, `@fullcalendar/react 6.1.15` (`timegrid`, `interaction`, `luxon3`)
- **AI Coding Assistant**: Antigravity (Gemini)

---

## 2. AI Assistance & Prompting Summary
1. **Backend Architecture & Conflict Engine**: Prompted for a pure-function timezone-aware conflict engine (`backend/calendar/conflict.py`) enforcing RFC3339+IANA validation, half-open overlap semantics, working-hours subtraction (`[09:00, 18:00)` in `Asia/Kolkata`), and transactional Firestore coordination (`backend/storage/firestore_store.py`) keeping all Google HTTP calls outside transaction callbacks.
2. **Next.js Manual Scheduler UI**: Prompted for a strict manual calendar UI (`frontend/src/components/CalendarApp.tsx`, `EventEditorModal.tsx`) with `/api/backend/*` rewrites, 5-second active-tab polling, ETag (`If-Match`) stale revision recovery, and zero frontend AI chat widgets.
3. **Google Gemini API & Remote Streamable HTTP MCP**: Prompted to replace Claude Desktop (`stdio`) with a stateless Streamable HTTP `/mcp` server (`mcp_server/http_server.py`), per-user bearer token forwarding, `.agents/skills/shared-calendar/SKILL.md`, and a `google-genai` multi-turn agent (`mcp_server/gemini_agent.py`).

---

## 3. Verified Defects Found During Build, Testing & Live Runs

### Defect 1: Firestore Client Initialized at Module Import Time
- **Symptom**: Running `pytest` without live GCP ADC failed during collection with `google.auth.exceptions.DefaultCredentialsError` because `FirestoreStorage.__init__` instantiated `firestore.AsyncClient` at import time.
- **Fix**: Made `FirestoreStorage._db` a lazy `@property` initialized on first database access (`backend/storage/firestore_store.py`).
- **Verification**: All 21 pytest cases collect and pass with `InMemoryStorage`.

### Defect 2: Alternative Slot Ranking Clustered in the Same Contiguous Gap
- **Symptom**: On the PDF worked case (User A booked `14:30-15:30 IST`, User B attempts `14:00-15:00 IST`), sorting all 15-minute grid slots by distance returned `13:30-14:30` and `13:15-14:15` instead of `13:30-14:30` and `15:30-16:30`.
- **Fix**: Updated `suggest_same_day_alternatives()` in `backend/calendar/conflict.py` to select the closest candidate from each distinct contiguous free gap first, then fill non-overlapping slots, falling back to shifted/gap-edge starts only when `< 2` non-overlapping fits exist.
- **Verification**: `test_worked_case_alternatives_1330_and_1530`, `test_alternatives_exclude_elapsed_starts_and_use_gap_edge_fallback`, and `test_alternatives_zero_or_one_fit_when_day_full` pass.

### Defect 3: FastAPI `HTTPException` Wrapped Error Codes Under `detail`
- **Symptom**: `test_token_refresh_and_revoked_relink` revealed `HTTPException` returned `{"detail": {"code": "GOOGLE_RELINK_REQUIRED", ...}}` instead of top-level `{code, message, requestId}`.
- **Fix**: Added `@app.exception_handler(HTTPException)` in `backend/app.py` to normalize all error responses uniformly.
- **Verification**: `test_token_refresh_and_revoked_relink` and `test_me_and_auth_enforcement` pass.

### Defect 4: `GOOGLE_APPLICATION_CREDENTIALS` Not Exported by `pydantic-settings`
- **Symptom**: Setting `GOOGLE_APPLICATION_CREDENTIALS=firestore-service-account.json` inside `.env` was loaded into `Settings` but not exported to `os.environ`, so `google.auth.default()` could miss it during standalone `uvicorn` startup.
- **Fix**: Added `google_application_credentials` to `Settings` (`backend/config.py`) and passed it explicitly to `service_account.Credentials.from_service_account_file(...)` inside `FirestoreStorage` (`backend/storage/firestore_store.py`).
- **Verification**: Verified live `FirestoreStorage.ping()` against GCP project `cloudnative-516617` (`True`).

### Defect 5: 1-Second Clock Skew Rejected Valid Google OAuth ID Tokens
- **Symptom**: Live Google OAuth callback failed with `401 INVALID_ID_TOKEN: Token used too early, 1796320019 < 1796320020`.
- **Fix**: Passed `clock_skew_in_seconds=10` to `google.oauth2.id_token.verify_oauth2_token(...)` in `backend/auth/security.py`.
- **Verification**: Live Google OAuth login succeeded for both User A (`vijaykrish2123@gmail.com`) and User B (`vijay.ps2022@vitstudent.ac.in`), persisting encrypted refresh tokens in Firestore.

### Defect 6: Gemini Model `404` & Transient `503 UNAVAILABLE` During Live Voice Turn
- **Symptom**: `gemini-2.5-flash` returned `404 NOT_FOUND` on the test API key, and `gemini-3.5-flash-lite` occasionally returned transient `503 UNAVAILABLE` during multi-turn conflict resolution.
- **Fix**: Switched default model to `gemini-3.5-flash-lite` and added transient `503`/`429` retry + automatic fallback (`gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite` -> `gemini-3-flash-preview`) preserving chat history in `mcp_server/gemini_agent.py`.
- **Verification**: `test_gemini_agent_retries_and_falls_back_on_503` passes and live `gemini-3.5-flash-lite` API check returned `OK`.

### Defect 7: `backend/calendar/` Shadowing Python Stdlib `calendar` in Standalone Root Mode
- **Symptom**: Simulating Vercel Root Directory = `backend/` caused `httpx` -> `http.cookiejar` -> `from calendar import timegm` to fail with `ImportError` because `backend/calendar/` was on `sys.path[0]`.
- **Fix**: Added a startup `sys.path` guard + package alias shim at the top of `backend/app.py` (and `mcp_server/http_server.py`).
- **Verification**: Tested importing both `cd backend && python -c "import app"` and root `python -c "import backend.app"`.

---

## 4. Actual Test Commands & Results (Observed Locally)

| Check | Command | Observed Result |
| --- | --- | --- |
| Backend & MCP unit/integration tests | `python -m pytest backend/tests mcp_server/tests -v` | **21 passed** in 3.43s (using `InMemoryStorage` and `FakeGoogleCalendarClient`) |
| Standalone root-dir import check | `cd backend && python -c "import app"` | **Passed** (`Shared Google Calendar Scheduling API`) |
| Live Firestore + MCP + Google Calendar smoke test | `whoami` & `list_events` via `http://127.0.0.1:8001/mcp` | **Passed** for both User A and User B against live Google Calendar |
| Live Gemini voice add + cross-user conflict | `python -m mcp_server.gemini_agent --env-file .env.user_a` | **Observed** User A booking + conflict detection against User B (`8:00 AM–1:00 PM`) with 2 API alternatives |
| Frontend TypeScript check | `cd frontend && npx tsc --noEmit` | **Passed** (exit code 0) |
| Frontend lint | `cd frontend && npm run lint` | **Passed** (`✔ No ESLint warnings or errors`) |
| Frontend production build | `cd frontend && npm run build` | **Passed** (`✓ Compiled successfully`) |

---

## 5. Known Limitations & Pending Deployment Checks
- **Vercel Production Deployment & Latency**: Local services (`127.0.0.1:8000`, `127.0.0.1:8001`, `localhost:3000`) are verified; live Vercel HTTPS URLs and cold/warm `/events` latency benchmarks are pending Vercel login and deployment.
- **Playwright Browser Walkthrough**: Frontend UI auth & event rendering were verified manually in browser profiles; an automated Playwright two-browser script is not included (Playwright is not installed in this environment).
