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

DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
)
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
        fallback_models: tuple[str, ...] = DEFAULT_FALLBACK_MODELS,
        retry_delay_seconds: float = 0.8,
    ) -> None:
        self.gemini_client = gemini_client
        self.mcp_session = mcp_session
        self.model = model
        self.system_instruction = system_instruction or load_skill_instructions()
        self.fallback_models = tuple(
            dict.fromkeys([model, *fallback_models])
        )
        self.retry_delay_seconds = retry_delay_seconds
        self._chat = self._create_chat(self.model)

    def _create_chat(self, model_name: str, history: list[Any] | None = None) -> Any:
        config = types.GenerateContentConfig(
            system_instruction=self.system_instruction,
            tools=[self.mcp_session],
            temperature=0.1,
        )
        if history:
            return self.gemini_client.aio.chats.create(
                model=model_name,
                config=config,
                history=history,
            )
        return self.gemini_client.aio.chats.create(
            model=model_name,
            config=config,
        )

    def _snapshot_history(self) -> list[Any]:
        if hasattr(self._chat, "get_history"):
            try:
                return list(self._chat.get_history(curated=True))
            except TypeError:
                return list(self._chat.get_history())
            except Exception:
                return []
        return []

    @staticmethod
    def _is_transient_capacity_error(exc: Exception) -> bool:
        code = getattr(exc, "code", None)
        if code in (429, 500, 502, 503, 504):
            return True
        text = str(exc).upper()
        return any(
            token in text
            for token in ("503", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "429", "HIGH DEMAND")
        )

    async def send_message(self, prompt: str) -> str:
        """Send a user turn (typed or voice-dictated) with transient 503 retry & model fallback."""
        history_snapshot = self._snapshot_history()
        candidate_models = [self.model] + [
            m for m in self.fallback_models if m != self.model
        ]
        last_exc: Exception | None = None

        for idx, candidate in enumerate(candidate_models):
            if idx > 0:
                self.model = candidate
                self._chat = self._create_chat(candidate, history=history_snapshot)

            for attempt in range(2):
                try:
                    response = await self._chat.send_message(prompt)
                    return response.text or ""
                except Exception as exc:
                    if not self._is_transient_capacity_error(exc):
                        raise
                    last_exc = exc
                    if attempt == 0 and self.retry_delay_seconds > 0:
                        await asyncio.sleep(self.retry_delay_seconds)

        assert last_exc is not None
        raise last_exc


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
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument(
        "--env-file",
        default="",
        help="Optional path to a user-specific env file (e.g. .env.user_a)",
    )
    pre_args, _ = pre_parser.parse_known_args()
    load_dotenv()
    if pre_args.env_file:
        load_dotenv(pre_args.env_file, override=True)

    parser = argparse.ArgumentParser(
        description="Run the Shared Google Calendar Gemini API agent connected over Streamable HTTP MCP."
    )
    parser.add_argument(
        "--env-file",
        default="",
        help="Optional path to a user-specific env file (e.g. .env.user_a)",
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
