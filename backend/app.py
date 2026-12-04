from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

# Support Vercel deployments where Root Directory is set to `backend/`.
_backend_dir = Path(__file__).resolve().parent
if importlib.util.find_spec("backend") is None:
    _pkg = types.ModuleType("backend")
    _pkg.__path__ = [str(_backend_dir)]
    sys.modules["backend"] = _pkg

import logging
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from backend.auth.security import (
    DEMO_REVIEWER_SUB,
    create_google_login_url,
    exchange_and_verify_google_code,
    get_valid_google_access_token,
    hash_token,
    resolve_actor,
    validate_mutation_origin,
)
from backend.scheduling.google_client import GoogleCalendarClient, HttpxGoogleCalendarClient
from backend.scheduling.service import CalendarService, ServiceError
from backend.config import Settings, get_settings
from backend.models import (
    ActorContext,
    DeepHealthResponse,
    ErrorResponse,
    EventCreateRequest,
    EventsListResponse,
    EventUpdateRequest,
    HealthResponse,
    MeResponse,
    NormalizedEvent,
    ScheduleConflictDetail,
)
from backend.storage.base import SessionRecord, StorageBackend
from backend.storage.firestore_store import FirestoreStorage
from backend.storage.memory_store import InMemoryStorage

logger = logging.getLogger("shared_calendar.api")
if not logger.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def create_storage(settings: Settings) -> StorageBackend:
    if settings.storage_backend == "memory":
        return InMemoryStorage()
    return FirestoreStorage(
        project_id=settings.firestore_project_id,
        credentials_json=settings.firestore_credentials_json,
        credentials_path=settings.google_application_credentials,
    )


def create_app(
    *,
    settings: Settings | None = None,
    storage: StorageBackend | None = None,
    google_client: GoogleCalendarClient | None = None,
    clock: Any = None,
) -> FastAPI:
    cfg = settings or get_settings()
    store = storage or create_storage(cfg)
    gclient = google_client or HttpxGoogleCalendarClient(
        timeout_seconds=cfg.google_timeout_seconds
    )
    service = CalendarService(
        settings=cfg,
        storage=store,
        google_client=gclient,
        clock=clock,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if hasattr(gclient, "aclose"):
            await gclient.aclose()

    app = FastAPI(
        title="Shared Google Calendar Scheduling API",
        version="1.0.0",
        description=(
            "Single scheduling authority synchronizing a shared Google Calendar, "
            "timezone-aware conflict engine, and Firestore persistence for both the "
            "Next.js UI and Google Gemini MCP integrations."
        ),
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.storage = store
    app.state.google_client = gclient
    app.state.calendar_service = service

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[cfg.frontend_origin],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "If-Match",
            "X-Request-Id",
        ],
    )

    @app.middleware("http")
    async def request_logging_middleware(request: Request, call_next):
        req_id = request.headers.get("x-request-id") or f"req_{uuid.uuid4().hex[:16]}"
        request.state.request_id = req_id
        started = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        response.headers["X-Request-Id"] = req_id
        response.headers["Cache-Control"] = "no-store"
        logger.info(
            "request_id=%s method=%s path=%s status=%s duration_ms=%s",
            req_id,
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
        )
        return response

    @app.exception_handler(ServiceError)
    async def handle_service_error(request: Request, exc: ServiceError):
        req_id = getattr(request.state, "request_id", f"req_{uuid.uuid4().hex[:16]}")
        payload = exc.body or {
            "code": exc.code,
            "message": exc.message,
            "requestId": req_id,
        }
        return JSONResponse(status_code=exc.status_code, content=payload)

    @app.exception_handler(HTTPException)
    async def handle_http_exception(request: Request, exc: HTTPException):
        req_id = getattr(request.state, "request_id", f"req_{uuid.uuid4().hex[:16]}")
        if isinstance(exc.detail, dict):
            payload = {
                "code": exc.detail.get("code", "HTTP_ERROR"),
                "message": exc.detail.get("message", "Request failed."),
                "requestId": req_id,
            }
        else:
            payload = {
                "code": "HTTP_ERROR",
                "message": str(exc.detail),
                "requestId": req_id,
            }
        return JSONResponse(status_code=exc.status_code, content=payload)

    async def get_actor(request: Request) -> ActorContext:
        is_cookie_mutation = request.method in ("POST", "PATCH", "DELETE")
        return await resolve_actor(
            request=request,
            settings=cfg,
            storage=store,
            now=service.now(),
            require_origin_on_cookie_mutation=is_cookie_mutation,
        )

    async def get_actor_read(request: Request) -> ActorContext:
        return await resolve_actor(
            request=request,
            settings=cfg,
            storage=store,
            now=service.now(),
            require_origin_on_cookie_mutation=False,
        )

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------
    @app.get("/healthz", response_model=HealthResponse, tags=["health"])
    async def healthz() -> HealthResponse:
        return HealthResponse(
            status="ok",
            timestamp=service.now().isoformat(),
            storageBackend=cfg.storage_backend,
        )

    @app.get(
        "/healthz/deep",
        response_model=DeepHealthResponse,
        tags=["health"],
    )
    async def healthz_deep(
        actor: ActorContext = Depends(get_actor_read),
    ) -> DeepHealthResponse:
        firestore_ok = False
        google_ok = False
        detail: str | None = None
        try:
            firestore_ok = await store.ping()
        except Exception as exc:
            detail = f"Firestore check failed: {exc}"

        try:
            token = await get_valid_google_access_token(
                user_sub=actor.sub,
                settings=cfg,
                storage=store,
                google_client=gclient,
                now=service.now(),
            )
            now = service.now()
            await gclient.list_events(
                access_token=token,
                calendar_id=cfg.shared_calendar_id,
                time_min=now.isoformat(),
                time_max=(now + timedelta(hours=1)).isoformat(),
                single_events=True,
            )
            google_ok = True
        except Exception as exc:
            detail = (detail + "; " if detail else "") + f"Google check failed: {exc}"

        return DeepHealthResponse(
            status="ok" if (firestore_ok and google_ok) else "degraded",
            firestoreOk=firestore_ok,
            googleCalendarOk=google_ok,
            calendarId=cfg.shared_calendar_id,
            timestamp=service.now().isoformat(),
            detail=detail,
        )

    # ------------------------------------------------------------------
    # Google OAuth & Session
    # ------------------------------------------------------------------
    @app.get("/auth/google/start", tags=["auth"])
    async def auth_google_start(
        relink: bool = Query(default=False),
        redirect_to: str = Query(default="/"),
    ):
        url = await create_google_login_url(
            settings=cfg,
            storage=store,
            now=service.now(),
            relink=relink,
            redirect_to=redirect_to,
        )
        return RedirectResponse(url=url, status_code=302)

    @app.get("/auth/google/callback", tags=["auth"])
    async def auth_google_callback(
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ):
        if error or not code or not state:
            from urllib.parse import urlencode

            reason = error or "missing_code"
            return RedirectResponse(
                url=f"{cfg.frontend_origin.rstrip('/')}/?{urlencode({'auth_error': reason})}",
                status_code=302,
            )
        now = service.now()
        user, redirect_to = await exchange_and_verify_google_code(
            code=code,
            state=state,
            settings=cfg,
            storage=store,
            now=now,
        )

        raw_session = secrets.token_urlsafe(32)
        await store.create_session(
            SessionRecord(
                token_hash=hash_token(raw_session, cfg),
                user_sub=user.sub,
                scope="readonly" if user.role == "readonly" else "web",
                expires_at=now + timedelta(seconds=cfg.session_ttl_seconds),
                created_at=now,
            )
        )

        target_url = f"{cfg.frontend_origin.rstrip('/')}{redirect_to}"
        response = RedirectResponse(url=target_url, status_code=302)
        response.set_cookie(
            key=cfg.session_cookie_name,
            value=raw_session,
            max_age=cfg.session_ttl_seconds,
            httponly=True,
            secure=cfg.app_env in ("production", "staging"),
            samesite="lax",
            path="/",
        )
        return response

    @app.post("/auth/demo", status_code=204, tags=["auth"])
    async def auth_demo_reviewer(request: Request):
        validate_mutation_origin(request, cfg)
        if not cfg.demo_viewer_enabled or not cfg.demo_viewer_user_sub:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "DEMO_DISABLED",
                    "message": "Read-only demo reviewer access is not enabled.",
                },
            )
        now = service.now()
        raw_session = secrets.token_urlsafe(32)
        await store.create_session(
            SessionRecord(
                token_hash=hash_token(raw_session, cfg),
                user_sub=DEMO_REVIEWER_SUB,
                scope="readonly",
                expires_at=now + timedelta(hours=2),
                created_at=now,
            )
        )
        response = Response(status_code=204)
        response.set_cookie(
            key=cfg.session_cookie_name,
            value=raw_session,
            max_age=7200,
            httponly=True,
            secure=cfg.app_env in ("production", "staging"),
            samesite="lax",
            path="/",
        )
        return response

    @app.post("/auth/logout", status_code=204, tags=["auth"])
    async def auth_logout(request: Request):
        validate_mutation_origin(request, cfg)
        raw_cookie = request.cookies.get(cfg.session_cookie_name)
        if raw_cookie:
            await store.delete_session(hash_token(raw_cookie, cfg))
        response = Response(status_code=204)
        response.delete_cookie(
            key=cfg.session_cookie_name,
            path="/",
            httponly=True,
            secure=cfg.app_env in ("production", "staging"),
            samesite="lax",
        )
        return response

    # ------------------------------------------------------------------
    # Identity & Events
    # ------------------------------------------------------------------
    @app.get("/me", response_model=MeResponse, tags=["identity"])
    async def get_me(actor: ActorContext = Depends(get_actor_read)) -> MeResponse:
        from zoneinfo import ZoneInfo

        cal_zone = ZoneInfo(cfg.calendar_time_zone)
        return MeResponse(
            sub=actor.sub,
            email=actor.email,
            displayName=actor.displayName,
            role=actor.role,
            calendarId=cfg.shared_calendar_id,
            calendarName=cfg.shared_calendar_name,
            calendarZone=cfg.calendar_time_zone,
            currentLocalDateTime=service.now().astimezone(cal_zone).isoformat(),
            needsRelink=actor.needsRelink,
        )

    @app.get("/events", response_model=EventsListResponse, tags=["events"])
    async def list_events(
        request: Request,
        from_ts: str = Query(..., alias="from"),
        to_ts: str = Query(..., alias="to"),
        displayZone: str | None = Query(default=None),
        actor: ActorContext = Depends(get_actor_read),
    ) -> EventsListResponse:
        return await service.list_events(
            actor=actor,
            from_raw=from_ts,
            to_raw=to_ts,
            display_zone=displayZone,
            request_id=request.state.request_id,
        )

    @app.post(
        "/events",
        response_model=NormalizedEvent,
        status_code=201,
        responses={
            201: {"model": NormalizedEvent, "description": "Event created"},
            409: {"model": ScheduleConflictDetail, "description": "Schedule conflict with same-day alternatives"},
            422: {"model": ErrorResponse, "description": "Validation error"},
        },
        tags=["events"],
    )
    async def create_event(
        request: Request,
        payload: EventCreateRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        actor: ActorContext = Depends(get_actor),
    ):
        result = await service.create_event(
            actor=actor,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )
        return JSONResponse(status_code=result.status_code, content=result.body)

    @app.patch(
        "/events/{event_id}",
        response_model=NormalizedEvent,
        status_code=200,
        responses={
            200: {"model": NormalizedEvent, "description": "Event updated"},
            409: {"model": ScheduleConflictDetail, "description": "Schedule conflict with alternatives"},
            412: {"model": ErrorResponse, "description": "Stale ETag"},
        },
        tags=["events"],
    )
    async def patch_event(
        request: Request,
        event_id: str,
        payload: EventUpdateRequest,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        actor: ActorContext = Depends(get_actor),
    ):
        result = await service.patch_event(
            actor=actor,
            event_id=event_id,
            payload=payload,
            if_match=if_match,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )
        return JSONResponse(status_code=result.status_code, content=result.body)

    @app.delete(
        "/events/{event_id}",
        status_code=204,
        responses={
            204: {"description": "Event deleted"},
            412: {"model": ErrorResponse, "description": "Stale ETag"},
        },
        tags=["events"],
    )
    async def delete_event(
        request: Request,
        event_id: str,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        actor: ActorContext = Depends(get_actor),
    ):
        result = await service.delete_event(
            actor=actor,
            event_id=event_id,
            if_match=if_match,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )
        if result.status_code == 204:
            return Response(status_code=204)
        return JSONResponse(status_code=result.status_code, content=result.body)

    return app


app = create_app()
