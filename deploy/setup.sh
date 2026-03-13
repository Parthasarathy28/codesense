#!/usr/bin/env bash
# CodeSense - One-Command GCP Setup Script
#
# Usage:
#   chmod +x deploy/setup.sh
#   ./deploy/setup.sh
#
# Prerequisites:
#   - gcloud CLI installed and authenticated (gcloud auth login)
#   - A GCP project already created
#   - Billing enabled on the project
#
# What this script does:
#   1. Sets the active GCP project
#   2. Enables all required GCP APIs
#   3. Creates Pub/Sub topic + subscription
#   4. Creates Firestore database (native mode)
#   5. Creates Artifact Registry repository
#   6. Creates a dedicated service account with least-privilege IAM roles
#   7. Stores secrets in Secret Manager
#   8. Prints next steps

set -euo pipefail

# ── Colours for output ─────────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
RESET='\033[0m'

info()    { echo -e "${CYAN}[INFO]${RESET} $*"; }
success() { echo -e "${GREEN}[OK]${RESET}   $*"; }
warn()    { echo -e "${YELLOW}[WARN]${RESET} $*"; }
error()   { echo -e "${RED}[ERROR]${RESET} $*" >&2; exit 1; }
header()  { echo -e "\n${BOLD}${CYAN}══ $* ══${RESET}"; }

# ── Configuration ──────────────────────────────────────────────────────────────

# Prompt for project ID if not already set
if [ -z "${GOOGLE_CLOUD_PROJECT:-}" ]; then
  echo -n "Enter your GCP Project ID: "
  read -r GOOGLE_CLOUD_PROJECT
fi

export GOOGLE_CLOUD_PROJECT

REGION="${REGION:-us-central1}"
PUBSUB_TOPIC="codesense-frames"
PUBSUB_SUBSCRIPTION="${PUBSUB_TOPIC}-sub"
FIRESTORE_REGION="us-central"
AR_REPO="codesense"
SA_NAME="codesense-sa"
SA_EMAIL="${SA_NAME}@${GOOGLE_CLOUD_PROJECT}.iam.gserviceaccount.com"

echo ""
echo -e "${BOLD}CodeSense GCP Setup${RESET}"
echo -e "Project  : ${GOOGLE_CLOUD_PROJECT}"
echo -e "Region   : ${REGION}"
echo ""

# ── 1. Set active project ──────────────────────────────────────────────────────
header "Setting active project"
gcloud config set project "${GOOGLE_CLOUD_PROJECT}"
success "Project set to ${GOOGLE_CLOUD_PROJECT}"

# ── 2. Enable APIs ─────────────────────────────────────────────────────────────
header "Enabling GCP APIs"
APIS=(
  "run.googleapis.com"
  "pubsub.googleapis.com"
  "firestore.googleapis.com"
  "aiplatform.googleapis.com"
  "artifactregistry.googleapis.com"
  "cloudbuild.googleapis.com"
  "secretmanager.googleapis.com"
  "iam.googleapis.com"
)

gcloud services enable "${APIS[@]}" --project="${GOOGLE_CLOUD_PROJECT}"
success "All APIs enabled"

# ── 3. Pub/Sub topic + subscription ───────────────────────────────────────────
header "Creating Pub/Sub resources"

if gcloud pubsub topics describe "${PUBSUB_TOPIC}" --project="${GOOGLE_CLOUD_PROJECT}" &>/dev/null; then
  warn "Pub/Sub topic '${PUBSUB_TOPIC}' already exists — skipping"
else
  gcloud pubsub topics create "${PUBSUB_TOPIC}" --project="${GOOGLE_CLOUD_PROJECT}"
  success "Created Pub/Sub topic: ${PUBSUB_TOPIC}"
fi

if gcloud pubsub subscriptions describe "${PUBSUB_SUBSCRIPTION}" --project="${GOOGLE_CLOUD_PROJECT}" &>/dev/null; then
  warn "Pub/Sub subscription '${PUBSUB_SUBSCRIPTION}' already exists — skipping"
else
  gcloud pubsub subscriptions create "${PUBSUB_SUBSCRIPTION}" \
    --topic="${PUBSUB_TOPIC}" \
    --ack-deadline=60 \
    --message-retention-duration=600s \
    --project="${GOOGLE_CLOUD_PROJECT}"
  success "Created Pub/Sub subscription: ${PUBSUB_SUBSCRIPTION}"
fi

# ── 4. Firestore database ──────────────────────────────────────────────────────
header "Creating Firestore database"

if gcloud firestore databases describe --project="${GOOGLE_CLOUD_PROJECT}" &>/dev/null; then
  warn "Firestore database already exists — skipping"
else
  gcloud firestore databases create \
    --location="${FIRESTORE_REGION}" \
    --type=firestore-native \
    --project="${GOOGLE_CLOUD_PROJECT}"
  success "Created Firestore database (native mode, region=${FIRESTORE_REGION})"
fi

# ── 5. Artifact Registry repository ───────────────────────────────────────────
header "Creating Artifact Registry repository"

if gcloud artifacts repositories describe "${AR_REPO}" \
    --location="${REGION}" --project="${GOOGLE_CLOUD_PROJECT}" &>/dev/null; then
  warn "Artifact Registry repo '${AR_REPO}' already exists — skipping"
else
  gcloud artifacts repositories create "${AR_REPO}" \
    --repository-format=docker \
    --location="${REGION}" \
    --description="CodeSense Docker images" \
    --project="${GOOGLE_CLOUD_PROJECT}"
  success "Created Artifact Registry repo: ${AR_REPO} (${REGION})"
fi

# ── 6. Service account ─────────────────────────────────────────────────────────
header "Creating service account"

if gcloud iam service-accounts describe "${SA_EMAIL}" --project="${GOOGLE_CLOUD_PROJECT}" &>/dev/null; then
  warn "Service account '${SA_EMAIL}' already exists — skipping creation"
else
  gcloud iam service-accounts create "${SA_NAME}" \
    --display-name="CodeSense Backend" \
    --project="${GOOGLE_CLOUD_PROJECT}"
  success "Created service account: ${SA_EMAIL}"
fi

info "Granting IAM roles to ${SA_EMAIL}..."
ROLES=(
  "roles/pubsub.publisher"
  "roles/pubsub.subscriber"
  "roles/datastore.user"           # Firestore access
  "roles/aiplatform.user"          # Vertex AI / Gemini access
  "roles/secretmanager.secretAccessor"
  "roles/logging.logWriter"
)

for ROLE in "${ROLES[@]}"; do
  gcloud projects add-iam-policy-binding "${GOOGLE_CLOUD_PROJECT}" \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="${ROLE}" \
    --quiet
  info "  Granted ${ROLE}"
done
success "IAM roles configured"

# ── 7. Secret Manager secrets ──────────────────────────────────────────────────
header "Configuring Secret Manager"

# Store project ID as a secret (used by Cloud Run env var injection)
if gcloud secrets describe "gcp-project-id" --project="${GOOGLE_CLOUD_PROJECT}" &>/dev/null; then
  warn "Secret 'gcp-project-id' already exists — skipping"
else
  echo -n "${GOOGLE_CLOUD_PROJECT}" | \
    gcloud secrets create "gcp-project-id" \
      --data-file=- \
      --project="${GOOGLE_CLOUD_PROJECT}"
  success "Created secret: gcp-project-id"
fi

# Create placeholder for Gemini API key (user fills this in)
if gcloud secrets describe "gemini-api-key" --project="${GOOGLE_CLOUD_PROJECT}" &>/dev/null; then
  warn "Secret 'gemini-api-key' already exists — update it manually if needed"
  warn "  Run: echo -n 'YOUR_KEY' | gcloud secrets versions add gemini-api-key --data-file=-"
else
  info "Creating placeholder secret for Gemini API key..."
  echo -n "REPLACE_WITH_REAL_KEY" | \
    gcloud secrets create "gemini-api-key" \
      --data-file=- \
      --project="${GOOGLE_CLOUD_PROJECT}"
  warn "IMPORTANT: Update the 'gemini-api-key' secret with your real Gemini API key:"
  warn "  echo -n 'YOUR_GEMINI_KEY' | gcloud secrets versions add gemini-api-key --data-file=- --project=${GOOGLE_CLOUD_PROJECT}"
fi

# Grant Cloud Run SA access to secrets
gcloud secrets add-iam-policy-binding "gemini-api-key" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/secretmanager.secretAccessor" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --quiet

gcloud secrets add-iam-policy-binding "gcp-project-id" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/secretmanager.secretAccessor" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --quiet

success "Secret Manager configured"

# ── 8. Configure Docker for Artifact Registry ──────────────────────────────────
header "Configuring Docker authentication"
gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet
success "Docker configured for ${REGION}-docker.pkg.dev"

# ── Summary ────────────────────────────────────────────────────────────────────
echo ""
echo -e "${BOLD}${GREEN}✓ GCP setup complete!${RESET}"
echo ""
echo -e "${BOLD}Next steps:${RESET}"
echo ""
echo -e "  1. Update the Gemini API key secret:"
echo -e "     ${CYAN}echo -n 'YOUR_KEY' | gcloud secrets versions add gemini-api-key --data-file=- --project=${GOOGLE_CLOUD_PROJECT}${RESET}"
echo ""
echo -e "  2. Build and deploy the backend:"
echo -e "     ${CYAN}gcloud builds submit --config deploy/cloudbuild.yaml .${RESET}"
echo ""
echo -e "  3. Get the Cloud Run URL:"
echo -e "     ${CYAN}gcloud run services describe codesense-backend --region ${REGION} --format 'value(status.url)'${RESET}"
echo ""
echo -e "  4. Update CLOUD_RUN_WS_URL in the Electron app:"
echo -e "     Set it to wss://YOUR_CLOUD_RUN_URL/stream in electron-app/.env"
echo ""
echo -e "  5. Start the Electron app:"
echo -e "     ${CYAN}cd electron-app && npm install && npm start${RESET}"
echo ""
