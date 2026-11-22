#!/usr/bin/env bash
# =====================================================================================
# SolarCast SG: one-time Google Cloud set-up for the GitHub Actions pipeline
# =====================================================================================
# Run once, from Cloud Shell or any machine with gcloud, AFTER the app is deployed
# (deploy_gcp.sh). It only ADDS resources; the three running Cloud Run jobs, their
# Cloud Scheduler triggers and the solarcast-runner service account are not changed.
#
# What it creates:
#   1. Service account solarcast-deployer, used only by GitHub Actions, with:
#        - Artifact Registry Writer on the solarcast repository (push images)
#        - Cloud Run Developer on the project (update and run jobs)
#        - Service Account User on solarcast-runner (jobs keep running as that account)
#        - Storage Object Viewer on the bucket (read the smoke-test output)
#   2. Workload Identity Federation pool "github" + OIDC provider, accepting tokens
#      ONLY from your repository's main branch. No JSON key is created or stored.
#   3. Artifact Registry cleanup policy: keep the 10 newest images, delete images older
#      than 30 days. Images already running (date-stamped and eval- tags) are kept.
#   4. Bucket lifecycle rule: delete smoke-test files under ci-smoke/ after 7 days.
#
# Usage:
#   PROJECT_ID=my-project BUCKET=my-bucket GITHUB_REPO=owner/solarcast \
#     ./deploy/setup_github_cicd.sh
# Optional: REGION (default us-central1), REPO (default solarcast), DRY_RUN_CLEANUP=false
# Re-running is safe.
# =====================================================================================
set -euo pipefail

: "${PROJECT_ID:?set PROJECT_ID}"
: "${BUCKET:?set BUCKET}"
: "${GITHUB_REPO:?set GITHUB_REPO as owner/name}"
REGION="${REGION:-us-central1}"
REPO="${REPO:-solarcast}"
POOL="github"
PROVIDER="github-oidc"
DEPLOYER_NAME="solarcast-deployer"
DEPLOYER="${DEPLOYER_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
RUNNER="solarcast-runner@${PROJECT_ID}.iam.gserviceaccount.com"
DRY_RUN_CLEANUP="${DRY_RUN_CLEANUP:-true}"   # first run the cleanup policy in dry-run mode

gcloud config set project "$PROJECT_ID"
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"

echo "== APIs"
gcloud services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com \
  run.googleapis.com artifactregistry.googleapis.com

echo "== Deployer service account ${DEPLOYER}"
gcloud iam service-accounts describe "$DEPLOYER" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$DEPLOYER_NAME" --display-name="SolarCast GitHub Actions deployer"
sleep 5   # a new service account takes a few seconds to become visible to IAM

gcloud artifacts repositories add-iam-policy-binding "$REPO" --location="$REGION" \
  --member="serviceAccount:${DEPLOYER}" --role="roles/artifactregistry.writer" >/dev/null
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${DEPLOYER}" --role="roles/run.developer" --condition=None >/dev/null
gcloud iam service-accounts add-iam-policy-binding "$RUNNER" \
  --member="serviceAccount:${DEPLOYER}" --role="roles/iam.serviceAccountUser" >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member="serviceAccount:${DEPLOYER}" --role="roles/storage.objectViewer" >/dev/null

echo "== Workload Identity Federation (only ${GITHUB_REPO}, branch main)"
gcloud iam workload-identity-pools describe "$POOL" --location=global >/dev/null 2>&1 || \
  gcloud iam workload-identity-pools create "$POOL" --location=global --display-name="GitHub Actions"
gcloud iam workload-identity-pools providers describe "$PROVIDER" --location=global \
  --workload-identity-pool="$POOL" >/dev/null 2>&1 || \
  gcloud iam workload-identity-pools providers create-oidc "$PROVIDER" --location=global \
    --workload-identity-pool="$POOL" --display-name="GitHub OIDC" \
    --issuer-uri="https://token.actions.githubusercontent.com" \
    --attribute-mapping="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
    --attribute-condition="assertion.repository=='${GITHUB_REPO}' && assertion.ref=='refs/heads/main'"
gcloud iam service-accounts add-iam-policy-binding "$DEPLOYER" \
  --role="roles/iam.workloadIdentityUser" \
  --member="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/attribute.repository/${GITHUB_REPO}" >/dev/null

echo "== Artifact Registry cleanup policy (dry run: ${DRY_RUN_CLEANUP})"
POLICY_FILE="$(mktemp)"
cat > "$POLICY_FILE" <<'JSON'
[
  {"name": "keep-10-newest", "action": {"type": "Keep"},
   "mostRecentVersions": {"packageNamePrefixes": ["solarcast"], "keepCount": 10}},
  {"name": "keep-pre-cicd-images", "action": {"type": "Keep"},
   "condition": {"tagState": "tagged", "tagPrefixes": ["2026", "eval-"]}},
  {"name": "delete-older-than-30-days", "action": {"type": "Delete"},
   "condition": {"tagState": "any", "olderThan": "30d"}}
]
JSON
if [[ "$DRY_RUN_CLEANUP" == "true" ]]; then
  gcloud artifacts repositories set-cleanup-policies "$REPO" --location="$REGION" \
    --policy="$POLICY_FILE" --dry-run
else
  gcloud artifacts repositories set-cleanup-policies "$REPO" --location="$REGION" \
    --policy="$POLICY_FILE" --no-dry-run
fi
rm -f "$POLICY_FILE"

echo "== Bucket lifecycle: delete ci-smoke/ files after 7 days"
if [[ -n "$(gcloud storage buckets describe "gs://${BUCKET}" --format='value(lifecycle_config)')" ]]; then
  echo "   the bucket already has lifecycle rules; add the ci-smoke/ rule by hand to avoid replacing them"
else
  LIFECYCLE_FILE="$(mktemp)"
  echo '{"rule":[{"action":{"type":"Delete"},"condition":{"age":7,"matchesPrefix":["ci-smoke/"]}}]}' > "$LIFECYCLE_FILE"
  gcloud storage buckets update "gs://${BUCKET}" --lifecycle-file="$LIFECYCLE_FILE"
  rm -f "$LIFECYCLE_FILE"
fi

cat <<MSG

Done. Add these as repository variables (GitHub -> Settings -> Secrets and variables
-> Actions -> Variables). None of them is a secret.

  GCP_PROJECT_ID    ${PROJECT_ID}
  GCP_REGION        ${REGION}
  AR_REPO           ${REPO}
  GCS_BUCKET        ${BUCKET}
  RUNNER_SA         ${RUNNER}
  GCP_DEPLOYER_SA   ${DEPLOYER}
  GCP_WIF_PROVIDER  projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/providers/${PROVIDER}

Then create the Environment "production" with yourself as required reviewer, and protect
the main branch (see CICD.md).

Undo (removes only what this script added):
  gcloud iam workload-identity-pools delete ${POOL} --location=global --quiet
  gcloud iam service-accounts delete ${DEPLOYER} --quiet
  gcloud artifacts repositories delete-cleanup-policies ${REPO} --location=${REGION} \\
    --policynames=keep-10-newest,keep-pre-cicd-images,delete-older-than-30-days
  gcloud run jobs delete smoke-solarcast-forecast --region=${REGION} --quiet
MSG
