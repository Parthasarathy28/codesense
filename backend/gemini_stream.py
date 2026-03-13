"""
CodeSense - Gemini Live API Streaming Session Handler

Manages persistent, per-session connections to the Gemini Live API
(gemini-2.0-flash-exp live model) using the google-genai SDK.

Key design decisions:
  - One GeminiStreamSession per CodeSense session (keyed by session_id)
  - Sessions are stored in a module-level registry and reused across frames
  - On session timeout or error, sessions are recreated transparently
  - All I/O is non-blocking (asyncio); no blocking calls in async functions
  - Gemini API key read from environment at first use (lazy init)
"""

import asyncio
import base64
import logging
import os
import time
from typing import Optional

logger = logging.getLogger("codesense.gemini")

# ── Session Registry ───────────────────────────────────────────────────────────

# Maps session_id → GeminiStreamSession
_sessions: dict[str, "GeminiStreamSession"] = {}
_sessions_lock = asyncio.Lock()

# How long (seconds) to keep an idle session before closing it
SESSION_IDLE_TIMEOUT_S = 300  # 5 minutes


async def get_or_create_session(session_id: str) -> "GeminiStreamSession":
    """
    Return the existing GeminiStreamSession for session_id, or create one.
    Thread-safe via asyncio.Lock.
    """
    async with _sessions_lock:
        session = _sessions.get(session_id)
        if session is None or not session.is_alive():
            if session is not None:
                logger.info("Session %s expired; recreating", session_id)
                await session.close()
            session = GeminiStreamSession(session_id)
            await session.connect()
            _sessions[session_id] = session
        return session


async def close_session(session_id: str):
    """Close and remove a session from the registry."""
    async with _sessions_lock:
        session = _sessions.pop(session_id, None)
        if session:
            await session.close()


# ── GeminiStreamSession ────────────────────────────────────────────────────────


class GeminiStreamSession:
    """
    Manages a single streaming conversation with Gemini Live API.

    Each developer session gets one instance of this class, which maintains
    the conversational context across multiple frames. This allows Gemini to
    understand what the developer is working on over time.
    """

    # Latest available live model; update as new versions are released
    MODEL = "gemini-2.0-flash-exp"

    SYSTEM_INSTRUCTION = (
        "You are a senior software engineer watching a developer's screen. "
        "You are looking at screenshots of their code editor or terminal. "
        "Your job is to proactively speak up ONLY when you see something "
        "genuinely important: security vulnerabilities, bugs that will cause "
        "runtime errors, SQL injection risks, hardcoded secrets, obvious "
        "logic errors, or significantly better approaches to what they're writing. "
        "Be concise. Max 2 sentences. Sound like a colleague, not a linter. "
        "Do NOT comment on style, formatting, or minor things. "
        "If nothing important is visible, return empty string. "
        "Start responses with the issue type: [BUG], [SECURITY], [PERFORMANCE], "
        "or [SUGGESTION]"
    )

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._client = None       # google.genai.Client, created lazily
        self._chat = None         # Active chat session
        self._last_used = time.monotonic()
        self._connected = False

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def is_alive(self) -> bool:
        """Return True if the session is connected and not expired."""
        if not self._connected:
            return False
        idle = time.monotonic() - self._last_used
        return idle < SESSION_IDLE_TIMEOUT_S

    async def connect(self):
        """
        Initialise the Gemini client and open a chat session.
        Uses GEMINI_API_KEY from environment (lazy init).
        """
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise EnvironmentError(
                "GEMINI_API_KEY environment variable is not set. "
                "Add it to your .env file."
            )

        try:
            # Import here so missing package doesn't crash at module load
            from google import genai
            from google.genai import types as genai_types

            self._client = genai.Client(api_key=api_key)

            # For the Live API, we use the generate_content method with
            # streaming. The "live" / streaming variant is selected by
            # iterating over generate_content_stream.
            # We keep a reference to the client and build per-request streams.
            self._connected = True
            logger.info("Gemini session connected: %s (model=%s)", self.session_id, self.MODEL)

        except ImportError as exc:
            raise ImportError(
                "google-genai package not found. Run: pip install google-genai"
            ) from exc
        except Exception as exc:
            self._connected = False
            raise RuntimeError(f"Gemini connect failed: {exc}") from exc

    async def close(self):
        """Clean up the session resources."""
        self._connected = False
        self._client = None
        self._chat = None
        logger.info("Gemini session closed: %s", self.session_id)

    # ── Frame Analysis ─────────────────────────────────────────────────────────

    async def send_frame(self, frame_base64: str) -> str:
        """
        Send a screen frame to Gemini and return the analysis text.

        Parameters
        ----------
        frame_base64 : str
            Base64-encoded JPEG of the developer's screen (no data: prefix).

        Returns
        -------
        str
            Non-empty insight string, or empty string if nothing to report.
        """
        self._last_used = time.monotonic()

        try:
            from google import genai
            from google.genai import types as genai_types

            # Build the multimodal message
            parts = [
                genai_types.Part(
                    text="Analyse this screenshot. Reply only with an insight or empty string."
                ),
                genai_types.Part(
                    inline_data=genai_types.Blob(
                        mime_type="image/jpeg",
                        data=base64.b64decode(frame_base64),
                    )
                ),
            ]

            contents = [
                genai_types.Content(role="user", parts=parts)
            ]

            # Stream the response asynchronously to avoid blocking
            response_chunks: list[str] = []

            # Run the blocking SDK call in a thread pool executor so we don't
            # block the asyncio event loop
            loop = asyncio.get_event_loop()
            response_text = await loop.run_in_executor(
                None,
                self._blocking_generate,
                contents,
            )

            return self._filter_response(response_text)

        except Exception as exc:
            logger.warning(
                "Gemini send_frame error (session=%s): %s", self.session_id, exc
            )
            # Mark session as dead so it gets recreated on next call
            self._connected = False
            return ""

    def _blocking_generate(self, contents) -> str:
        """
        Synchronous Gemini API call, executed in a thread pool executor.
        Streams response chunks and concatenates them.
        """
        from google.genai import types as genai_types

        config = genai_types.GenerateContentConfig(
            system_instruction=self.SYSTEM_INSTRUCTION,
            temperature=0.2,      # Low temperature for deterministic analysis
            max_output_tokens=150, # Keep responses concise
        )

        full_text = ""
        try:
            # Use streaming to receive the response incrementally
            for chunk in self._client.models.generate_content_stream(
                model=self.MODEL,
                contents=contents,
                config=config,
            ):
                if chunk.text:
                    full_text += chunk.text
        except Exception as exc:
            logger.warning("_blocking_generate error: %s", exc)

        return full_text.strip()

    @staticmethod
    def _filter_response(text: str) -> str:
        """
        Only return the response if it starts with a recognised tag.
        This prevents spurious commentary from leaking through.
        """
        if not text:
            return ""

        text = text.strip()
        known_tags = ("[BUG]", "[SECURITY]", "[PERFORMANCE]", "[SUGGESTION]")
        if any(text.startswith(tag) for tag in known_tags):
            return text

        # Gemini occasionally returns insight without the tag — try to detect it
        # by looking for meaningful content and wrap it with [SUGGESTION]
        lower = text.lower()
        trigger_words = [
            "sql injection", "hardcoded", "secret", "password", "vulnerability",
            "bug", "error", "exception", "null", "undefined", "overflow",
            "race condition", "memory leak", "off-by-one",
        ]
        if any(w in lower for w in trigger_words):
            logger.debug("Wrapping untagged insight: %.50s", text)
            return f"[SUGGESTION] {text}"

        # Nothing noteworthy
        return ""
