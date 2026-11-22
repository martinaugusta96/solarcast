"""Open-Meteo NWP client.

`shortwave_radiation` = global horizontal irradiance (GHI), W/m2, mean over the preceding hour.
It is Open-Meteo's equivalent of ECMWF SSRD (surface solar radiation downwards), which ECMWF
publishes as an accumulation in J/m2; Open-Meteo de-accumulates it to W/m2.
"""
from __future__ import annotations

import logging
import time

import pandas as pd
import requests

log = logging.getLogger(__name__)


def _variables(cfg: dict) -> list[str]:
    om = cfg["openmeteo"]
    return [om["target_variable"], *om.get("extra_variables", [])]


def _get(url: str, params: dict, cfg: dict) -> dict:
    om = cfg["openmeteo"]
    last = None
    for attempt in range(1, om.get("retries", 3) + 1):
        try:
            r = requests.get(url, params=params, timeout=om.get("timeout_seconds", 30))
            r.raise_for_status()
            return r.json()
        except requests.RequestException as exc:
            last = exc
            log.warning("Open-Meteo request failed (attempt %d): %s", attempt, exc)
            time.sleep(2 ** attempt)
    raise RuntimeError(f"Open-Meteo request failed after retries: {last}")


def parse_response(payload: dict, cfg: dict) -> pd.DataFrame:
    """Convert Open-Meteo JSON to a DataFrame indexed by naive local time (period end)."""
    hourly = payload["hourly"]
    df = pd.DataFrame(hourly)
    df["time"] = pd.to_datetime(df["time"])
    df = df.set_index("time")
    # With a single model Open-Meteo returns plain names; with `models=` it may suffix them.
    model = cfg["openmeteo"].get("model", "best_match")
    df.columns = [c[: -len(model) - 1] if c.endswith("_" + model) else c for c in df.columns]
    target = cfg["openmeteo"]["target_variable"]
    if target not in df.columns:
        raise ValueError(f"Open-Meteo response has no '{target}' column: {list(df.columns)}")
    return df


def _base_params(cfg: dict) -> dict:
    loc, om = cfg["location"], cfg["openmeteo"]
    params = {
        "latitude": loc["latitude"],
        "longitude": loc["longitude"],
        "hourly": ",".join(_variables(cfg)),
        "timezone": loc["timezone"],
    }
    if om.get("model") and om["model"] != "best_match":
        params["models"] = om["model"]
    return params


def fetch_forecast(cfg: dict) -> pd.DataFrame:
    params = _base_params(cfg) | {"forecast_days": cfg["openmeteo"]["forecast_days"]}
    return parse_response(_get(cfg["openmeteo"]["forecast_url"], params, cfg), cfg)


def fetch_historical_forecast(cfg: dict, start_date: str, end_date: str) -> pd.DataFrame:
    """Archived NWP forecasts for past dates (used when our own archive has gaps).

    Note: this archive stitches together the shortest-lead forecasts, so it is slightly more
    accurate than a true day-ahead forecast; our own archive is preferred for training.
    """
    params = _base_params(cfg) | {"start_date": start_date, "end_date": end_date}
    return parse_response(_get(cfg["openmeteo"]["historical_forecast_url"], params, cfg), cfg)
