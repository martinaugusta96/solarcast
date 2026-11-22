#!/usr/bin/env bash
# Deploy the Singapore solar forecast to Google Cloud.
#
#   Cloud Storage bucket   : forecast archive, ground files, corrections, outputs
#   Artifact Registry      : container image
#   Cloud Run Jobs         : solarcast-forecast (every 3 h), solarcast-train (weekly), solarcast-ingest (daily)
#   Cloud Scheduler        : triggers the three jobs
#   Cloud Monitoring       : optional e-mail alert on any job error (ALERT_EMAIL)
#
# Usage:  PROJECT_ID=my-project BUCKET=my-solar-bucket ./deploy/deploy_gcp.sh
# Optional:
#   REGION=asia-southeast1                       Singapore region for a production setup (default us-central1)
#   ALERT_EMAIL=admin@example.com                e-mail the admin when a job fails or reports an irregularity
#   DEVELOPERS=user:dev1@example.com,user:...    may deploy and debug the jobs (Cloud Run Developer + bucket write)
#   CLIENTS=user:trader@example.com,group:...    read-only access to the forecasts in the bucket
# Re-running is safe: existing resources are updated instead of re-created.
set -euo pipefail

: "${PROJECT_ID:?set PROJECT_ID}"
: "${BUCKET:?set BUCKET (globally unique bucket name)}"
REGION="${REGION:-us-central1}"               # Cloud Storage Always Free tier; asia-southeast1 for production
REPO="${REPO:-solarcast}"
PREFIX="${PREFIX:-solarcast}"
SA_NAME="${SA_NAME:-solarcast-runner}"
SA="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/solarcast:$(date +%Y%m%d-%H%M%S)"
STORAGE_ROOT="gs://${BUCKET}/${PREFIX}"
TZ_SCHED="Asia/Singapore"
ALERT_EMAIL="${ALERT_EMAIL:-}"
DEVELOPERS="${DEVELOPERS:-}"
CLIENTS="${CLIENTS:-}"

cd "$(dirname "$0")/.."
gcloud config set project "$PROJECT_ID"

echo "== Enabling APIs"
gcloud services enable run.googleapis.com cloudscheduler.googleapis.com \
  artifactregistry.googleapis.com cloudbuild.googleapis.com storage.googleapis.com

echo "== Bucket ${BUCKET}"
gcloud storage buckets describe "gs://${BUCKET}" >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://${BUCKET}" --location="$REGION" --uniform-bucket-level-access

echo "== Service account ${SA}"
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$SA_NAME" --display-name="Solar forecast jobs"
# A new service account takes a few seconds to become visible to IAM, so retry the first binding.
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
    --member="serviceAccount:${SA}" --role="roles/storage.objectAdmin" >/dev/null 2>&1 && break
  [[ $attempt -eq 10 ]] && { echo "Could not grant bucket access to ${SA}"; exit 1; }
  echo "   waiting for the service account to propagate (attempt ${attempt})..."; sleep 6
done
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${SA}" --role="roles/run.invoker" --condition=None >/dev/null

echo "== Container image"
gcloud artifacts repositories describe "$REPO" --location="$REGION" >/dev/null 2>&1 || \
  gcloud artifacts repositories create "$REPO" --repository-format=docker --location="$REGION"
gcloud builds submit --tag "$IMAGE" .

deploy_job () {  # name, args, memory, timeout
  local name="$1" args="$2" mem="$3" timeout="$4"
  local verb=create
  gcloud run jobs describe "$name" --region="$REGION" >/dev/null 2>&1 && verb=update
  gcloud run jobs "$verb" "$name" --region="$REGION" --image="$IMAGE" --args="$args" \
    --service-account="$SA" --set-env-vars="SOLARCAST_STORAGE_ROOT=${STORAGE_ROOT}" \
    --memory="$mem" --cpu=1 --task-timeout="$timeout" --max-retries=1
}

schedule () {  # scheduler name, cron, job name
  local name="$1" cron="$2" job="$3"
  local uri="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${job}:run"
  local verb=create
  gcloud scheduler jobs describe "$name" --location="$REGION" >/dev/null 2>&1 && verb=update
  gcloud scheduler jobs "$verb" http "$name" --location="$REGION" --schedule="$cron" \
    --time-zone="$TZ_SCHED" --uri="$uri" --http-method=POST \
    --oauth-service-account-email="$SA"
}

echo "== Cloud Run Jobs"
deploy_job solarcast-forecast forecast 512Mi 600s
deploy_job solarcast-train    train    1Gi   1800s
deploy_job solarcast-ingest   ingest   512Mi 600s

echo "== Schedules (Singapore time)"
schedule solarcast-forecast-3hourly "5 */3 * * *" solarcast-forecast  # every 3 hours at :05 (00:05, 03:05, ...)
schedule solarcast-ingest-daily    "30 1 * * *" solarcast-ingest     # daily 01:30, after the upload
schedule solarcast-train-weekly    "0 2 * * 1"  solarcast-train      # Mondays 02:00

echo "== Access for people (optional)"
for member in ${DEVELOPERS//,/ }; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="$member" \
    --role="roles/run.developer" --condition=None >/dev/null
  gcloud iam service-accounts add-iam-policy-binding "$SA" --member="$member" \
    --role="roles/iam.serviceAccountUser" >/dev/null
  gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" --member="$member" \
    --role="roles/storage.objectAdmin" >/dev/null
  echo "   developer: $member"
done
for member in ${CLIENTS//,/ }; do
  gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" --member="$member" \
    --role="roles/storage.objectViewer" >/dev/null
  echo "   client (read-only): $member"
done

if [[ -n "$ALERT_EMAIL" ]]; then
  echo "== Alert e-mail to ${ALERT_EMAIL}"
  gcloud services enable monitoring.googleapis.com logging.googleapis.com
  CHANNEL="$(gcloud beta monitoring channels list \
    --filter="type=\"email\" AND labels.email_address=\"${ALERT_EMAIL}\"" --format="value(name)" | head -n1)"
  if [[ -z "$CHANNEL" ]]; then
    CHANNEL="$(gcloud beta monitoring channels create --display-name="SolarCast admin" \
      --type=email --channel-labels="email_address=${ALERT_EMAIL}" --format="value(name)")"
  fi
  POLICY_NAME="SolarCast job error"
  if [[ -z "$(gcloud alpha monitoring policies list --filter="displayName=\"${POLICY_NAME}\"" --format="value(name)")" ]]; then
    POLICY_FILE="$(mktemp)"
    # Fires on any ERROR from a solarcast job: crashes, failed downloads, skipped training,
    # incomplete output and weeks where no correction beats the raw forecast (SOLARCAST_ALERT).
    cat > "$POLICY_FILE" <<JSON
{
  "displayName": "${POLICY_NAME}",
  "combiner": "OR",
  "conditions": [{
    "displayName": "ERROR logged by a SolarCast job",
    "conditionMatchedLog": {
      "filter": "resource.type=\"cloud_run_job\" AND resource.labels.job_name=~\"^solarcast-\" AND severity>=ERROR"
    }
  }],
  "alertStrategy": {"notificationRateLimit": {"period": "3600s"}, "autoClose": "86400s"},
  "notificationChannels": ["${CHANNEL}"]
}
JSON
    gcloud alpha monitoring policies create --policy-from-file="$POLICY_FILE"
    rm -f "$POLICY_FILE"
  fi
fi

echo "== First forecast run"
gcloud run jobs execute solarcast-forecast --region="$REGION" --wait

cat <<MSG

Deployed. Useful commands:
  Upload a ground file : gcloud storage cp realtime-ghi-QC-YYYY-MM-DD.csv ${STORAGE_ROOT}/ground/raw/
  Latest forecast      : gcloud storage cat ${STORAGE_ROOT}/output/latest_dayahead.csv
  Train now            : gcloud run jobs execute solarcast-train --region=${REGION} --wait
  Logs                 : gcloud logging read 'resource.type="cloud_run_job"' --limit=50
MSG
