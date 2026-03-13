"""
CodeSense - Google Cloud Pub/Sub Handler

Provides:
  PubSubHandler  — publish screen frames to the "codesense-frames" topic
  start_subscriber — pull frames from the subscription and deliver to Gemini

Pub/Sub decouples frame ingestion from Gemini processing, giving us:
  - Durability: frames survive backend restarts
  - Back-pressure: Gemini processes at its own rate without blocking capture
  - Scalability: multiple Cloud Run instances can pull from the same subscription

GCP clients are initialised lazily (not at import time) so the module
works in local dev even without credentials.
"""

import asyncio
import base64
import json
import logging
import os
import time
from typing import Callable, Awaitable, Optional

logger = logging.getLogger("codesense.pubsub")


# ── PubSubHandler (Publisher) ──────────────────────────────────────────────────


class PubSubHandler:
    """
    Publishes screen frame data to the Pub/Sub topic.
    Initialised lazily — the GCP client is created on first use.
    """

    def __init__(self):
        self._publisher = None  # google.cloud.pubsub_v1.PublisherClient

    def _get_publisher(self):
        """Lazily initialise the Pub/Sub publisher client."""
        if self._publisher is None:
            from google.cloud import pubsub_v1  # type: ignore
            self._publisher = pubsub_v1.PublisherClient()
        return self._publisher

    def _topic_path(self) -> str:
        project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
        topic_id = os.environ.get("PUBSUB_TOPIC", "codesense-frames")
        return self._get_publisher().topic_path(project_id, topic_id)

    def publish_frame(self, frame_data: dict) -> Optional[str]:
        """
        Publish a frame message to the Pub/Sub topic.

        Parameters
        ----------
        frame_data : dict
            { session_id, frame (base64), timestamp, width, height }

        Returns
        -------
        str or None
            The published message ID, or None if publish failed.
        """
        try:
            publisher = self._get_publisher()
            topic_path = self._topic_path()

            # Add a server-side timestamp to the payload
            frame_data["server_timestamp"] = time.time()

            message_bytes = json.dumps(frame_data).encode("utf-8")

            future = publisher.publish(
                topic_path,
                data=message_bytes,
                session_id=frame_data.get("session_id", "unknown"),
            )
            message_id = future.result(timeout=10)
            logger.debug("Published frame to Pub/Sub: message_id=%s", message_id)
            return message_id

        except Exception as exc:
            logger.warning("Pub/Sub publish failed: %s", exc)
            return None


# ── Subscriber (Background Pull Loop) ─────────────────────────────────────────

# How many messages to pull per batch
PULL_BATCH_SIZE = 5
# How long (seconds) to wait between pull attempts when no messages arrive
PULL_INTERVAL_S = 0.5


async def start_subscriber(
    deliver_fn: Callable[[str, str], Awaitable[None]]
):
    """
    Background coroutine: pull frames from the Pub/Sub subscription and
    deliver each frame to Gemini via deliver_fn.

    Parameters
    ----------
    deliver_fn : async callable (session_id: str, insight_text: str) -> None
        Called with the session_id and the Gemini insight after analysis.
        In practice this is main.deliver_insight.

    This coroutine runs indefinitely. It is started as an asyncio.Task by
    main.py on application startup.
    """
    subscription_name = _get_subscription_path()
    if not subscription_name:
        logger.warning("GOOGLE_CLOUD_PROJECT not set; Pub/Sub subscriber not started")
        return

    logger.info("Pub/Sub subscriber started: %s", subscription_name)

    loop = asyncio.get_event_loop()

    while True:
        try:
            messages = await loop.run_in_executor(
                None, _pull_messages, subscription_name
            )

            if not messages:
                await asyncio.sleep(PULL_INTERVAL_S)
                continue

            for msg_id, ack_id, frame_data in messages:
                session_id = frame_data.get("session_id", "unknown")
                frame_b64 = frame_data.get("frame", "")

                if frame_b64:
                    # Analyse the frame and deliver the insight
                    asyncio.create_task(
                        _analyse_and_deliver(session_id, frame_b64, deliver_fn)
                    )

                # Acknowledge the message so it's not redelivered
                await loop.run_in_executor(
                    None, _acknowledge, subscription_name, [ack_id]
                )

        except asyncio.CancelledError:
            logger.info("Pub/Sub subscriber cancelled")
            break
        except Exception as exc:
            logger.error("Pub/Sub subscriber error: %s", exc)
            await asyncio.sleep(5)  # Back off before retrying


async def _analyse_and_deliver(
    session_id: str,
    frame_b64: str,
    deliver_fn: Callable[[str, str], Awaitable[None]],
):
    """Pull a frame through the agent and call deliver_fn with the result."""
    try:
        from agent import CodeSenseAgent
        agent = CodeSenseAgent(session_id=session_id)
        insight_text = await agent.analyse_frame(frame_b64)
        if insight_text and insight_text.strip():
            await deliver_fn(session_id, insight_text)
    except Exception as exc:
        logger.warning("Pub/Sub frame analysis failed (session=%s): %s", session_id, exc)


def _get_subscription_path() -> Optional[str]:
    """Build the Pub/Sub subscription resource path from environment variables."""
    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if not project_id:
        return None
    topic_id = os.environ.get("PUBSUB_TOPIC", "codesense-frames")
    subscription_id = f"{topic_id}-sub"
    try:
        from google.cloud import pubsub_v1  # type: ignore
        subscriber = pubsub_v1.SubscriberClient()
        return subscriber.subscription_path(project_id, subscription_id)
    except Exception as exc:
        logger.warning("Could not build subscription path: %s", exc)
        return None


def _pull_messages(subscription_path: str) -> list[tuple[str, str, dict]]:
    """
    Synchronous pull from Pub/Sub (run in executor).

    Returns
    -------
    list of (message_id, ack_id, parsed_data)
    """
    from google.cloud import pubsub_v1  # type: ignore

    subscriber = pubsub_v1.SubscriberClient()
    try:
        response = subscriber.pull(
            request={
                "subscription": subscription_path,
                "max_messages": PULL_BATCH_SIZE,
            },
            timeout=2.0,
        )
    except Exception as exc:
        logger.debug("Pull returned no messages or error: %s", exc)
        return []

    results = []
    for received_message in response.received_messages:
        try:
            data = json.loads(received_message.message.data.decode("utf-8"))
            results.append((
                received_message.message.message_id,
                received_message.ack_id,
                data,
            ))
        except json.JSONDecodeError as exc:
            logger.warning("Could not decode Pub/Sub message: %s", exc)

    return results


def _acknowledge(subscription_path: str, ack_ids: list[str]):
    """Synchronous Pub/Sub acknowledge call (run in executor)."""
    from google.cloud import pubsub_v1  # type: ignore
    subscriber = pubsub_v1.SubscriberClient()
    subscriber.acknowledge(
        request={"subscription": subscription_path, "ack_ids": ack_ids}
    )
