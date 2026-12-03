from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import mcp.types as types
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


def _load_env_file(env_path: str | None) -> None:
    if not env_path:
        return
    p = Path(env_path)
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


async def run_bridge() -> None:
    """Bridge Claude Desktop stdio MCP to the remote Streamable HTTP /mcp endpoint."""
    env_file = os.environ.get("MCP_ENV_FILE")
    _load_env_file(env_file)

    server_url = os.environ.get(
        "MCP_SERVER_URL", "https://shared-calendar-mcp.vercel.app/mcp"
    ).strip()
    api_key = os.environ.get("MCP_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("MCP_API_KEY must be set for stdio_bridge.")

    headers = {"Authorization": f"Bearer {api_key}"}
    server = Server("SharedCalendarMCP-Bridge")

    @server.list_tools()
    async def handle_list_tools() -> list[types.Tool]:
        async with streamablehttp_client(server_url, headers=headers, timeout=30.0) as (
            read_stream,
            write_stream,
            _,
        ):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.list_tools()
                return result.tools

    @server.call_tool()
    async def handle_call_tool(
        name: str, arguments: dict[str, Any] | None
    ) -> Any:
        async with streamablehttp_client(server_url, headers=headers, timeout=30.0) as (
            read_stream,
            write_stream,
            _,
        ):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(name, arguments or {})
                if result.structuredContent is not None:
                    return result.content, result.structuredContent
                return result.content

    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def main() -> None:
    if len(sys.argv) >= 3 and sys.argv[1] == "--env-file":
        os.environ["MCP_ENV_FILE"] = sys.argv[2]
    asyncio.run(run_bridge())


if __name__ == "__main__":
    main()
