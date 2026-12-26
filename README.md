# CodeSense

![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg) ![Gemini 2.0 Flash](https://img.shields.io/badge/Gemini-2.0%20Flash-4285F4?logo=googlegemini&logoColor=white) ![Cloud Run](https://img.shields.io/badge/Google%20Cloud-Run%20%C2%B7%20Pub%2FSub%20%C2%B7%20Firestore-34A853?logo=googlecloud&logoColor=white) ![Electron](https://img.shields.io/badge/Electron-overlay-47848F?logo=electron&logoColor=white)

CodeSense is an AI-powered desktop agent that watches your screen in real-time using Gemini's vision capabilities and proactively speaks up when it detects bugs, security vulnerabilities, or improvement opportunities — without you having to ask. It runs as a lightweight, transparent overlay that never steals focus from your editor, silently watching your code and interrupting only when something genuinely important demands attention.

## Architecture

CodeSense consists of an Electron overlay app that captures your screen at 2fps, diffs frames to detect meaningful changes, and streams JPEG frames over WebSocket to a Python FastAPI backend running on Cloud Run. The backend publishes frames to a Pub/Sub topic for durable buffering, then feeds them to a Google ADK agent that invokes Gemini 2.0 Flash to analyse the screenshots. Insights are logged to Firestore and streamed back to the Electron overlay, which displays them as auto-dismissing card notifications in the bottom-right corner of your screen.

![CodeSense architecture](docs/architecture.svg)

```
Electron Overlay (capture.js)
        │  WebSocket frames (base64 JPEG)
        ▼
FastAPI /stream (main.py)
        │  publish
        ▼
Pub/Sub: codesense-frames
        │  pull
        ▼
CodeSenseAgent (agent.py + ADK)
        │  analyse_code_frame tool
        ▼
GeminiStreamSession (gemini_stream.py)
        │  Gemini 2.0 Flash
        ▼
Insight text → Firestore (insights collection)
        │  WebSocket back to Electron
        ▼
Overlay card: [BUG] / [SECURITY] / [PERFORMANCE] / [SUGGESTION]
```

## Prerequisites

- **Node.js** ≥ 18 and **npm** ≥ 9 (for Electron app)
- **Python** ≥ 3.11 (for backend)
- **Google Cloud SDK** (`gcloud`) installed and authenticated
- A **GCP project** with billing enabled
- A **Gemini API key** from [Google AI Studio](https://aistudio.google.com/app/apikey)

## Setup & Installation

### 1. GCP Setup

Run the one-command setup script to provision all required GCP resources:

```bash
cd codesense
chmod +x deploy/setup.sh
./deploy/setup.sh
```

This will:
- Enable Cloud Run, Pub/Sub, Firestore, Vertex AI, Artifact Registry, and Secret Manager APIs
- Create the `codesense-frames` Pub/Sub topic and subscription
- Create a Firestore database in native mode
- Create an Artifact Registry Docker repository
- Create a `codesense-sa` service account with least-privilege IAM roles
- Store your project ID in Secret Manager

After setup.sh completes, update the Gemini API key secret:

```bash
echo -n "YOUR_GEMINI_API_KEY" | gcloud secrets versions add gemini-api-key \
  --data-file=- --project=YOUR_PROJECT_ID
```

### 2. Backend (Local Dev)

```bash
cd backend

# Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate        # macOS/Linux
# .venv\Scripts\activate         # Windows

# Install dependencies
pip install -r requirements.txt

# Configure environment
cp ../.env.example ../.env
# Edit .env — fill in GOOGLE_CLOUD_PROJECT and GEMINI_API_KEY

# Run the FastAPI server
uvicorn main:app --host 0.0.0.0 --port 8080 --reload
```

The backend will be available at `http://localhost:8080`. The WebSocket endpoint is `ws://localhost:8080/stream`.

To deploy to Cloud Run:

```bash
# From the repo root:
gcloud builds submit --config deploy/cloudbuild.yaml .

# Get the deployed URL:
gcloud run services describe codesense-backend \
  --region us-central1 \
  --format 'value(status.url)'
```

### 3. Electron App

```bash
cd electron-app

# Install dependencies
npm install

# Start in development mode (connects to ws://localhost:8080/stream)
npm start

# Start in production mode (connects to your Cloud Run WebSocket)
CLOUD_RUN_WS_URL=wss://YOUR_CLOUD_RUN_URL/stream npm run prod
```

The overlay window will appear in the bottom-right corner of your screen. A green pulsing dot indicates an active backend connection.

## Reproducible Testing Instructions

Follow these steps to see CodeSense catch a SQL injection vulnerability in real-time:

1. **Clone the repository**
   ```bash
   git clone https://github.com/YOUR_USERNAME/codesense.git
   cd codesense
   ```

2. **Run GCP setup**
   ```bash
   ./deploy/setup.sh
   ```

3. **Install Python dependencies**
   ```bash
   cd backend && python -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   cd ..
   ```

4. **Install Electron dependencies**
   ```bash
   cd electron-app && npm install && cd ..
   ```

5. **Configure environment**
   ```bash
   cp .env.example .env
   # Edit .env:
   #   GOOGLE_CLOUD_PROJECT=your-project-id
   #   GEMINI_API_KEY=your-gemini-api-key
   ```

6. **Start the backend**
   ```bash
   cd backend
   source .venv/bin/activate
   uvicorn main:app --host 0.0.0.0 --port 8080
   ```

7. **Start the Electron overlay**
   ```bash
   # In a new terminal tab:
   cd electron-app
   npm start
   ```
   You should see the CodeSense overlay appear in the bottom-right with a green dot.

8. **Open VS Code (or any editor)**

9. **Type the following SQL code** (a classic injection vulnerability):
   ```python
   def get_user(username):
       query = "SELECT * FROM users WHERE name = '" + username + "'"
       db.execute(query)
   ```

10. **Watch CodeSense react** — within 1–3 seconds you should see an insight card slide in:
    ```
    [SECURITY] String concatenation in SQL query — this is vulnerable to
    SQL injection. Use parameterized queries instead.
    ```

The insight auto-dismisses after 8 seconds. The interaction is also logged to your Firestore `insights` collection.

## Environment Variables

| Variable | Description | Required |
|---|---|---|
| `GOOGLE_CLOUD_PROJECT` | Your GCP project ID | Yes |
| `GOOGLE_APPLICATION_CREDENTIALS` | Path to service account JSON (local dev only) | Local dev |
| `GEMINI_API_KEY` | Gemini API key from AI Studio | Yes |
| `PUBSUB_TOPIC` | Pub/Sub topic name (default: `codesense-frames`) | No |
| `FIRESTORE_COLLECTION` | Firestore collection for insights (default: `insights`) | No |
| `CLOUD_RUN_URL` | Deployed Cloud Run service URL | Production |
| `PORT` | Backend server port (default: `8080`) | No |

## GCP Services Used

| Service | Purpose |
|---|---|
| **Cloud Run** | Hosts the FastAPI + WebSocket backend, auto-scales to zero |
| **Pub/Sub** | Durable frame queue — decouples capture rate from Gemini processing |
| **Firestore** | Persists sessions and insight history (capped at 100 per session) |
| **Vertex AI / Gemini** | Powers the vision analysis via `gemini-2.0-flash-exp` |
| **Artifact Registry** | Stores the backend Docker image |
| **Cloud Build** | CI/CD pipeline — builds and deploys on git push |
| **Secret Manager** | Stores API keys and project config securely |

## Tech Stack

| Layer | Technology |
|---|---|
| Desktop Overlay | Electron 28 (frameless, transparent, click-through) |
| Screen Capture | Electron `desktopCapturer` + Web `getUserMedia` |
| Frame Transport | WebSocket (ws/wss) |
| Backend Framework | Python 3.11 + FastAPI + Uvicorn |
| AI Agent | Google ADK (`google-adk`) |
| Vision Model | Gemini 2.0 Flash (`gemini-2.0-flash-exp`) via `google-genai` |
| Message Queue | Google Cloud Pub/Sub |
| Database | Google Cloud Firestore (native mode) |
| Container Registry | Google Artifact Registry |
| Deployment | Google Cloud Run + Cloud Build |

## License

[MIT](LICENSE) © 2026 Parthasarathi P
