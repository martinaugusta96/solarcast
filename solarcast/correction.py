"""Forecast correction models (the "ML" part).

All methods learn how the Open-Meteo forecast differs from the island-average ground
observation, and are trained on daylight hours only:

- none           raw Open-Meteo forecast (baseline)
- hourly_bias    corrected = forecast + mean(obs - forecast) for that hour of day
- hourly_linear  corrected = a_h * forecast + b_h, least squares per hour of day
- random_forest  corrected = forecast + RF(features), features from NWP + solar geometry

Every method is exported to the same correction table (hour, slope, offset) so the
forecast script can apply it without ML libraries; the random forest additionally
saves a model file, and its table holds the hourly-bias fallback.
"""
from __future__ import annotations

import io
import json
import logging

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

FEATURES = ["ghi_fc", "clear_sky_ghi", "csi_fc", "hour", "cloud_cover", "cloud_cover_low",
            "cloud_cover_mid", "cloud_cover_high", "temperature_2m", "relative_humidity_2m",
            "diffuse_fraction_fc"]


def add_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["hour"] = df.index.hour
    cs = df["clear_sky_ghi"].where(df["clear_sky_ghi"] > 1)
    df["csi_fc"] = (df["ghi_fc"] / cs).clip(0, 1.5).fillna(0)
    if "diffuse_radiation" in df:
        df["diffuse_fraction_fc"] = (df["diffuse_radiation"] / df["ghi_fc"].where(df["ghi_fc"] > 1)).clip(0, 1).fillna(1)
    return df


def identity_table() -> pd.DataFrame:
    return pd.DataFrame({"hour": range(24), "slope": 1.0, "offset": 0.0, "n_samples": 0})


def fit_hourly_bias(train: pd.DataFrame, min_samples: int) -> pd.DataFrame:
    table = identity_table()
    for h, g in train.groupby(train.index.hour):
        if len(g) >= min_samples:
            table.loc[h, "offset"] = float((g["ghi_obs"] - g["ghi_fc"]).mean())
        table.loc[h, "n_samples"] = len(g)
    return table


def fit_hourly_linear(train: pd.DataFrame, min_samples: int) -> pd.DataFrame:
    table = fit_hourly_bias(train, min_samples)  # fallback where a line cannot be fitted
    for h, g in train.groupby(train.index.hour):
        if len(g) >= max(3, min_samples) and g["ghi_fc"].std() > 5:
            a, b = np.polyfit(g["ghi_fc"], g["ghi_obs"], 1)
            a = float(np.clip(a, 0.5, 1.5))           # keep slopes physically sensible
            b = float((g["ghi_obs"] - a * g["ghi_fc"]).mean())
            table.loc[h, ["slope", "offset"]] = [a, b]
    return table


def fit_random_forest(train: pd.DataFrame):
    from sklearn.ensemble import RandomForestRegressor

    feats = [f for f in FEATURES if f in train.columns]
    model = RandomForestRegressor(n_estimators=300, min_samples_leaf=3, max_depth=8, random_state=42)
    model.fit(train[feats].fillna(0), train["ghi_obs"] - train["ghi_fc"])
    model.feature_names_used_ = feats
    return model


def apply_table(df: pd.DataFrame, table: pd.DataFrame) -> pd.Series:
    t = table.set_index("hour")
    slope = df.index.hour.map(t["slope"]).astype(float)
    offset = df.index.hour.map(t["offset"]).astype(float)
    return pd.Series(slope.values * df["ghi_fc"].values + offset.values, index=df.index)


def apply_model(df: pd.DataFrame, model) -> pd.Series:
    feats = model.feature_names_used_
    X = df.reindex(columns=feats).fillna(0)
    return pd.Series(df["ghi_fc"].values + model.predict(X), index=df.index)


def finalize(corrected: pd.Series, df: pd.DataFrame, daylight_min: float, clip_to_clear_sky: bool) -> pd.Series:
    """Night stays at 0; values are kept between 0 and clear-sky GHI."""
    out = corrected.where(df["clear_sky_ghi"] >= daylight_min, 0.0).clip(lower=0)
    if clip_to_clear_sky:
        out = out.clip(upper=df["clear_sky_ghi"])
    return out


def metrics(obs: pd.Series, pred: pd.Series) -> dict:
    err = pred - obs
    mean_obs = obs.mean()
    return {
        "n": int(err.count()),
        "mbe": float(err.mean()),
        "mae": float(err.abs().mean()),
        "rmse": float(np.sqrt((err ** 2).mean())),
        "nrmse_pct": float(100 * np.sqrt((err ** 2).mean()) / mean_obs) if mean_obs else float("nan"),
    }


class Fitted:
    """A trained correction: a table always, plus a model for the random forest."""

    def __init__(self, method: str, table: pd.DataFrame, model=None):
        self.method, self.table, self.model = method, table, model

    def predict(self, df: pd.DataFrame) -> pd.Series:
        if self.model is not None:
            return apply_model(df, self.model)
        return apply_table(df, self.table)


def fit(method: str, train: pd.DataFrame, cfg: dict) -> Fitted:
    min_n = cfg["training"]["min_samples_per_hour"]
    if method == "none":
        return Fitted(method, identity_table())
    if method == "hourly_bias":
        return Fitted(method, fit_hourly_bias(train, min_n))
    if method == "hourly_linear":
        return Fitted(method, fit_hourly_linear(train, min_n))
    if method == "random_forest":
        return Fitted(method, fit_hourly_bias(train, min_n), fit_random_forest(train))
    raise ValueError(f"Unknown method {method}")


def leave_one_day_out(data: pd.DataFrame, methods: list[str], cfg: dict) -> pd.DataFrame:
    """Hold out each day in turn, train on the others, score on the held-out day."""
    tcfg, fcfg = cfg["training"], cfg["forecast"]
    days = sorted(set(data.index.normalize()))
    preds = {m: [] for m in methods}
    for day in days:
        test = data[data.index.normalize() == day]
        train = data[data.index.normalize() != day]
        for m in methods:
            p = finalize(fit(m, train, cfg).predict(test), test, tcfg["daylight_min_clear_sky"], fcfg["clip_to_clear_sky"])
            preds[m].append(p)
    rows = []
    for m in methods:
        p = pd.concat(preds[m])
        rows.append({"method": m, **metrics(data.loc[p.index, "ghi_obs"], p)})
    res = pd.DataFrame(rows)
    raw_rmse = res.loc[res["method"] == "none", "rmse"]
    if len(raw_rmse):
        res["skill_vs_raw_pct"] = 100 * (1 - res["rmse"] / float(raw_rmse.iloc[0]))
    return res


# ---- serialisation -------------------------------------------------------------------

def table_to_csv(fitted: Fitted, trained_at: str, window: tuple[str, str]) -> pd.DataFrame:
    t = fitted.table.copy()
    t.insert(0, "method", fitted.method)
    t["trained_at_utc"] = trained_at
    t["window_start"], t["window_end"] = window
    return t


def model_to_bytes(model) -> bytes:
    import joblib

    buf = io.BytesIO()
    joblib.dump(model, buf)
    return buf.getvalue()


def model_from_bytes(data: bytes):
    import joblib

    return joblib.load(io.BytesIO(data))


def dumps_meta(meta: dict) -> str:
    return json.dumps(meta, indent=2, default=str)
