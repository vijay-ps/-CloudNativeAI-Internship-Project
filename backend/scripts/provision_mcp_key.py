from __future__ import annotations

import argparse
import asyncio
import secrets
from datetime import datetime, timedelta, timezone

from backend.app import create_storage
from backend.auth.security import hash_token
from backend.config import get_settings
from backend.storage.base import McpKeyRecord


async def provision_key(email: str, label: str, days: int) -> None:
    settings = get_settings()
    storage = create_storage(settings)
    user = await storage.get_user_by_email(email)
    if user is None:
        raise SystemExit(
            f"No user found in storage for {email!r}. Sign in via Google OAuth first."
        )

    raw_key = f"sc_mcp_{secrets.token_urlsafe(32)}"
    now = datetime.now(timezone.utc)
    record = McpKeyRecord(
        key_hash=hash_token(raw_key, settings),
        user_sub=user.sub,
        label=label or f"{user.display_name} MCP key",
        scope="readonly" if user.role == "readonly" else "mcp",
        expires_at=now + timedelta(days=days),
        revoked=False,
        created_at=now,
    )
    await storage.create_mcp_key(record)
    print(f"Provisioned MCP key for {user.display_name} ({user.email}, role={user.role}):")
    print(f"MCP_API_KEY={raw_key}")
    print("Store this key privately in your local .env or Gemini connector config; only its hash was saved.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Provision a hashed per-user MCP bearer token in Firestore."
    )
    parser.add_argument("--email", required=True, help="Approved Google account email")
    parser.add_argument("--label", default="", help="Human-readable label for this key")
    parser.add_argument("--days", type=int, default=30, help="Validity in days (default: 30)")
    args = parser.parse_args()
    asyncio.run(provision_key(args.email, args.label, args.days))


if __name__ == "__main__":
    main()
