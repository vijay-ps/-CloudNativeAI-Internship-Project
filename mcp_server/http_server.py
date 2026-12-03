from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

# Support Vercel deployments where Root Directory is set to `mcp_server/`
if importlib.util.find_spec("mcp_server") is None:
    _pkg = types.ModuleType("mcp_server")
    _pkg.__path__ = [str(Path(__file__).resolve().parent)]
    sys.modules["mcp_server"] = _pkg

import contextvars
import json
import os
from contextlib import asynccontextmanager
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_server.client import SchedulingApiClient
from mcp_server.tools import MCP_INSTRUCTIONS, register_calendar_tools

_current_bearer_token: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_bearer_token", default=""
)


def create_mcp_http_app(
    *,
    api_base_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Starlette:
    """Create a stateless Streamable HTTP MCP ASGI app at /mcp."""
    target_api_url = (
        api_base_url or os.environ.get("API_BASE_URL") or "http://localhost:8000"
    ).rstrip("/")

    mcp = FastMCP(
        name="SharedCalendarMCP",
        instructions=MCP_INSTRUCTIONS,
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
    )

    def get_client() -> SchedulingApiClient:
        token = _current_bearer_token.get()
        return SchedulingApiClient(
            base_url=target_api_url,
            bearer_token=token,
            transport=transport,
        )

    register_calendar_tools(mcp, get_client)
    mcp_starlette = mcp.streamable_http_app()

    async def healthz(_request: Any) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": "shared-calendar-mcp"})

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        async with mcp.session_manager.run():
            yield

    routes = [Route("/healthz", endpoint=healthz, methods=["GET"]), *mcp_starlette.routes]
    inner_app = Starlette(routes=routes, lifespan=lifespan)

    async def auth_asgi_wrapper(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("path", "").startswith("/mcp"):
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
            auth = headers.get("authorization", "")
            if not auth.lower().startswith("bearer ") or not auth[7:].strip():
                body = json.dumps(
                    {
                        "code": "MISSING_CREDENTIALS",
                        "message": "Authorization: Bearer <mcp_api_key> is required for /mcp.",
                    }
                ).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return

            token_reset = _current_bearer_token.set(auth[7:].strip())
            try:
                await inner_app(scope, receive, send)
            finally:
                _current_bearer_token.reset(token_reset)
            return

        await inner_app(scope, receive, send)

    class _LifespanPreservingApp:
        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            await auth_asgi_wrapper(scope, receive, send)

    return _LifespanPreservingApp()  # type: ignore[return-value]


app = create_mcp_http_app()
