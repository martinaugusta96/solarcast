"""Solar geometry and clear-sky irradiance (no external dependencies).

Used to: tell day from night, clip corrected forecasts to a physical upper bound,
and build the clear-sky index feature for the ML model.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def solar_zenith(times_local: pd.DatetimeIndex, lat: float, lon: float, utc_offset_hours: float) -> np.ndarray:
    """Solar zenith angle in degrees (NOAA general solar position equations).

    times_local are naive local timestamps (e.g. Singapore time, UTC+8).
    """
    t = pd.DatetimeIndex(times_local)
    doy = t.dayofyear.values
    hour = t.hour.values + t.minute.values / 60 + t.second.values / 3600
    gamma = 2 * np.pi / 365 * (doy - 1 + (hour - 12) / 24)
    eqtime = 229.18 * (0.000075 + 0.001868 * np.cos(gamma) - 0.032077 * np.sin(gamma)
                       - 0.014615 * np.cos(2 * gamma) - 0.040849 * np.sin(2 * gamma))
    decl = (0.006918 - 0.399912 * np.cos(gamma) + 0.070257 * np.sin(gamma)
            - 0.006758 * np.cos(2 * gamma) + 0.000907 * np.sin(2 * gamma)
            - 0.002697 * np.cos(3 * gamma) + 0.00148 * np.sin(3 * gamma))
    time_offset = eqtime + 4 * lon - 60 * utc_offset_hours
    tst = hour * 60 + time_offset
    ha = np.radians(tst / 4 - 180)
    latr = np.radians(lat)
    cosz = np.sin(latr) * np.sin(decl) + np.cos(latr) * np.cos(decl) * np.cos(ha)
    return np.degrees(np.arccos(np.clip(cosz, -1, 1)))


def clear_sky_ghi(zenith_deg: np.ndarray) -> np.ndarray:
    """Haurwitz clear-sky GHI model (W/m2)."""
    cosz = np.cos(np.radians(zenith_deg))
    out = np.zeros_like(cosz, dtype=float)
    up = cosz > 0.01
    out[up] = 1098.0 * cosz[up] * np.exp(-0.057 / cosz[up])
    return out


def hourly_clear_sky(period_end_times: pd.DatetimeIndex, lat: float, lon: float, utc_offset_hours: float) -> pd.Series:
    """Mean clear-sky GHI over each hour ending at the given timestamps.

    Matches Open-Meteo's convention: the value at 10:00 is the mean of 09:00-10:00.
    """
    ends = pd.DatetimeIndex(period_end_times)
    if len(ends) == 0:
        return pd.Series(dtype=float)
    offsets = pd.to_timedelta(np.arange(-59, 1), unit="min")  # minutes 09:01 .. 10:00
    minutes = (ends.values[:, None] + offsets.values[None, :]).ravel()
    cs = clear_sky_ghi(solar_zenith(pd.DatetimeIndex(minutes), lat, lon, utc_offset_hours))
    return pd.Series(cs.reshape(len(ends), 60).mean(axis=1), index=ends, name="clear_sky_ghi")
