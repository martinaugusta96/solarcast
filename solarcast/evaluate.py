"""Accuracy check: score a published day-ahead forecast (raw and corrected) against the
island-average ground observations for the same hours.

By default the newest day-ahead forecast whose day already has ground data is scored.
Only daylight hours are scored (same rule as training), so the night zeros do not flatter
the result.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

import pandas as pd

from . import correction, ground
from .storage import ACCURACY_DIR, OUTPUT_DIR, Storage

log = logging.getLogger(__name__)
OUT_RE = re.compile(r"dayahead_(\d{8})_run(\d{8}T\d{4})Z\.csv$")


def list_outputs(storage: Storage) -> list[tuple[pd.Timestamp, str, str]]:
    """(target day, run stamp, path) for every archived day-ahead output, oldest first."""
    items = []
    for p in storage.list(OUTPUT_DIR):
        m = OUT_RE.search(p)
        if m:
            items.append((pd.Timestamp(m.group(1)), m.group(2), p))
    return sorted(items)


def pick_forecast(storage: Storage, day: str | None = None) -> str | None:
    """Last run published for `day`, or for the newest day that has ground observations."""
    newest_run = {d: p for d, _, p in list_outputs(storage)}  # sorted, so the last run wins
    if day is not None:
        return newest_run.get(pd.Timestamp(day))
    for d in sorted(newest_run, reverse=True):
        obs = ground.load_hourly_observations(storage, d + pd.Timedelta(hours=1), d + pd.Timedelta(days=1))
        if len(obs) and obs["ghi_obs"].notna().any():
            return newest_run[d]
    return None


def read_forecast(storage: Storage, path: str) -> pd.DataFrame:
    """A forecast file from storage, or a local CSV (e.g. a downloaded copy)."""
    if Path(path).is_file():
        return pd.read_csv(path)
    return storage.read_csv(path)


def score(fc: pd.DataFrame, obs: pd.DataFrame, daylight_min: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Pair forecast hours with observations; return (hourly pairs, summary metrics)."""
    fc = fc.assign(time=pd.to_datetime(fc["period_end_local"])).set_index("time")
    pairs = fc[["period_start_local", "period_end_local", "ghi_raw_wm2", "ghi_corrected_wm2",
                "clear_sky_ghi_wm2"]].join(obs[["ghi_obs"]], how="inner")
    pairs = pairs[(pairs["clear_sky_ghi_wm2"] >= daylight_min) & pairs["ghi_obs"].notna()]
    pairs = pairs.rename(columns={"ghi_obs": "ghi_actual_wm2"})
    pairs["ghi_actual_wm2"] = pairs["ghi_actual_wm2"].round(1)
    pairs["error_raw_wm2"] = (pairs["ghi_raw_wm2"] - pairs["ghi_actual_wm2"]).round(1)
    pairs["error_corrected_wm2"] = (pairs["ghi_corrected_wm2"] - pairs["ghi_actual_wm2"]).round(1)

    rows = [{"forecast": name, **correction.metrics(pairs["ghi_actual_wm2"], pairs[col])}
            for name, col in (("raw", "ghi_raw_wm2"), ("corrected", "ghi_corrected_wm2"))]
    summary = pd.DataFrame(rows)
    raw_rmse = summary.loc[0, "rmse"]
    summary["skill_vs_raw_pct"] = 100 * (1 - summary["rmse"] / raw_rmse) if raw_rmse else float("nan")
    return pairs.reset_index(drop=True), summary


def run_evaluation(storage: Storage, cfg: dict, day: str | None = None, file: str | None = None) -> dict:
    ground.ingest_new(storage, cfg)  # pick up sensor files uploaded since the last ingest
    path = file or pick_forecast(storage, day)
    if path is None:
        what = f"day {day}" if day else "any day that has ground observations"
        log.warning("No day-ahead forecast found for %s", what)
        return {"status": "skipped", "reason": f"no forecast for {what}"}

    fc = read_forecast(storage, path)
    target = pd.Timestamp(fc["period_start_local"].iloc[0]).normalize()
    obs = ground.load_hourly_observations(storage, target + pd.Timedelta(hours=1), target + pd.Timedelta(days=1))
    pairs, summary = score(fc, obs, cfg["training"]["daylight_min_clear_sky"])
    if pairs.empty:
        log.warning("No ground observations for %s yet", target.date())
        return {"status": "skipped", "reason": f"no ground observations for {target.date()}", "forecast": path}

    method = str(fc["correction_method"].iloc[0]) if "correction_method" in fc else "unknown"
    summary.insert(0, "day", str(target.date()))
    summary["correction_method"] = method
    summary["forecast_file"] = path
    stamp = f"{target:%Y%m%d}"
    storage.write_csv(f"{ACCURACY_DIR}/accuracy_{stamp}.csv", summary.round(3))
    storage.write_csv(f"{ACCURACY_DIR}/accuracy_{stamp}_hourly.csv", pairs)
    log.info("Accuracy of %s (%s correction) against ground actuals, %d daylight hours:\n%s",
             path, method, len(pairs),
             summary[["forecast", "n", "mbe", "mae", "rmse", "nrmse_pct", "skill_vs_raw_pct"]].round(1).to_string(index=False))
    cor = summary.set_index("forecast").loc["corrected"]
    return {"status": "scored", "day": str(target.date()), "forecast": path, "correction": method,
            "hours": len(pairs), "rmse_raw": round(float(summary.loc[0, "rmse"]), 1),
            "rmse_corrected": round(float(cor["rmse"]), 1), "skill_vs_raw_pct": round(float(cor["skill_vs_raw_pct"]), 1),
            "output": f"{ACCURACY_DIR}/accuracy_{stamp}.csv"}
