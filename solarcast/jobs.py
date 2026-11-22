"""The three jobs of the application: forecast (every 3 hours), train (weekly), ingest (daily)."""
from __future__ import annotations

import logging
import re
from zoneinfo import ZoneInfo

import pandas as pd

from . import archive, correction, ground, openmeteo
from .monitoring import alert
from .solar import hourly_clear_sky
from .storage import CORRECTIONS_DIR, METRICS_DIR, OUTPUT_DIR, Storage

log = logging.getLogger(__name__)
CORR_RE = re.compile(r"corrections_(\d{8}T\d{4})Z\.csv$")


def _utc_offset_hours(cfg: dict, when: pd.Timestamp) -> float:
    tz = ZoneInfo(cfg["location"]["timezone"])
    return when.tz_convert(tz).utcoffset().total_seconds() / 3600


def _now_utc(now_utc=None) -> pd.Timestamp:
    ts = pd.Timestamp(now_utc) if now_utc is not None else pd.Timestamp.now(tz="UTC")
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def _with_clear_sky(df: pd.DataFrame, cfg: dict, now: pd.Timestamp) -> pd.DataFrame:
    loc = cfg["location"]
    df = df.copy()
    df["clear_sky_ghi"] = hourly_clear_sky(df.index, loc["latitude"], loc["longitude"], _utc_offset_hours(cfg, now)).values
    return df


# ---------------------------------------------------------------- forecast (Steps 2, 4, 5)

def get_forecast(storage: Storage, cfg: dict, now: pd.Timestamp) -> tuple[pd.DataFrame, pd.Timestamp, str]:
    """Step 2: reuse the newest download if younger than max_age_hours, else download again."""
    fcfg = cfg["forecast"]
    max_age = pd.Timedelta(hours=fcfg["max_age_hours"])
    # The scheduler runs every max_age_hours, so a run can find a file a few seconds short of
    # max_age; the tolerance makes sure such a run still downloads a fresh forecast.
    tolerance = pd.Timedelta(minutes=fcfg.get("refresh_tolerance_minutes", 0))
    newest = archive.latest(storage)
    if newest is not None and now - newest[0] < max_age - tolerance:
        log.info("Using cached forecast %s (age %s)", newest[1], now - newest[0])
        return archive.load(storage, newest[1]), newest[0], "cache"
    reason = "no previous download" if newest is None else f"newest is {now - newest[0]} old"
    log.info("Downloading new forecast from Open-Meteo (%s)", reason)
    try:
        df = openmeteo.fetch_forecast(cfg)
    except Exception as exc:
        if newest is None:
            raise
        alert("Open-Meteo download failed (%s); falling back to stale forecast %s", exc, newest[1])
        return archive.load(storage, newest[1]), newest[0], "stale_cache"
    issued = now.floor("min")
    path = archive.save(storage, df, issued)
    log.info("Saved %s", path)
    return df, issued, "download"


def latest_correction(storage: Storage) -> tuple[correction.Fitted, str] | None:
    files = sorted(p for p in storage.list(CORRECTIONS_DIR) if CORR_RE.search(p))
    if not files:
        return None
    path = files[-1]
    table = storage.read_csv(path)
    method = str(table["method"].iloc[0])
    model = None
    if method == "random_forest":
        model_path = path.replace("corrections_", "model_").replace(".csv", ".joblib")
        if storage.exists(model_path):
            model = correction.model_from_bytes(storage.read_bytes(model_path))
        else:
            log.warning("Model file %s missing; using hourly-bias fallback in the table", model_path)
    return correction.Fitted(method, table[["hour", "slope", "offset", "n_samples"]], model), path


def run_forecast(storage: Storage, cfg: dict, now_utc=None) -> dict:
    now = _now_utc(now_utc)
    tz = ZoneInfo(cfg["location"]["timezone"])
    now_local = now.tz_convert(tz).tz_localize(None)
    log.info("Forecast run at %s local (hour %02d)", now_local, now_local.hour)

    raw, issued, source = get_forecast(storage, cfg, now)
    target = cfg["openmeteo"]["target_variable"]
    df = raw.rename(columns={target: "ghi_fc"})
    df = correction.add_features(_with_clear_sky(df, cfg, now))

    # Step 4: apply the newest correction table; raw forecast if none exists
    corr = latest_correction(storage)
    if corr is None:
        log.warning("No correction table found; publishing the raw Open-Meteo forecast")
        df["ghi_corrected"] = df["ghi_fc"]
        method, corr_path = "none", ""
    else:
        fitted, corr_path = corr
        method = fitted.method
        df["ghi_corrected"] = correction.finalize(
            fitted.predict(df), df, cfg["training"]["daylight_min_clear_sky"], cfg["forecast"]["clip_to_clear_sky"])
        log.info("Applied %s correction from %s", method, corr_path)

    # Step 5: day-ahead output (next calendar day, 24 hourly periods 00:00-23:00 local)
    target_day = now_local.normalize() + pd.Timedelta(days=cfg["forecast"]["output_days_ahead"])
    period_start = df.index - pd.Timedelta(hours=1)
    day = df[(period_start >= target_day) & (period_start < target_day + pd.Timedelta(days=1))]
    out = pd.DataFrame({
        "period_start_local": (day.index - pd.Timedelta(hours=1)).strftime("%Y-%m-%d %H:%M"),
        "period_end_local": day.index.strftime("%Y-%m-%d %H:%M"),
        "ghi_raw_wm2": day["ghi_fc"].round(1).values,
        "correction_wm2": (day["ghi_corrected"] - day["ghi_fc"]).round(1).values,
        "ghi_corrected_wm2": day["ghi_corrected"].round(1).values,
        "clear_sky_ghi_wm2": day["clear_sky_ghi"].round(1).values,
        "cloud_cover_pct": day["cloud_cover"].values if "cloud_cover" in day else None,
        "correction_method": method,
        "nwp_issued_utc": issued.strftime("%Y-%m-%dT%H:%MZ"),
        "run_utc": now.strftime("%Y-%m-%dT%H:%MZ"),
    })
    if len(out) < 24:
        alert("only %d of 24 hours available for %s", len(out), target_day.date())
    path = f"{OUTPUT_DIR}/{target_day:%Y-%m-%d}/dayahead_{target_day:%Y%m%d}_run{now:%Y%m%dT%H%M}Z.csv"
    storage.write_csv(path, out)
    storage.write_csv(f"{OUTPUT_DIR}/latest_dayahead.csv", out)
    log.info("Wrote %s (%d rows)", path, len(out))
    return {"output": path, "rows": len(out), "forecast_source": source, "correction": method,
            "correction_file": corr_path, "target_day": str(target_day.date())}


# ---------------------------------------------------------------- training (Step 3)

def build_training_set(storage: Storage, cfg: dict, now: pd.Timestamp) -> pd.DataFrame:
    tz = ZoneInfo(cfg["location"]["timezone"])
    end = now.tz_convert(tz).tz_localize(None).floor("h")
    start = end.normalize() - pd.Timedelta(days=cfg["training"]["lookback_days"])
    log.info("Training window %s to %s", start, end)

    obs = ground.load_hourly_observations(storage, start, end)
    obs = obs.dropna(subset=["ghi_obs"])
    if obs.empty:
        log.warning("No ground observations in window")
        return pd.DataFrame()

    target = cfg["openmeteo"]["target_variable"]
    fc = archive.day_ahead_forecasts(storage, cfg, start, end)
    have = set(fc.index) if len(fc) else set()
    missing = sorted(t for t in obs.index if t not in have)
    if missing and cfg["training"].get("use_historical_api_fallback"):
        first, last = (missing[0] - pd.Timedelta(hours=1)).date(), missing[-1].date()
        try:
            hist = openmeteo.fetch_historical_forecast(cfg, str(first), str(last))
            hist = hist.loc[hist.index.isin(missing)].assign(lead_type="historical_api")
            fc = pd.concat([fc, hist]) if len(fc) else hist
            log.info("Filled %d hours from Open-Meteo historical forecast API", len(hist))
        except Exception as exc:
            log.warning("Historical forecast fallback failed: %s", exc)
    if fc.empty:
        log.warning("No forecasts available for the observation period")
        return pd.DataFrame()

    data = obs[["ghi_obs"]].join(fc.rename(columns={target: "ghi_fc"}), how="inner").dropna(subset=["ghi_fc"])
    data = correction.add_features(_with_clear_sky(data, cfg, now))
    daylight = data["clear_sky_ghi"] >= cfg["training"]["daylight_min_clear_sky"]
    return data[daylight]


def run_training(storage: Storage, cfg: dict, now_utc=None) -> dict:
    now = _now_utc(now_utc)
    tcfg = cfg["training"]
    ground.ingest_new(storage, cfg)
    data = build_training_set(storage, cfg, now)
    if data.empty:
        alert("training skipped, no overlapping forecast and observation data; "
              "previous correction table (if any) stays in use")
        return {"status": "skipped", "reason": "no overlapping forecast and observation data"}

    n_days = data.index.normalize().nunique()
    methods = [m for m in tcfg["candidate_methods"] if m != "random_forest" or n_days >= tcfg["min_days_for_ml"]]
    stamp = now.strftime("%Y%m%dT%H%M")
    evaluation = None
    if n_days >= 2:
        evaluation = correction.leave_one_day_out(data, ["none", *methods], cfg)
        chosen = evaluation.sort_values("rmse").iloc[0]["method"]
        evaluation["selected"] = evaluation["method"] == chosen
        storage.write_csv(f"{METRICS_DIR}/evaluation_{stamp}Z.csv", evaluation.round(3))
        log.info("Leave-one-day-out evaluation:\n%s", evaluation.round(2).to_string(index=False))
        if chosen == "none":
            alert("no correction beat the raw forecast this week (skill <= 0%%); the raw forecast will be published")
    else:
        chosen = tcfg["default_method"]
        log.info("Only %d day(s) of data: no evaluation possible, using default %s", n_days, chosen)

    fitted = correction.fit(chosen, data, cfg)
    window = (str(data.index.min()), str(data.index.max()))
    table = correction.table_to_csv(fitted, now.strftime("%Y-%m-%dT%H:%MZ"), window)
    path = f"{CORRECTIONS_DIR}/corrections_{stamp}Z.csv"
    storage.write_csv(path, table)
    if fitted.model is not None:
        storage.write_bytes(path.replace("corrections_", "model_").replace(".csv", ".joblib"),
                            correction.model_to_bytes(fitted.model))
    numeric = data.select_dtypes("number").columns
    storage.write_csv(f"{METRICS_DIR}/training_data_{stamp}Z.csv", data.assign(**{c: data[c].round(2) for c in numeric}).reset_index())
    meta = {"trained_at_utc": now, "method": chosen, "days": n_days, "samples": len(data),
            "window": window, "lead_types": data["lead_type"].value_counts().to_dict() if "lead_type" in data else {},
            "evaluation": evaluation.round(3).to_dict("records") if evaluation is not None else None}
    storage.write_text(path.replace(".csv", ".json"), correction.dumps_meta(meta))
    log.info("Saved %s correction table %s (%d samples, %d days)", chosen, path, len(data), n_days)
    return {"status": "trained", "method": chosen, "corrections": path, "days": n_days, "samples": len(data)}
