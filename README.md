# SolarCast SG: day-ahead solar irradiance forecast for Singapore

Open-Meteo NWP forecasts of global horizontal irradiance (GHI), corrected every week with
island-average ground observations from 25 sensors, deployed on Google Cloud.

## Jobs

| Script | Job | When | What it does |
|--------|-----|------|--------------|
| `forecast.py` | forecast | every 3 hours | Reuses the newest Open-Meteo download if under 3 h old (a manual run in between), otherwise downloads a new one (today + 2 days) and archives it. Applies the newest correction table by hour of day (raw forecast if there is none). Writes the next-day 24 h forecast. |
| `train_bias.py` | train | weekly | Ingests new ground files, pairs the last 5 days of observations with archived day-ahead forecasts (Open-Meteo historical API fills gaps), compares correction methods by leave-one-day-out validation and saves the best one. |
| `ingest_ground.py` | ingest | daily | QC + island average of newly uploaded 1-minute sensor files, plus a per-station availability report. |
| `evaluate_forecast.py` | evaluate | manual | Accuracy check: scores the last published day-ahead forecast (raw and corrected) against the island-average ground GHI for the same daylight hours. Reports n, MBE, MAE, RMSE, nRMSE and skill of corrected vs raw. |

## Run locally

```bash
pip install -r requirements.txt
python forecast.py                    # writes data/output/...
cp realtime-ghi-QC-2026-06-05.csv data/ground/raw/
python ingest_ground.py
python train_bias.py
python forecast.py --now 2026-06-06T00:00   # pretend time (UTC) for back-testing
python evaluate_forecast.py                 # accuracy of the newest forecast day that has ground data
python evaluate_forecast.py --day 2026-10-20                       # a specific day
python evaluate_forecast.py --file ghi_forecast_2026-10-20.csv     # a downloaded forecast CSV
python -m pytest -q tests                   # offline tests, no network needed
```

## Data layout (local `data/` folder or `gs://BUCKET/solarcast/`)

```
raw_forecast/YYYY-MM/openmeteo_<issued UTC>Z.csv   every download (archive)
ground/raw/realtime-ghi-QC-YYYY-MM-DD.csv          your daily uploads
ground/hourly/ground_hourly_YYYY-MM-DD.csv         island-average hourly GHI
ground/hourly/qc/station_report_YYYY-MM-DD.csv     per-station daylight availability
corrections/corrections_<UTC>Z.csv (+ .json, .joblib)   weekly correction table, metadata, RF model
metrics/evaluation_<UTC>Z.csv                      method comparison (MAE, RMSE, skill)
metrics/training_data_<UTC>Z.csv                   the paired data used for training
accuracy/accuracy_<day>.csv (+ _hourly.csv)         accuracy check: raw vs corrected vs actual
output/YYYY-MM-DD/dayahead_<day>_run<UTC>Z.csv     day-ahead forecast per run
output/latest_dayahead.csv                         newest day-ahead forecast
```

## Output columns

`period_start_local, period_end_local, ghi_raw_wm2, correction_wm2, ghi_corrected_wm2,
clear_sky_ghi_wm2, cloud_cover_pct, correction_method, nwp_issued_utc, run_utc`

Rows are the 24 hourly periods of the next day in Singapore time (00:00-01:00 ... 23:00-24:00).
Values are period means in W/m2, the same convention as Open-Meteo.

## Key design decisions

- **Variable**: Open-Meteo `shortwave_radiation` = GHI in W/m2, the equivalent of ECMWF SSRD
  (which ECMWF publishes accumulated in J/m2).
- **Time alignment**: Open-Meteo's 10:00 value is the mean of 09:00-10:00. Ground minutes 09:01-10:00
  are averaged and labelled 10:00, so both series describe exactly the same hour.
- **Station averaging**: per minute, mean of stations with valid data (>= 5 stations); per hour,
  >= 45 valid minutes. Several stations report 0 at night but nothing in daylight, so plain
  averaging with zeros would be wrong.
- **Correction methods**: `none`, `hourly_bias`, `hourly_linear`, `random_forest`. All are
  scored by leave-one-day-out RMSE; the best is saved. With one day of data, `hourly_bias` is used.
- **Physical limits**: night stays 0; corrected values are clipped to [0, clear-sky GHI].
- **Resilience**: failed downloads retry 3 times, then fall back to the newest archived forecast.
- **Alerts**: irregularities (failed download, incomplete output, failed ingest, skipped training,
  no correction beating the raw forecast, a crashed job) are logged at ERROR with the tag
  `SOLARCAST_ALERT`. In Cloud Run, logs are JSON so Cloud Logging keeps their severity.

## Deploy to Google Cloud

```bash
PROJECT_ID=my-project BUCKET=my-unique-bucket ./deploy/deploy_gcp.sh

# optional extras
REGION=asia-southeast1 \
ALERT_EMAIL=admin@example.com \
DEVELOPERS=user:dev@example.com \
CLIENTS=user:trader@example.com,group:ops@example.com \
PROJECT_ID=my-project BUCKET=my-unique-bucket ./deploy/deploy_gcp.sh
```

Creates the bucket, service account, image, three Cloud Run Jobs and three Cloud Scheduler
triggers (forecast every 3 hours, ingest daily 01:30, train Mondays 02:00, Singapore time),
then runs the first forecast. The default region is `us-central1`, where Cloud Storage's
Always Free tier applies; use `REGION=asia-southeast1` (Singapore) for a production setup.

Access: the jobs run as a dedicated service account (write access to this bucket only).
`DEVELOPERS` get Cloud Run Developer plus bucket write access, `CLIENTS` get read-only
access to the bucket, and the project owner acts as admin. `ALERT_EMAIL` creates a Cloud
Monitoring e-mail channel and an alert policy that fires on any ERROR logged by a solarcast job.

## CI/CD

GitHub Actions pipeline (CI on pull requests, CD to the three scheduled Cloud Run Jobs; the accuracy check is run manually on merge to main,
with a smoke test, an approval gate and rollback): see [CICD.md](CICD.md).
