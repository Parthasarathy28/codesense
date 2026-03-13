"""
CodeSense Backend - FastAPI + WebSocket Entry Point

Architecture:
  Electron client  ──WebSocket──▶  /stream  ──▶  Pub/Sub topic
                                                       │
                                              Pub/Sub subscriber
                                                       │
                                              GeminiStreamSession
                                                       │
                                              ADK CodeSenseAgent
                                                       │
                                     Insight ◀──────────────────
                                       │
                              Firestore (log)
                                       │
                    WebSocket ◀── insight JSON ──▶ Electron client

All frame processing is async / non-blocking.
"""

import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

# Local modules — imported lazily where possible to avoid credential issues
# during testing without GCP credentials.
load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("codesense.main")

# ── Active Sessions ────────────────────────────────────────────────────────────

# Maps session_id → asyncio.Queue of outbound insight messages
# The WebSocket handler drains this queue and sends to the client.
_insight_queues: dict[str, asyncio.Queue] = {}


# ── Lifespan ───────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup / shutdown hooks."""
    logger.info("CodeSense backend starting up")

    # Start the Pub/Sub pull subscriber in the background.
    # Import here so missing credentials don't crash the process during local dev.
    try:
        from pubsub_handler import start_subscriber
        asyncio.create_task(start_subscriber(deliver_insight))
        logger.info("Pub/Sub subscriber started")
    except Exception as exc:
        logger.warning("Pub/Sub subscriber not started (local dev?): %s", exc)

    yield

    logger.info("CodeSense backend shutting down")


# ── FastAPI App ────────────────────────────────────────────────────────────────

app = FastAPI(title="CodeSense", version="1.0.0", lifespan=lifespan)


@app.get("/health")
async def health():
    """Cloud Run health check endpoint."""
    return JSONResponse({"status": "ok", "service": "codesense-backend"})


# ── WebSocket /stream ──────────────────────────────────────────────────────────

@app.websocket("/stream")
async def stream_endpoint(ws: WebSocket):
    """
    Primary WebSocket endpoint.

    Incoming messages (from Electron):
        { "session_id": str, "frame": base64_jpeg, "timestamp": int,
          "width": int, "height": int }

    Outgoing messages (to Electron):
        { "session_id": str, "type": str, "text": str }
    """
    await ws.accept()

    session_id = str(uuid.uuid4())
    logger.info("New WebSocket connection, assigned session_id=%s", session_id)

    # Create an insight queue for this session
    queue: asyncio.Queue = asyncio.Queue()
    _insight_queues[session_id] = queue

    # Log session start to Firestore (best-effort)
    try:
        from firestore_handler import FirestoreHandler
        fs = FirestoreHandler()
        await asyncio.get_event_loop().run_in_executor(
            None, fs.log_session_start, session_id
        )
    except Exception as exc:
        logger.debug("Firestore session_start skipped: %s", exc)

    # Run the frame receiver and the insight sender concurrently
    receiver_task = asyncio.create_task(_receive_frames(ws, session_id))
    sender_task   = asyncio.create_task(_send_insights(ws, session_id, queue))

    try:
        # Wait for either task to finish (disconnect or error)
        done, pending = await asyncio.wait(
            [receiver_task, sender_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
    except Exception as exc:
        logger.error("Unexpected error in stream_endpoint: %s", exc)
    finally:
        _insight_queues.pop(session_id, None)

        # Log session end
        try:
            from firestore_handler import FirestoreHandler
            fs = FirestoreHandler()
            await asyncio.get_event_loop().run_in_executor(
                None, fs.log_session_end, session_id
            )
        except Exception:
            pass

        logger.info("WebSocket session closed: %s", session_id)


async def _receive_frames(ws: WebSocket, session_id: str):
    """
    Receive base64 frames from the Electron client, publish to Pub/Sub,
    and hand off to the agent for analysis.
    """
    from agent import CodeSenseAgent

    agent = CodeSenseAgent(session_id=session_id)

    try:
        while True:
            raw = await ws.receive_text()
            data = json.loads(raw)

            frame_b64: str = data.get("frame", "")
            if not frame_b64:
                continue

            # Override the session_id with the server-assigned one
            data["session_id"] = session_id

            # Publish to Pub/Sub for durable buffering (best-effort)
            try:
                from pubsub_handler import PubSubHandler
                pubsub = PubSubHandler()
                await asyncio.get_event_loop().run_in_executor(
                    None, pubsub.publish_frame, data
                )
            except Exception as exc:
                logger.debug("Pub/Sub publish skipped: %s", exc)

            # Run ADK agent analysis asynchronously
            asyncio.create_task(_analyse_frame(agent, frame_b64, session_id))

    except WebSocketDisconnect:
        logger.info("Client disconnected from session %s", session_id)
    except Exception as exc:
        logger.error("Error receiving frame for session %s: %s", session_id, exc)


async def _analyse_frame(agent, frame_b64: str, session_id: str):
    """Invoke the ADK agent on a single frame and route the insight."""
    try:
        insight_text = await agent.analyse_frame(frame_b64)
        if insight_text and insight_text.strip():
            await deliver_insight(session_id, insight_text)
    except Exception as exc:
        logger.warning("Agent analysis error for session %s: %s", session_id, exc)


async def _send_insights(ws: WebSocket, session_id: str, queue: asyncio.Queue):
    """
    Drain the insight queue and push insights to the connected Electron client.
    """
    try:
        while True:
            insight = await queue.get()
            payload = json.dumps(insight)
            await ws.send_text(payload)
            logger.info(
                "Sent insight [%s] to session %s: %.50s",
                insight.get("type", "?"),
                session_id,
                insight.get("text", ""),
            )
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.error("Error sending insight for session %s: %s", session_id, exc)


# ── Insight Delivery ───────────────────────────────────────────────────────────

async def deliver_insight(session_id: str, insight_text: str):
    """
    Called by the agent (or Pub/Sub subscriber) to deliver an insight to
    the correct WebSocket session.

    Also persists the insight to Firestore.
    """
    # Parse the [TYPE] tag from the agent response
    import re
    match = re.match(r"^\[(\w+)\]\s*", insight_text)
    insight_type = match.group(1).upper() if match else "INFO"

    insight = {
        "session_id": session_id,
        "type": insight_type,
        "text": insight_text,
    }

    # Log to Firestore (best-effort, non-blocking)
    try:
        from firestore_handler import FirestoreHandler
        fs = FirestoreHandler()
        await asyncio.get_event_loop().run_in_executor(
            None, fs.log_insight, session_id, insight_text, insight_type
        )
    except Exception as exc:
        logger.debug("Firestore insight log skipped: %s", exc)

    # Route to the correct session queue (if the session is still active)
    queue = _insight_queues.get(session_id)
    if queue:
        await queue.put(insight)
    else:
        logger.debug("No active session for insight: %s", session_id)
