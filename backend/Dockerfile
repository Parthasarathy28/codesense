# ── CodeSense Backend Dockerfile ──────────────────────────────────────────────
#
# Multi-stage approach:
#   Stage 1 (builder): install Python dependencies into a virtual environment
#   Stage 2 (runtime): copy only the venv + source — no build tools in prod image
#
# Resulting image is lean and starts up quickly on Cloud Run.

# ── Stage 1: Dependency Builder ───────────────────────────────────────────────
FROM python:3.11-slim AS builder

WORKDIR /build

# Install build dependencies needed for some packages (e.g. numpy)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    && rm -rf /var/lib/apt/lists/*

# Create a virtual environment so we can copy it cleanly to the runtime stage
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

# ── Stage 2: Runtime Image ─────────────────────────────────────────────────────
FROM python:3.11-slim AS runtime

# Non-root user for security
RUN groupadd -r codesense && useradd -r -g codesense codesense

WORKDIR /app

# Copy the pre-built virtual environment from the builder stage
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Copy application source files
COPY main.py agent.py gemini_stream.py pubsub_handler.py firestore_handler.py ./

# Cloud Run injects PORT env var; default to 8080
ENV PORT=8080
EXPOSE 8080

# Switch to non-root user
USER codesense

# Start the FastAPI server with Uvicorn
# --workers 1: Cloud Run handles scaling via multiple instances, not workers
# --timeout-keep-alive 120: keep WebSocket connections alive during low traffic
CMD ["uvicorn", "main:app", \
     "--host", "0.0.0.0", \
     "--port", "8080", \
     "--workers", "1", \
     "--timeout-keep-alive", "120", \
     "--log-level", "info"]
