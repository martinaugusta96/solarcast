"""Ground sensor ingestion: QC, island-wide averaging, hourly aggregation.

Input: daily 1-minute CSV (`Tm, Zenith angle, GHIcs, 401..425`), Singapore local time, W/m2.
Output: hourly island-average GHI labelled by period END (10:00 = mean of 09:01..10:00),
which is the same convention Open-Meteo uses for `shortwave_radiation`.
"""
from __future__ import annotations

import logging
import re

import numpy as np
import pandas as pd

from .monitoring import alert
from .storage import GROUND_HOURLY_DIR, GROUND_RAW_DIR, Storage

log = logging.getLogger(__name__)

DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def read_minute_file(storage: Storage, path: str) -> pd.DataFrame:
    df = storage.read_csv(path)
    if "Tm" not in df.columns:
    deliberately adding this line to fail the CI
        raise ValueError(f"{path}: missing 'Tm' column")
    df["Tm"] = pd.to_datetime(df["Tm"])
    return df.set_index("Tm").sort_index()


def island_average_minutes(df: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """QC each station reading and average the stations that report each minute."""
    gcfg = cfg["ground"]
    stations = [s for s in gcfg["stations"] if s in df.columns]
    missing = sorted(set(gcfg["stations"]) - set(stations))
    if missing:
        log.warning("Stations absent from file: %s", missing)
    vals = df[stations].apply(pd.to_numeric, errors="coerce")

    # QC: negative / implausible values become NaN
    bad = (vals < 0) | (vals > gcfg["max_ghi"])
    if "GHIcs" in df.columns:
        cs = pd.to_numeric(df["GHIcs"], errors="coerce")
        # allow cloud-enhancement above clear-sky, but not wildly so (only when the sun is up)
        limit = (cs * gcfg["max_clear_sky_ratio"]).where(cs > 50, np.inf)
        bad |= vals.gt(limit, axis=0)
    vals = vals.mask(bad)

    n = vals.notna().sum(axis=1)
    mean = vals.mean(axis=1, skipna=True).where(n >= gcfg["min_stations_per_minute"])
    out = pd.DataFrame({"ghi_obs": mean, "n_stations": n})
    if "GHIcs" in df.columns:
        out["ghi_clear_sky_file"] = pd.to_numeric(df["GHIcs"], errors="coerce")
    return out


def hourly_from_minutes(minutes: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """Aggregate to hourly means over (T-1h, T], labelled T."""
    g = minutes["ghi_obs"].resample("h", closed="right", label="right")
    hourly = pd.DataFrame({
        "ghi_obs": g.mean(),
        "valid_minutes": g.count(),
        "mean_stations": minutes["n_stations"].resample("h", closed="right", label="right").mean().round(1),
    })
    hourly.loc[hourly["valid_minutes"] < cfg["ground"]["min_minutes_per_hour"], "ghi_obs"] = np.nan
    hourly.index.name = "time"
    return hourly


def station_report(df: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """Per-station data availability during daylight (for QC logs and the report)."""
    stations = [s for s in cfg["ground"]["stations"] if s in df.columns]
    day = pd.to_numeric(df.get("Zenith angle", pd.Series(0, index=df.index)), errors="coerce") < 90
    vals = df.loc[day, stations].apply(pd.to_numeric, errors="coerce")
    return pd.DataFrame({
        "station": stations,
        "daylight_minutes": int(day.sum()),
        "daylight_valid": vals.notna().sum().values,
        "daylight_mean_ghi": vals.mean().round(1).values,
    })


def ingest_file(storage: Storage, raw_path: str, cfg: dict) -> pd.DataFrame:
    """Turn one raw daily file into an hourly island-average file in ground/hourly/."""
    m = DATE_RE.search(raw_path)
    if not m:
        raise ValueError(f"Cannot find a YYYY-MM-DD date in file name: {raw_path}")
    date = m.group(1)
    df = read_minute_file(storage, raw_path)
    hourly = hourly_from_minutes(island_average_minutes(df, cfg), cfg)
    storage.write_csv(f"{GROUND_HOURLY_DIR}/ground_hourly_{date}.csv", hourly.reset_index())
    storage.write_csv(f"{GROUND_HOURLY_DIR}/qc/station_report_{date}.csv", station_report(df, cfg))
    log.info("Ingested %s -> %d hourly rows (%d valid)", raw_path, len(hourly), hourly["ghi_obs"].notna().sum())
    return hourly


def ingest_new(storage: Storage, cfg: dict, force: bool = False) -> list[str]:
    """Ingest every raw file that has no hourly file yet."""
    done = []
    for path in storage.list(GROUND_RAW_DIR):
        if not path.lower().endswith(".csv"):
            continue
        m = DATE_RE.search(path)
        if not m:
            log.warning("Skipping %s (no date in name)", path)
            continue
        target = f"{GROUND_HOURLY_DIR}/ground_hourly_{m.group(1)}.csv"
        if force or not storage.exists(target):
            try:
                ingest_file(storage, path, cfg)
                done.append(path)
            except Exception as exc:  # one bad file must not stop the rest
                alert("failed to ingest %s: %s", path, exc)
    return done


def load_hourly_observations(storage: Storage, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Hourly island-average observations with period end in [start, end]."""
    frames = []
    for path in storage.list(GROUND_HOURLY_DIR):
        m = DATE_RE.search(path)
        if not m or "/qc/" in path:
            continue
        day = pd.Timestamp(m.group(1))
        if day + pd.Timedelta(days=1) < start or day > end:
            continue
        frames.append(storage.read_csv(path, parse_dates=["time"]))
    if not frames:
        return pd.DataFrame(columns=["ghi_obs"]).rename_axis("time")
    # The hour ending 00:00 is split across two daily files (23:01-23:59 and 00:00);
    # keep whichever copy has the most valid minutes.
    obs = (pd.concat(frames).sort_values(["time", "valid_minutes"])
           .drop_duplicates("time", keep="last").set_index("time").sort_index())
    return obs.loc[(obs.index >= start) & (obs.index <= end)]
