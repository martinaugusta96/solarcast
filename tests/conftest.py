"""Test helpers: synthetic Open-Meteo forecasts and synthetic ground files.

Open-Meteo is never called in tests; `fake_forecast` builds a response-shaped DataFrame from
clear-sky irradiance so the whole pipeline can run offline.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from solarcast.config import load_config  # noqa: E402
from solarcast.solar import clear_sky_ghi, hourly_clear_sky, solar_zenith  # noqa: E402
from solarcast.storage import LocalStorage  # noqa: E402

LAT, LON = 1.3667, 103.8
SAMPLE = ROOT / "tests" / "data" / "realtime-ghi-QC-2026-06-05.csv"


@pytest.fixture
def cfg(tmp_path):
    c = load_config(ROOT / "config.yaml")
    c["storage_root"] = str(tmp_path / "data")
    return c


@pytest.fixture
def storage(cfg):
    return LocalStorage(cfg["storage_root"])


def cloudiness(day: pd.Timestamp) -> float:
    """Deterministic day-to-day cloudiness, so 'truth' differs per day."""
    return 0.55 + 0.25 * np.sin(day.dayofyear * 1.7)


def true_hourly(day: pd.Timestamp) -> pd.Series:
    ends = pd.date_range(day + pd.Timedelta(hours=1), periods=24, freq="h")
    return hourly_clear_sky(ends, LAT, LON, 8) * cloudiness(day)


def fake_forecast(start_day: pd.Timestamp, days: int = 3, bias_factor: float = 1.25,
                  bias_offset: float = 40.0) -> pd.DataFrame:
    """Forecast = truth * bias_factor + bias_offset around noon (a known, learnable error)."""
    ends = pd.date_range(start_day + pd.Timedelta(hours=1), periods=24 * days, freq="h")
    cs = hourly_clear_sky(ends, LAT, LON, 8)
    cloud = np.array([cloudiness(d) for d in (ends - pd.Timedelta(hours=1)).normalize()])
    noon_bump = bias_offset * np.exp(-((ends.hour - 13) ** 2) / 8)
    ghi = np.where(cs > 1, cs.values * cloud * bias_factor + noon_bump, 0)
    df = pd.DataFrame({
        "shortwave_radiation": np.round(ghi, 1),
        "direct_radiation": np.round(ghi * 0.5, 1),
        "diffuse_radiation": np.round(ghi * 0.5, 1),
        "cloud_cover": np.round(100 * (1 - cloud), 0),
        "cloud_cover_low": 30.0, "cloud_cover_mid": 20.0, "cloud_cover_high": 40.0,
        "temperature_2m": 29.0, "relative_humidity_2m": 75.0,
    }, index=pd.DatetimeIndex(ends, name="time"))
    return df


def write_ground_day(storage: LocalStorage, day: pd.Timestamp, drop_stations=("401", "415")) -> None:
    """1-minute file in the same layout as the real sensor files; values follow `true_hourly`."""
    t = pd.date_range(day, periods=1440, freq="min")
    z = solar_zenith(t, LAT, LON, 8)
    cs = clear_sky_ghi(z)
    df = pd.DataFrame({"Tm": t.strftime("%Y-%m-%d %H:%M:%S"), "Zenith angle": z, "GHIcs": cs})
    rng = np.random.default_rng(day.dayofyear)
    for s in range(401, 426):
        v = cs * cloudiness(day) * (1 + 0.05 * rng.standard_normal(1440))
        v = np.clip(v, 0, None)
        if str(s) in drop_stations:
            v = np.where(z < 90, np.nan, 0.0)   # like the real file: 0 at night, empty in daylight
        df[str(s)] = np.round(v, 2)
    storage.write_csv(f"ground/raw/realtime-ghi-QC-{day:%Y-%m-%d}.csv", df)
