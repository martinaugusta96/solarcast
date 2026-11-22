#!/usr/bin/env bash
# =====================================================================================
# SolarCast SG: build the whole Google Cloud architecture with raw gcloud commands
# =====================================================================================
# Plain command sequence, top to bottom. Run it from the app/ folder (the folder that holds
# the Dockerfile), or copy and paste the commands one at a time into Cloud Shell.
#
# What it builds:
#   Cloud Storage bucket     forecast archive, ground files, corrections, outputs
#   Service account          identity the jobs and the scheduler run as
#   Artifact Registry        Docker repository holding the container image
#   Cloud Build              builds the container image from the Dockerfile
#   Cloud Run Jobs           solarcast-forecast, solarcast-train, solarcast-ingest
#   Cloud Scheduler          three triggers in Singapore time
#   IAM                      developer and client access
#   Cloud Monitoring         e-mail alert on any ERROR logged by a solarcast job
#   Cloud Logging            structured job logs (on by default, nothing to create)
#
# Prerequisites: the gcloud CLI installed and logged in (gcloud auth login), and a
# billing account (the GCP Free Trial creates one).
# =====================================================================================

set -e

# -------------------------------------------------------------------------------------
# 0. Values to fill in once (everything below uses them)
# -------------------------------------------------------------------------------------
PROJECT_ID="my-solarcast-project"            # globally unique project id
BILLING_ACCOUNT="000000-000000-000000"        # from: gcloud billing accounts list
REGION="us-central1"                          # asia-southeast1 for a Singapore production setup
BUCKET="my-solarcast-project-data"            # globally unique bucket name
ALERT_EMAIL="admin@example.com"               # admin who receives job failure e-mails
DEVELOPER="user:developer@example.com"        # may deploy and debug the jobs
CLIENT="user:client@example.com"              # read-only access to the forecasts

SA_NAME="solarcast-runner"
SA="solarcast-runner@${PROJECT_ID}.iam.gserviceaccount.com"
REPO="solarcast"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/solarcast:v1"
STORAGE_ROOT="gs://${BUCKET}/solarcast"

# -------------------------------------------------------------------------------------
# 1. Project and billing (skip the first two commands if the project already exists)
# -------------------------------------------------------------------------------------
# Create the project
gcloud projects create "${PROJECT_ID}" --name="SolarCast SG"

# Link the billing account (needed even for the free tier)
gcloud billing projects link "${PROJECT_ID}" --billing-account="${BILLING_ACCOUNT}"

# Make it the active project for every command below
gcloud config set project "${PROJECT_ID}"

# -------------------------------------------------------------------------------------
# 2. Enable the Google Cloud APIs the architecture uses
# -------------------------------------------------------------------------------------
gcloud services enable \
  run.googleapis.com \
  cloudscheduler.googleapis.com \
  artifactregistry.googleapis.com \
  cloudbuild.googleapis.com \
  storage.googleapis.com \
  iam.googleapis.com \
  monitoring.googleapis.com \
  logging.googleapis.com

# -------------------------------------------------------------------------------------
# 3. Cloud Storage: the data bucket
# -------------------------------------------------------------------------------------
# Create the bucket in the chosen region with uniform (bucket-level) access control
gcloud storage buckets create "gs://${BUCKET}" \
  --location="${REGION}" \
  --uniform-bucket-level-access

# -------------------------------------------------------------------------------------
# 4. Service account for the jobs and the scheduler
# -------------------------------------------------------------------------------------
# Create the service account
gcloud iam service-accounts create "${SA_NAME}" \
  --display-name="Solar forecast jobs"

# Give IAM a moment to see the new service account before granting roles to it
sleep 30

# Let the service account read and write objects in the data bucket only
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member="serviceAccount:${SA}" \
  --role="roles/storage.objectAdmin"

# Let the service account start Cloud Run Jobs (used by Cloud Scheduler)
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${SA}" \
  --role="roles/run.invoker" \
  --condition=None

# -------------------------------------------------------------------------------------
# 5. Artifact Registry and Cloud Build: the container image
# -------------------------------------------------------------------------------------
# Create a Docker repository for the image
gcloud artifacts repositories create "${REPO}" \
  --repository-format=docker \
  --location="${REGION}" \
  --description="SolarCast container images"

# Keep only the newest 2 images so the repository stays under the free 0.5 GB
cat > cleanup-policy.json <<'JSON'
[
  {"name": "keep-newest-2", "action": {"type": "Keep"}, "mostRecentVersions": {"keepCount": 2}},
  {"name": "delete-older", "action": {"type": "Delete"}, "condition": {"tagState": "any", "olderThan": "1d"}}
]
JSON
gcloud artifacts repositories set-cleanup-policies "${REPO}" \
  --location="${REGION}" \
  --policy=cleanup-policy.json \
  --no-dry-run

# Build the image from the Dockerfile in this folder and push it to the repository
gcloud builds submit --tag "${IMAGE}" .

# -------------------------------------------------------------------------------------
# 6. Cloud Run Jobs: one image, three jobs (the argument picks the job)
# -------------------------------------------------------------------------------------
# Forecast job: downloads Open-Meteo, applies the correction, writes the day-ahead forecast
gcloud run jobs create solarcast-forecast \
  --region="${REGION}" \
  --image="${IMAGE}" \
  --args=forecast \
  --service-account="${SA}" \
  --set-env-vars="SOLARCAST_STORAGE_ROOT=${STORAGE_ROOT}" \
  --memory=512Mi \
  --cpu=1 \
  --task-timeout=600s \
  --max-retries=1

# Training job: compares past forecasts with ground data and picks the best correction
gcloud run jobs create solarcast-train \
  --region="${REGION}" \
  --image="${IMAGE}" \
  --args=train \
  --service-account="${SA}" \
  --set-env-vars="SOLARCAST_STORAGE_ROOT=${STORAGE_ROOT}" \
  --memory=1Gi \
  --cpu=1 \
  --task-timeout=1800s \
  --max-retries=1

# Ingest job: turns uploaded 1-minute station files into island-average hourly GHI
gcloud run jobs create solarcast-ingest \
  --region="${REGION}" \
  --image="${IMAGE}" \
  --args=ingest \
  --service-account="${SA}" \
  --set-env-vars="SOLARCAST_STORAGE_ROOT=${STORAGE_ROOT}" \
  --memory=512Mi \
  --cpu=1 \
  --task-timeout=600s \
  --max-retries=1

# -------------------------------------------------------------------------------------
# 7. Cloud Scheduler: the three triggers (Singapore time)
# -------------------------------------------------------------------------------------
# Forecast every 3 hours at :05 (00:05, 03:05, 06:05 ...)
gcloud scheduler jobs create http solarcast-forecast-3hourly \
  --location="${REGION}" \
  --schedule="5 */3 * * *" \
  --time-zone="Asia/Singapore" \
  --uri="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/solarcast-forecast:run" \
  --http-method=POST \
  --oauth-service-account-email="${SA}"

# Ingest every day at 01:30, after the daily ground file upload
gcloud scheduler jobs create http solarcast-ingest-daily \
  --location="${REGION}" \
  --schedule="30 1 * * *" \
  --time-zone="Asia/Singapore" \
  --uri="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/solarcast-ingest:run" \
  --http-method=POST \
  --oauth-service-account-email="${SA}"

# Train every Monday at 02:00
gcloud scheduler jobs create http solarcast-train-weekly \
  --location="${REGION}" \
  --schedule="0 2 * * 1" \
  --time-zone="Asia/Singapore" \
  --uri="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/solarcast-train:run" \
  --http-method=POST \
  --oauth-service-account-email="${SA}"

# -------------------------------------------------------------------------------------
# 8. IAM: access for people
# -------------------------------------------------------------------------------------
# Developer: deploy and debug the Cloud Run Jobs
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="${DEVELOPER}" \
  --role="roles/run.developer" \
  --condition=None

# Developer: allowed to run jobs as the solarcast service account
gcloud iam service-accounts add-iam-policy-binding "${SA}" \
  --member="${DEVELOPER}" \
  --role="roles/iam.serviceAccountUser"

# Developer: read and write the data bucket
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member="${DEVELOPER}" \
  --role="roles/storage.objectAdmin"

# Client: read-only access to the forecasts in the bucket
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member="${CLIENT}" \
  --role="roles/storage.objectViewer"

# -------------------------------------------------------------------------------------
# 9. Cloud Monitoring: e-mail the admin on any job error
# -------------------------------------------------------------------------------------
# Create the e-mail notification channel (Google sends a verification e-mail)
gcloud beta monitoring channels create \
  --display-name="SolarCast admin" \
  --type=email \
  --channel-labels="email_address=${ALERT_EMAIL}"

# Look up the channel id just created
CHANNEL=$(gcloud beta monitoring channels list \
  --filter="type=\"email\" AND labels.email_address=\"${ALERT_EMAIL}\"" \
  --format="value(name)" --limit=1)

# Alert policy: fires on any ERROR (crash, failed download, SOLARCAST_ALERT) from a solarcast job
cat > alert-policy.json <<JSON
{
  "displayName": "SolarCast job error",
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
gcloud alpha monitoring policies create --policy-from-file=alert-policy.json

# -------------------------------------------------------------------------------------
# 10. First run and checks
# -------------------------------------------------------------------------------------
# Upload a ground sensor file (1-minute data from the 25 stations)
gcloud storage cp realtime-ghi-QC-2026-06-05.csv "${STORAGE_ROOT}/ground/raw/"

# Run the three jobs once, in pipeline order, and wait for each to finish
gcloud run jobs execute solarcast-ingest --region="${REGION}" --wait
gcloud run jobs execute solarcast-train --region="${REGION}" --wait
gcloud run jobs execute solarcast-forecast --region="${REGION}" --wait

# List what the jobs wrote to the bucket
gcloud storage ls -r "${STORAGE_ROOT}/"

# Print tomorrow's 24 hourly GHI values
gcloud storage cat "${STORAGE_ROOT}/output/latest_dayahead.csv"

# Show the three schedules
gcloud scheduler jobs list --location="${REGION}"

# Show the latest job logs
gcloud logging read 'resource.type="cloud_run_job"' --limit=50

# -------------------------------------------------------------------------------------
# 11. Tear down when finished (commented out on purpose)
# -------------------------------------------------------------------------------------
# gcloud scheduler jobs delete solarcast-forecast-3hourly --location="${REGION}" --quiet
# gcloud scheduler jobs delete solarcast-ingest-daily --location="${REGION}" --quiet
# gcloud scheduler jobs delete solarcast-train-weekly --location="${REGION}" --quiet
# gcloud run jobs delete solarcast-forecast --region="${REGION}" --quiet
# gcloud run jobs delete solarcast-train --region="${REGION}" --quiet
# gcloud run jobs delete solarcast-ingest --region="${REGION}" --quiet
# gcloud artifacts repositories delete "${REPO}" --location="${REGION}" --quiet
# gcloud storage rm -r "gs://${BUCKET}"
# gcloud iam service-accounts delete "${SA}" --quiet
# gcloud projects delete "${PROJECT_ID}"
