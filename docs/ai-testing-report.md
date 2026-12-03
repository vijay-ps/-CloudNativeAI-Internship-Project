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

## 3. Verified Defects Found During Build & Testing

### Defect 1: Firestore Client Initialized at Module Import Time
- **Symptom**: Running `pytest` before configuring live GCP credentials failed during test collection with `google.auth.exceptions.DefaultCredentialsError` because `backend/app.py` invoked `create_app()` at import time and `FirestoreStorage.__init__` immediately called `firestore.AsyncClient(...)`.
- **Fix**: Made `FirestoreStorage._db` a lazy `@property` initialized on first database access (`backend/storage/firestore_store.py`), allowing clean test collection and fast cold imports.
- **Verification**: All 19 pytest cases collect and pass without requiring live GCP ADC in unit/integration mode.

### Defect 2: Alternative Slot Ranking Clustered in the Same Contiguous Gap
- **Symptom**: For the PDF worked case (User A booked `14:30-15:30 IST`, User B attempts `14:00-15:00 IST`), a naive `(abs(start - requested_start), start)` sort over all 15-minute grid slots returned `13:30-14:30` and `13:15-14:15` (45 minutes overlapping) instead of `13:30-14:30` and `15:30-16:30`.
- **Fix**: Updated `suggest_same_day_alternatives()` in `backend/calendar/conflict.py` to select the closest candidate from each distinct contiguous free gap first, then fill from non-overlapping remaining slots, and only fall back to shifted/gap-edge starts when fewer than 2 non-overlapping fits exist.
- **Verification**: `test_worked_case_alternatives_1330_and_1530`, `test_alternatives_exclude_elapsed_starts_and_use_gap_edge_fallback`, and `test_alternatives_zero_or_one_fit_when_day_full` all pass.

### Defect 3: FastAPI `HTTPException` Wrapped Error Codes Under `detail`
- **Symptom**: `test_token_refresh_and_revoked_relink` caught a contract mismatch where `ServiceError` returned `{code, message, requestId}` at top level, while `HTTPException` returned `{"detail": {"code": "GOOGLE_RELINK_REQUIRED", ...}}`.
- **Fix**: Added `@app.exception_handler(HTTPException)` in `backend/app.py` to normalize all HTTP errors into the unified `{code, message, requestId}` schema.
- **Verification**: `test_token_refresh_and_revoked_relink` and `test_me_and_auth_enforcement` pass.

### Defect 4: Async Event Loop Nesting & `ClientSession` Spec in MCP Tests
- **Symptom**: Initial MCP integration tests called `asyncio.run(...)` inside `@pytest.mark.asyncio` and passed a `SimpleNamespace` instead of a `ClientSession` spec to `types.GenerateContentConfig`.
- **Fix**: Converted test setup `_build_backend_and_mcp()` to `async` and used `MagicMock(spec=ClientSession)` in `mcp_server/tests/test_mcp_and_gemini.py`.
- **Verification**: Full Streamable HTTP `/mcp` handshake, `tools/list`, two-user conflict/book/edit/delete workflow, and `GeminiCalendarAgent` initialization tests pass.

---

## 4. Actual Test Commands & Results (Observed Locally)

| Check | Command | Observed Result |
| --- | --- | --- |
| Backend & MCP unit/integration tests | `python -m pytest backend/tests mcp_server/tests -v` | **19 passed** in 3.26s (using `InMemoryStorage` and `FakeGoogleCalendarClient`) |
| Frontend lint | `cd frontend && npm run lint` | **Passed** (`✔ No ESLint warnings or errors`) |
| Frontend TypeScript check | `cd frontend && npx tsc --noEmit` | **Passed** (exit code 0) |
| Frontend production build | `cd frontend && npm run build` | **Passed** (`✓ Compiled successfully`, static pages generated) |

---

## 5. Known Limitations & Pending Live Acceptance Checks
- Automated tests run against `InMemoryStorage` and `FakeGoogleCalendarClient` rather than live GCP OAuth, live Google Calendar, live Firestore, and live Gemini API network endpoints.
- Live acceptance checks (Google OAuth login for User A & User B, Firestore persistence, Vercel deployment cold/warm `/events` latency measurements, and live Windows Voice Typing `Win+H` inside `mcp_server/gemini_agent.py`) must be executed and recorded after configuring `.env` and deploying to Vercel.
