from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import types
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

DEFAULT_MODEL = "gemini-2.5-flash"
SKILL_PATHS = [
    Path(__file__).resolve().parent.parent / ".agents" / "skills" / "shared-calendar" / "SKILL.md",
    Path(__file__).resolve().parent.parent / "skills" / "shared-calendar" / "SKILL.md",
]


def load_skill_instructions() -> str:
    """Load the shared-calendar SKILL.md prompt instructions."""
    for path in SKILL_PATHS:
        if path.exists():
            return path.read_text(encoding="utf-8")
    return (
        "You are a shared Google Calendar assistant. Always call whoami first, "
        "call list_events before update_event or delete_event, and on 409 conflict "
        "present the API alternatives and wait for user choice."
    )


class GeminiCalendarAgent:
    """Multi-turn Google Gemini API agent wired to the Remote Streamable HTTP MCP server."""

    def __init__(
        self,
        *,
        gemini_client: genai.Client,
        mcp_session: ClientSession,
        model: str = DEFAULT_MODEL,
        system_instruction: str | None = None,
    ) -> None:
        self.gemini_client = gemini_client
        self.mcp_session = mcp_session
        self.model = model
        self.system_instruction = system_instruction or load_skill_instructions()
        self._chat = self.gemini_client.aio.chats.create(
            model=self.model,
            config=types.GenerateContentConfig(
                system_instruction=self.system_instruction,
                tools=[self.mcp_session],
                temperature=0.1,
            ),
        )

    async def send_message(self, prompt: str) -> str:
        """Send a user turn (typed or voice-dictated) and return Gemini's response."""
        response = await self._chat.send_message(prompt)
        return response.text or ""


async def run_interactive_cli(
    *,
    mcp_url: str,
    mcp_api_key: str,
    gemini_api_key: str,
    model: str,
) -> None:
    """Run an interactive voice/text Gemini API terminal wired to SharedCalendarMCP."""
    if not gemini_api_key:
        raise SystemExit("GEMINI_API_KEY must be set in environment or passed via --gemini-key.")
    if not mcp_api_key:
        raise SystemExit("MCP_API_KEY must be set in environment or passed via --mcp-key.")

    gemini_client = genai.Client(api_key=gemini_api_key)
    headers = {"Authorization": f"Bearer {mcp_api_key}"}

    async with streamablehttp_client(url=mcp_url, headers=headers) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            # Verify identity immediately via MCP whoami
            who_res = await session.call_tool("whoami", {})
            who_text = (
                who_res.content[0].text
                if who_res.content and hasattr(who_res.content[0], "text")
                else "{}"
            )
            try:
                who_data: dict[str, Any] = json.loads(who_text)
            except Exception:
                who_data = {"raw": who_text}

            print("=" * 68)
            print("Shared Google Calendar — Google Gemini API + Streamable HTTP MCP")
            print(f"Model      : {model}")
            print(f"MCP Server : {mcp_url}")
            print(f"Signed In  : {who_data.get('displayName')} ({who_data.get('email')})")
            print(f"Calendar   : {who_data.get('calendarName')} [{who_data.get('calendarZone')}]")
            print("Tip        : Focus this window and press Win+H for Windows Voice Typing.")
            print("Type 'exit' or 'quit' to stop.")
            print("=" * 68)

            agent = GeminiCalendarAgent(
                gemini_client=gemini_client,
                mcp_session=session,
                model=model,
            )

            loop = asyncio.get_running_loop()
            while True:
                try:
                    user_input = await loop.run_in_executor(None, lambda: input("\nYou > "))
                except (EOFError, KeyboardInterrupt):
                    print("\nExiting.")
                    break
                text = user_input.strip()
                if not text:
                    continue
                if text.lower() in {"exit", "quit", "/quit"}:
                    print("Goodbye.")
                    break
                try:
                    reply = await agent.send_message(text)
                    print(f"\nGemini > {reply}")
                except Exception as exc:
                    print(f"\n[Error] {exc}")


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(
        description="Run the Shared Google Calendar Gemini API agent connected over Streamable HTTP MCP."
    )
    parser.add_argument(
        "--mcp-url",
        default=os.environ.get("MCP_SERVER_URL", "http://localhost:8001/mcp"),
        help="Streamable HTTP /mcp endpoint URL",
    )
    parser.add_argument(
        "--mcp-key",
        default=os.environ.get("MCP_API_KEY", ""),
        help="Per-user MCP bearer token",
    )
    parser.add_argument(
        "--gemini-key",
        default=os.environ.get("GEMINI_API_KEY", ""),
        help="Google Gemini API key",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("GEMINI_MODEL", DEFAULT_MODEL),
        help="Gemini model name (default: gemini-2.5-flash)",
    )
    args = parser.parse_args()
    asyncio.run(
        run_interactive_cli(
            mcp_url=args.mcp_url,
            mcp_api_key=args.mcp_key,
            gemini_api_key=args.gemini_key,
            model=args.model,
        )
    )


if __name__ == "__main__":
    main()
