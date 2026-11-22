"""Forecast archive: every Open-Meteo download is kept so we can later pair past forecasts
with ground observations (training) and measure accuracy (evaluation)."""
from __future__ import annotations

import logging
import re
from zoneinfo import ZoneInfo

import pandas as pd

from .storage import RAW_FORECAST_DIR, Storage

log = logging.getLogger(__name__)

ISSUE_RE = re.compile(r"openmeteo_(\d{8}T\d{4})Z\.csv$")


def archive_path(issued_utc: pd.Timestamp) -> str:
    return f"{RAW_FORECAST_DIR}/{issued_utc:%Y-%m}/openmeteo_{issued_utc:%Y%m%dT%H%M}Z.csv"


def issued_from_path(path: str) -> pd.Timestamp | None:
    m = ISSUE_RE.search(path)
    return pd.Timestamp(m.group(1)).tz_localize("UTC") if m else None


def save(storage: Storage, df: pd.DataFrame, issued_utc: pd.Timestamp) -> str:
    path = archive_path(issued_utc)
    out = df.reset_index()
    out.insert(1, "issued_at_utc", issued_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))
    storage.write_csv(path, out)
    return path


def list_archives(storage: Storage) -> list[tuple[pd.Timestamp, str]]:
    items = [(issued_from_path(p), p) for p in storage.list(RAW_FORECAST_DIR)]
    return sorted((t, p) for t, p in items if t is not None)


def latest(storage: Storage) -> tuple[pd.Timestamp, str] | None:
    items = list_archives(storage)
    return items[-1] if items else None


def load(storage: Storage, path: str) -> pd.DataFrame:
    df = storage.read_csv(path, parse_dates=["time"]).set_index("time")
    return df.drop(columns=["issued_at_utc"], errors="ignore")


def day_ahead_forecasts(storage: Storage, cfg: dict, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """For each hour in [start, end] (local, period end), pick the archived forecast to train on.

    Preference: 1) latest forecast issued before the start of that day (a true day-ahead
    forecast, the same lead time we correct in production); 2) otherwise the latest forecast
    issued before the hour began. Returns columns incl. `issued_local` and `lead_type`.
    """
    tz = ZoneInfo(cfg["location"]["timezone"])
    rows = []
    for issued_utc, path in list_archives(storage):
        issued_local = issued_utc.tz_convert(tz).tz_localize(None)
        if issued_local > end or issued_local < start - pd.Timedelta(days=4):
            continue
        df = load(storage, path)
        df = df.loc[(df.index >= start) & (df.index <= end)]
        if df.empty:
            continue
        df = df.assign(issued_local=issued_local)
        rows.append(df)
    if not rows:
        return pd.DataFrame()
    allf = pd.concat(rows).reset_index()
    period_start = allf["time"] - pd.Timedelta(hours=1)
    day_start = period_start.dt.floor("D")

    picked = []
    for lead_type, ok in (("day_ahead", allf["issued_local"] < day_start),
                          ("intraday", allf["issued_local"] <= period_start)):
        cand = allf[ok].sort_values("issued_local").drop_duplicates("time", keep="last")
        cand = cand.assign(lead_type=lead_type)
        picked.append(cand)
    out = pd.concat(picked).drop_duplicates("time", keep="first")  # day_ahead wins
    return out.set_index("time").sort_index()
