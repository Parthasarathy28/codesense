"""
CodeSense ADK Agent

Wraps the Google Agent Development Kit (ADK) Agent class around the
GeminiStreamSession to provide a clean tool-based interface.

The agent has one tool: analyse_code_frame(frame_base64, session_id)
  - Sends the frame to Gemini Live API
  - Returns a non-empty insight string only when something genuinely important
    is detected (bug, security issue, performance problem, suggestion)
  - Returns empty string when nothing noteworthy is visible

System prompt ensures the agent acts like a senior engineer, not a linter.
"""

import asyncio
import logging
import os
from typing import Optional

logger = logging.getLogger("codesense.agent")

# ── System Prompt ──────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a senior software engineer watching a developer's screen.
You are looking at screenshots of their code editor or terminal.
Your job is to proactively speak up ONLY when you see something genuinely important:
security vulnerabilities, bugs that will cause runtime errors, SQL injection risks,
hardcoded secrets, obvious logic errors, or significantly better approaches to what
they're writing.
Be concise. Max 2 sentences. Sound like a colleague, not a linter.
Do NOT comment on style, formatting, or minor things.
If nothing important is visible, return empty string.
Start responses with the issue type: [BUG], [SECURITY], [PERFORMANCE], or [SUGGESTION]"""

# ── Tool: analyse_code_frame ───────────────────────────────────────────────────


async def analyse_code_frame_tool(frame_base64: str, session_id: str) -> str:
    """
    ADK tool function: send a single screen frame to Gemini and return insight.

    Parameters
    ----------
    frame_base64 : str
        Base64-encoded JPEG image of the developer's screen.
    session_id : str
        Session identifier for maintaining conversational context.

    Returns
    -------
    str
        Non-empty insight string prefixed with [BUG], [SECURITY], [PERFORMANCE],
        or [SUGGESTION] — or empty string if nothing noteworthy is detected.
    """
    from gemini_stream import get_or_create_session

    try:
        session = await get_or_create_session(session_id)
        result = await session.send_frame(frame_base64)
        return result or ""
    except Exception as exc:
        logger.warning("analyse_code_frame_tool error (session=%s): %s", session_id, exc)
        return ""


# ── CodeSenseAgent ─────────────────────────────────────────────────────────────


class CodeSenseAgent:
    """
    Thin wrapper that wires the ADK Agent to our Gemini streaming backend.

    If google-adk is available, this builds a proper ADK Agent with tool
    registration. If not (e.g. during local dev / testing), it falls back to
    calling the tool function directly.
    """

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._adk_agent = None
        self._init_adk()

    def _init_adk(self):
        """Try to initialise the Google ADK agent. Gracefully degrade if unavailable."""
        try:
            from google.adk.agents import Agent
            from google.adk.tools import FunctionTool

            # Wrap the async tool function for ADK
            tool = FunctionTool(func=analyse_code_frame_tool)

            self._adk_agent = Agent(
                name="CodeSenseAgent",
                model="gemini-2.0-flash-exp",  # ADK model selector
                description=(
                    "Watches a developer's screen and proactively identifies "
                    "bugs, security issues, and improvement opportunities."
                ),
                instruction=SYSTEM_PROMPT,
                tools=[tool],
            )
            logger.info("ADK Agent initialised for session %s", self.session_id)

        except ImportError:
            logger.info(
                "google-adk not available; using direct Gemini streaming (session=%s)",
                self.session_id,
            )
            self._adk_agent = None
        except Exception as exc:
            logger.warning("ADK Agent init failed: %s — falling back to direct mode", exc)
            self._adk_agent = None

    async def analyse_frame(self, frame_base64: str) -> str:
        """
        Analyse a screen frame and return an insight string (or empty string).

        Tries ADK agent first; falls back to direct tool invocation.
        """
        if self._adk_agent is not None:
            return await self._run_with_adk(frame_base64)
        else:
            return await analyse_code_frame_tool(frame_base64, self.session_id)

    async def _run_with_adk(self, frame_base64: str) -> str:
        """Run the frame through the ADK agent pipeline."""
        try:
            # ADK agents accept a message dict and return a response
            from google.adk.runners import InMemoryRunner
            from google.genai import types as genai_types

            runner = InMemoryRunner(agent=self._adk_agent)

            # Build a multimodal message: text instruction + inline image
            parts = [
                genai_types.Part(text="Analyse this screenshot of a developer's screen."),
                genai_types.Part(
                    inline_data=genai_types.Blob(
                        mime_type="image/jpeg",
                        data=frame_base64,
                    )
                ),
            ]
            user_message = genai_types.Content(role="user", parts=parts)

            response_text = ""
            async for event in runner.run_async(
                user_id=self.session_id,
                session_id=self.session_id,
                new_message=user_message,
            ):
                if hasattr(event, "content") and event.content:
                    for part in event.content.parts:
                        if hasattr(part, "text") and part.text:
                            response_text += part.text

            return response_text.strip()

        except Exception as exc:
            logger.warning(
                "ADK run failed for session %s: %s — falling back to direct mode",
                self.session_id, exc,
            )
            # Graceful degradation: call the tool directly
            return await analyse_code_frame_tool(frame_base64, self.session_id)
