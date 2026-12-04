from __future__ import annotations

import json
from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["development", "staging", "production", "test"] = "development"
    frontend_origin: str = "http://localhost:3000"
    api_base_url: str = "http://localhost:8000"
    session_cookie_name: str = "sc_session"
    session_ttl_seconds: int = 604800

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/auth/google/callback"

    allowed_user_emails: str = ""
    readonly_user_emails: str = ""
    user_labels_json: str = "{}"
    demo_viewer_enabled: bool = False
    demo_viewer_user_sub: str = ""
    demo_viewer_display_name: str = "Demo Reviewer"

    shared_calendar_id: str = ""
    shared_calendar_name: str = "Shared Scheduler Demo"
    calendar_time_zone: str = "Asia/Kolkata"
    working_hours_start: str = "09:00"
    working_hours_end: str = "18:00"

    storage_backend: Literal["firestore", "memory"] = "firestore"
    firestore_project_id: str = ""
    google_application_credentials: str = ""
    firestore_credentials_json: str = ""

    token_encryption_key: str = ""
    app_secret_salt: str = "dev-salt-change-in-production"
    mcp_static_keys_json: str = ""

    lock_ttl_seconds: int = 25
    google_timeout_seconds: float = 10.0
    max_query_days: int = 31
    max_event_duration_hours: int = 24
    min_event_duration_minutes: int = 5
    max_title_length: int = 200
    max_description_length: int = 2000

    @field_validator("calendar_time_zone")
    @classmethod
    def validate_calendar_zone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    def parsed_allowed_emails(self) -> set[str]:
        return {
            item.strip().lower()
            for item in self.allowed_user_emails.split(",")
            if item.strip()
        }

    def parsed_readonly_emails(self) -> set[str]:
        return {
            item.strip().lower()
            for item in self.readonly_user_emails.split(",")
            if item.strip()
        }

    def parsed_user_labels(self) -> dict[str, str]:
        if not self.user_labels_json.strip():
            return {}
        try:
            raw = json.loads(self.user_labels_json)
            if isinstance(raw, dict):
                return {str(k).strip().lower(): str(v).strip() for k, v in raw.items()}
        except json.JSONDecodeError:
            pass
        return {}

    def parsed_static_mcp_keys(self) -> dict[str, dict[str, str]]:
        """Optional local-dev static key map: {raw_key: {sub, email, displayName, role}}."""
        if not self.mcp_static_keys_json.strip():
            return {}
        try:
            raw = json.loads(self.mcp_static_keys_json)
            if isinstance(raw, dict):
                return raw
        except json.JSONDecodeError:
            pass
        return {}


@lru_cache
def get_settings() -> Settings:
    return Settings()
