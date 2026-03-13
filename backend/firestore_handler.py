"""
CodeSense - Firestore Session & Insight Logger

Collections:
  sessions/{session_id}
    - session_id     : str
    - started_at     : timestamp
    - ended_at       : timestamp | null
    - insight_count  : int

  insights/{auto_id}
    - session_id     : str
    - timestamp      : timestamp
    - insight_text   : str
    - insight_type   : str  ("BUG" | "SECURITY" | "PERFORMANCE" | "SUGGESTION")
    - frame_hash     : str  (SHA-256 of the frame for deduplication)

Design:
  - Firestore client is initialised lazily — no crash if credentials absent
  - Each session caps at 100 insights (older ones are pruned after logging)
  - All calls are synchronous (intended to be run in executor from async code)
"""

import hashlib
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("codesense.firestore")

# Maximum insights stored per session
MAX_INSIGHTS_PER_SESSION = 100


class FirestoreHandler:
    """
    Provides Firestore read/write operations for CodeSense sessions and insights.
    Initialised lazily so the module loads cleanly without GCP credentials.
    """

    def __init__(self):
        self._db = None  # google.cloud.firestore.Client

    def _get_db(self):
        """Lazily initialise the Firestore client."""
        if self._db is None:
            from google.cloud import firestore  # type: ignore
            self._db = firestore.Client(
                project=os.environ.get("GOOGLE_CLOUD_PROJECT")
            )
            logger.debug("Firestore client initialised")
        return self._db

    # ── Session Lifecycle ──────────────────────────────────────────────────────

    def log_session_start(self, session_id: str):
        """
        Create a session document in Firestore when a client connects.
        Idempotent — uses set() with merge=False.
        """
        try:
            db = self._get_db()
            db.collection("sessions").document(session_id).set({
                "session_id": session_id,
                "started_at": datetime.now(timezone.utc),
                "ended_at": None,
                "insight_count": 0,
            })
            logger.info("Firestore: session started %s", session_id)
        except Exception as exc:
            logger.warning("Firestore log_session_start failed: %s", exc)

    def log_session_end(self, session_id: str):
        """Update the session document with the end timestamp."""
        try:
            db = self._get_db()
            db.collection("sessions").document(session_id).update({
                "ended_at": datetime.now(timezone.utc),
            })
            logger.info("Firestore: session ended %s", session_id)
        except Exception as exc:
            logger.warning("Firestore log_session_end failed: %s", exc)

    # ── Insight Logging ────────────────────────────────────────────────────────

    def log_insight(
        self,
        session_id: str,
        insight_text: str,
        insight_type: str,
        frame_b64: Optional[str] = None,
    ):
        """
        Append an insight document to the "insights" collection and
        increment the session insight_count.

        Also enforces the 100-insight cap per session by deleting the
        oldest document when the limit is exceeded.

        Parameters
        ----------
        session_id   : str
        insight_text : str   Full insight text including [TYPE] prefix
        insight_type : str   "BUG", "SECURITY", "PERFORMANCE", or "SUGGESTION"
        frame_b64    : str   Optional base64 frame — used to compute a dedup hash
        """
        try:
            db = self._get_db()

            # Compute frame hash for deduplication (don't store the raw frame)
            frame_hash = ""
            if frame_b64:
                frame_hash = hashlib.sha256(frame_b64.encode()).hexdigest()[:16]

            now = datetime.now(timezone.utc)

            # Add the new insight document
            new_doc_ref = db.collection("insights").document()
            new_doc_ref.set({
                "session_id": session_id,
                "timestamp": now,
                "insight_text": insight_text,
                "insight_type": insight_type,
                "frame_hash": frame_hash,
            })

            # Atomically increment the session insight count
            from google.cloud.firestore import Increment  # type: ignore
            session_ref = db.collection("sessions").document(session_id)
            session_ref.update({"insight_count": Increment(1)})

            logger.debug(
                "Firestore: logged insight [%s] for session %s",
                insight_type, session_id,
            )

            # Prune oldest insights if we're over the cap
            self._prune_old_insights(db, session_id)

        except Exception as exc:
            logger.warning("Firestore log_insight failed: %s", exc)

    def _prune_old_insights(self, db, session_id: str):
        """
        Delete the oldest insights for this session if there are more than
        MAX_INSIGHTS_PER_SESSION documents.
        """
        try:
            insights_ref = (
                db.collection("insights")
                .where("session_id", "==", session_id)
                .order_by("timestamp")  # ascending: oldest first
            )
            docs = list(insights_ref.stream())

            if len(docs) > MAX_INSIGHTS_PER_SESSION:
                excess = len(docs) - MAX_INSIGHTS_PER_SESSION
                for doc in docs[:excess]:
                    doc.reference.delete()
                logger.debug(
                    "Firestore: pruned %d old insights for session %s",
                    excess, session_id,
                )
        except Exception as exc:
            logger.debug("Firestore prune failed (non-critical): %s", exc)

    # ── Query Helpers ──────────────────────────────────────────────────────────

    def get_session_insights(self, session_id: str, limit: int = 20) -> list[dict]:
        """
        Retrieve the most recent insights for a session.
        Useful for debugging and the admin dashboard.
        """
        try:
            db = self._get_db()
            docs = (
                db.collection("insights")
                .where("session_id", "==", session_id)
                .order_by("timestamp", direction="DESCENDING")
                .limit(limit)
                .stream()
            )
            return [doc.to_dict() for doc in docs]
        except Exception as exc:
            logger.warning("Firestore get_session_insights failed: %s", exc)
            return []
