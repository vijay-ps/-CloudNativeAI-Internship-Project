from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException, Request
from google.auth.transport import requests as google_auth_requests
from google.oauth2 import id_token as google_id_token

from backend.scheduling.google_client import GoogleCalendarClient, GoogleUpstreamError
from backend.config import Settings
from backend.models import ActorContext
from backend.storage.base import OAuthStateRecord, StorageBackend, UserRecord

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_SCOPES = [
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.readonly",
]

DEMO_REVIEWER_SUB = "__demo_reviewer__"


def _get_fernet(settings: Settings) -> Fernet:
    key = settings.token_encryption_key.strip()
    if not key:
        raise RuntimeError(
            "TOKEN_ENCRYPTION_KEY must be configured to encrypt/decrypt OAuth tokens."
        )
    return Fernet(key.encode("utf-8"))


def encrypt_secret(plaintext: str, settings: Settings) -> str:
    if not plaintext:
        return ""
    return _get_fernet(settings).encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str, settings: Settings) -> str:
    if not ciphertext:
        return ""
    try:
        return _get_fernet(settings).decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "GOOGLE_RELINK_REQUIRED",
                "message": "Stored Google grant cannot be decrypted. Please sign in again.",
            },
        ) from exc


def hash_token(raw_token: str, settings: Settings) -> str:
    """Hash a session cookie, MCP key, or idempotency token with server salt."""
    return hmac.new(
        settings.app_secret_salt.encode("utf-8"),
        raw_token.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def generate_pkce_pair() -> tuple[str, str]:
    """Generate (code_verifier, code_challenge) for OAuth2 PKCE S256."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


async def create_google_login_url(
    *,
    settings: Settings,
    storage: StorageBackend,
    now: datetime,
    relink: bool = False,
    redirect_to: str = "/",
) -> str:
    """Create PKCE/state/nonce records in storage and return Google OAuth consent URL."""
    if not settings.google_client_id or not settings.google_redirect_uri:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "OAUTH_NOT_CONFIGURED",
                "message": "Google OAuth client configuration is missing.",
            },
        )

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier, code_challenge = generate_pkce_pair()

    # Keep redirect_to as a safe relative path
    safe_redirect = redirect_to if redirect_to.startswith("/") and not redirect_to.startswith("//") else "/"

    await storage.save_oauth_state(
        OAuthStateRecord(
            state=state,
            nonce=nonce,
            code_verifier=code_verifier,
            redirect_to=safe_redirect,
            expires_at=now + timedelta(minutes=10),
        )
    )

    params: dict[str, str] = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": " ".join(GOOGLE_SCOPES),
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "include_granted_scopes": "true",
    }
    if relink:
        params["prompt"] = "consent"
    else:
        params["prompt"] = "select_account consent"

    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_and_verify_google_code(
    *,
    code: str,
    state: str,
    settings: Settings,
    storage: StorageBackend,
    now: datetime,
) -> tuple[UserRecord, str]:
    """Validate OAuth state/PKCE/ID token, bind identity to Google sub, and persist user."""
    oauth_state = await storage.consume_oauth_state(state, now)
    if oauth_state is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_OAUTH_STATE",
                "message": "OAuth state is invalid or expired. Please try signing in again.",
            },
        )

    async with httpx.AsyncClient(timeout=settings.google_timeout_seconds) as client:
        token_resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": settings.google_redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": oauth_state.code_verifier,
            },
        )

    if token_resp.status_code != 200:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "OAUTH_TOKEN_EXCHANGE_FAILED",
                "message": "Failed to exchange Google authorization code.",
            },
        )

    token_data: dict[str, Any] = token_resp.json()
    raw_id_token = token_data.get("id_token")
    if not raw_id_token:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "MISSING_ID_TOKEN",
                "message": "Google response did not include an ID token.",
            },
        )

    id_info = verify_google_id_token(
        raw_id_token=raw_id_token,
        client_id=settings.google_client_id,
        expected_nonce=oauth_state.nonce,
    )

    email = str(id_info.get("email") or "").strip().lower()
    email_verified = bool(id_info.get("email_verified"))
    sub = str(id_info.get("sub") or "").strip()

    if not sub or not email or not email_verified:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "UNVERIFIED_GOOGLE_ACCOUNT",
                "message": "Google account must have a verified email and stable subject ID.",
            },
        )

    allowed = settings.parsed_allowed_emails()
    readonly = settings.parsed_readonly_emails()
    if allowed and email not in allowed and email not in readonly:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "EMAIL_NOT_APPROVED",
                "message": "This Google account is not authorized for the shared calendar.",
            },
        )

    role: str = "readonly" if email in readonly and email not in allowed else "member"
    labels = settings.parsed_user_labels()
    display_name = labels.get(email) or str(id_info.get("name") or email.split("@")[0])

    existing_user = await storage.get_user(sub)
    refresh_token = token_data.get("refresh_token") or ""
    encrypted_refresh = (
        encrypt_secret(refresh_token, settings)
        if refresh_token
        else (existing_user.encrypted_refresh_token if existing_user else "")
    )
    access_token = token_data.get("access_token") or ""
    expires_in = int(token_data.get("expires_in", 3500))

    user = UserRecord(
        sub=sub,
        email=email,
        display_name=display_name,
        role="readonly" if role == "readonly" else "member",
        encrypted_refresh_token=encrypted_refresh,
        encrypted_access_token=encrypt_secret(access_token, settings) if access_token else "",
        access_token_expires_at=now + timedelta(seconds=expires_in),
        needs_relink=not bool(encrypted_refresh),
        created_at=existing_user.created_at if existing_user else now,
        updated_at=now,
    )
    await storage.upsert_user(user)
    return user, oauth_state.redirect_to


def verify_google_id_token(
    *,
    raw_id_token: str,
    client_id: str,
    expected_nonce: str,
) -> dict[str, Any]:
    """Verify Google ID token signature, issuer, audience, and nonce."""
    try:
        info = google_id_token.verify_oauth2_token(
            raw_id_token,
            google_auth_requests.Request(),
            audience=client_id,
            clock_skew_in_seconds=10,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "INVALID_ID_TOKEN",
                "message": f"Invalid Google ID token: {exc}",
            },
        ) from exc

    issuer = info.get("iss")
    if issuer not in ("https://accounts.google.com", "accounts.google.com"):
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_ID_TOKEN_ISSUER", "message": "Unexpected ID token issuer."},
        )
    if info.get("nonce") != expected_nonce:
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_ID_TOKEN_NONCE", "message": "ID token nonce mismatch."},
        )
    return info


def validate_mutation_origin(request: Request, settings: Settings) -> None:
    """Validate Origin (or Referer origin) for cookie-authenticated mutations."""
    origin = request.headers.get("origin")
    if not origin:
        referer = request.headers.get("referer")
        if referer:
            parsed = urlparse(referer)
            if parsed.scheme and parsed.netloc:
                origin = f"{parsed.scheme}://{parsed.netloc}"

    if not origin:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "CSRF_ORIGIN_REQUIRED",
                "message": "Origin header is required for browser mutations.",
            },
        )

    expected = settings.frontend_origin.rstrip("/")
    if origin.rstrip("/") != expected:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "CSRF_ORIGIN_MISMATCH",
                "message": "Request Origin is not allowed.",
            },
        )


async def resolve_actor(
    *,
    request: Request,
    settings: Settings,
    storage: StorageBackend,
    now: datetime,
    require_origin_on_cookie_mutation: bool = False,
) -> ActorContext:
    """Authenticate either an MCP Bearer token or an HttpOnly web session cookie."""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        raw_key = auth_header[7:].strip()
        if not raw_key:
            raise HTTPException(
                status_code=401,
                detail={"code": "MISSING_CREDENTIALS", "message": "Empty bearer token."},
            )
        key_hash = hash_token(raw_key, settings)
        key_record = await storage.get_mcp_key(key_hash)
        if key_record is not None:
            if key_record.revoked or key_record.expires_at <= now:
                raise HTTPException(
                    status_code=401,
                    detail={
                        "code": "INVALID_MCP_KEY",
                        "message": "MCP token is revoked or expired.",
                    },
                )
            user = await storage.get_user(key_record.user_sub)
            if user is None:
                raise HTTPException(
                    status_code=401,
                    detail={"code": "UNKNOWN_USER", "message": "Linked user not found."},
                )
            role = "readonly" if key_record.scope == "readonly" or user.role == "readonly" else "member"
            return ActorContext(
                sub=user.sub,
                email=user.email,
                displayName=user.display_name,
                role=role,
                authType="mcp",
                scope="readonly" if role == "readonly" else "mcp",
                needsRelink=user.needs_relink,
                issuedAt=key_record.created_at,
            )

        # Optional static local-dev key map (never enabled in production)
        if settings.app_env in ("development", "test"):
            static_map = settings.parsed_static_mcp_keys()
            if raw_key in static_map:
                entry = static_map[raw_key]
                sub = str(entry["sub"])
                user = await storage.get_user(sub)
                role = "readonly" if entry.get("role") == "readonly" else "member"
                return ActorContext(
                    sub=sub,
                    email=str(entry.get("email") or (user.email if user else "")),
                    displayName=str(
                        entry.get("displayName") or (user.display_name if user else sub)
                    ),
                    role=role,
                    authType="mcp",
                    scope="readonly" if role == "readonly" else "mcp",
                    needsRelink=user.needs_relink if user else False,
                )

        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_MCP_KEY", "message": "Invalid MCP bearer token."},
        )

    # Cookie-based web session
    raw_cookie = request.cookies.get(settings.session_cookie_name)
    if not raw_cookie:
        raise HTTPException(
            status_code=401,
            detail={"code": "MISSING_CREDENTIALS", "message": "Authentication required."},
        )

    if require_origin_on_cookie_mutation:
        validate_mutation_origin(request, settings)

    session = await storage.get_session(hash_token(raw_cookie, settings))
    if session is None or session.expires_at <= now:
        raise HTTPException(
            status_code=401,
            detail={"code": "SESSION_EXPIRED", "message": "Session expired. Please sign in again."},
        )

    if session.user_sub == DEMO_REVIEWER_SUB:
        if not settings.demo_viewer_enabled or not settings.demo_viewer_user_sub:
            raise HTTPException(
                status_code=401,
                detail={"code": "SESSION_EXPIRED", "message": "Demo reviewer access is disabled."},
            )
        return ActorContext(
            sub=DEMO_REVIEWER_SUB,
            email="",
            displayName=settings.demo_viewer_display_name,
            role="readonly",
            authType="session",
            scope="readonly",
            needsRelink=False,
            issuedAt=session.created_at,
        )

    user = await storage.get_user(session.user_sub)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "UNKNOWN_USER", "message": "Session user no longer exists."},
        )

    role = "readonly" if session.scope == "readonly" or user.role == "readonly" else "member"
    return ActorContext(
        sub=user.sub,
        email=user.email,
        displayName=user.display_name,
        role=role,
        authType="session",
        scope="readonly" if role == "readonly" else "web",
        needsRelink=user.needs_relink,
        issuedAt=session.created_at,
    )


async def get_valid_google_access_token(
    *,
    user_sub: str,
    settings: Settings,
    storage: StorageBackend,
    google_client: GoogleCalendarClient,
    now: datetime,
    force_refresh: bool = False,
) -> str:
    """Return a valid Google access token, refreshing with the encrypted refresh token if needed."""
    effective_sub = (
        settings.demo_viewer_user_sub
        if user_sub == DEMO_REVIEWER_SUB
        else user_sub
    )
    user = await storage.get_user(effective_sub)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "UNKNOWN_USER", "message": "Google user record missing."},
        )
    if user.needs_relink or not user.encrypted_refresh_token:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "GOOGLE_RELINK_REQUIRED",
                "message": "Google Calendar authorization expired or missing. Please relink your Google account.",
            },
        )

    if (
        not force_refresh
        and user.encrypted_access_token
        and user.access_token_expires_at is not None
        and user.access_token_expires_at > now + timedelta(seconds=60)
    ):
        return decrypt_secret(user.encrypted_access_token, settings)

    refresh_token = decrypt_secret(user.encrypted_refresh_token, settings)
    try:
        refreshed = await google_client.refresh_access_token(
            refresh_token=refresh_token,
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
        )
    except GoogleUpstreamError as exc:
        if exc.needs_relink:
            user.needs_relink = True
            user.updated_at = now
            await storage.upsert_user(user)
            raise HTTPException(
                status_code=401,
                detail={"code": "GOOGLE_RELINK_REQUIRED", "message": str(exc)},
            ) from exc
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc

    user.encrypted_access_token = encrypt_secret(refreshed.access_token, settings)
    user.access_token_expires_at = now + timedelta(seconds=refreshed.expires_in)
    user.needs_relink = False
    user.updated_at = now
    await storage.upsert_user(user)
    return refreshed.access_token
