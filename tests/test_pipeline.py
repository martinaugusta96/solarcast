import json
import logging

import numpy as np
import pandas as pd
import pytest
from conftest import SAMPLE, fake_forecast, true_hourly, write_ground_day

from solarcast import archive, cli, correction, evaluate, ground, jobs, openmeteo
from solarcast.monitoring import ALERT_TAG, JsonFormatter
from solarcast.solar import solar_zenith
from solarcast.storage import LocalStorage


# ------------------------------------------------------------------ ground data

def test_sample_file_island_average(cfg):
    st = LocalStorage(SAMPLE.parent)
    df = ground.read_minute_file(st, SAMPLE.name)
    minutes = ground.island_average_minutes(df, cfg)
    hourly = ground.hourly_from_minutes(minutes, cfg)

    # Hour ending 10:00 must be the mean of minutes 09:01..10:00 (Open-Meteo convention)
    expected = minutes.loc["2026-06-05 09:01":"2026-06-05 10:00", "ghi_obs"].mean()
    assert hourly.loc["2026-06-05 10:00", "ghi_obs"] == pytest.approx(expected)
    # Stations empty in daylight (401, 415, ...) must not drag the average towards 0
    noon = hourly.loc["2026-06-05 14:00"]
    assert noon["ghi_obs"] > 500 and noon["mean_stations"] < 25
    assert hourly["ghi_obs"].max() < 1000
    assert (hourly.loc["2026-06-05 01:00":"2026-06-05 06:00", "ghi_obs"] == 0).all()


def test_sample_file_timestamps_are_local_time():
    df = pd.read_csv(SAMPLE, parse_dates=["Tm"])
    z = solar_zenith(pd.DatetimeIndex(df["Tm"]), 1.3667, 103.8, 8)
    assert np.nanmax(np.abs(z - df["Zenith angle"])) < 2.0
    assert df.loc[df["Zenith angle"].idxmin(), "Tm"].hour == 13


def test_ingest_writes_hourly_and_qc(storage, cfg):
    storage.write_bytes("ground/raw/realtime-ghi-QC-2026-06-05.csv", SAMPLE.read_bytes())
    assert ground.ingest_new(storage, cfg) == ["ground/raw/realtime-ghi-QC-2026-06-05.csv"]
    assert storage.exists("ground/hourly/ground_hourly_2026-06-05.csv")
    rep = storage.read_csv("ground/hourly/qc/station_report_2026-06-05.csv", dtype={"station": str})
    assert rep.set_index("station").loc["401", "daylight_valid"] == 0
    assert ground.ingest_new(storage, cfg) == []  # already done


# ------------------------------------------------------------------ Open-Meteo parsing

def test_parse_response_handles_model_suffix(cfg):
    payload = {"hourly": {"time": ["2026-10-04T00:00", "2026-10-04T01:00"],
                          "shortwave_radiation_ecmwf_ifs025": [0.0, 0.0]}}
    cfg["openmeteo"]["model"] = "ecmwf_ifs025"
    df = openmeteo.parse_response(payload, cfg)
    assert list(df.columns) == ["shortwave_radiation"]
    assert df.index[0] == pd.Timestamp("2026-10-04 00:00")


# ------------------------------------------------------------------ forecast job

class FakeAPI:
    def __init__(self, fail=False):
        self.calls, self.fail = 0, fail

    def __call__(self, cfg):
        self.calls += 1
        if self.fail:
            raise RuntimeError("network down")
        today = pd.Timestamp(self.now_local).normalize()
        return fake_forecast(today)


def run_fc(storage, cfg, monkeypatch, api, now_utc):
    api.now_local = pd.Timestamp(now_utc) + pd.Timedelta(hours=8)
    monkeypatch.setattr(openmeteo, "fetch_forecast", api)
    return jobs.run_forecast(storage, cfg, now_utc)


def test_forecast_cache_and_redownload(storage, cfg, monkeypatch):
    api = FakeAPI()
    r1 = run_fc(storage, cfg, monkeypatch, api, "2026-10-03T00:00")
    assert r1["forecast_source"] == "download" and api.calls == 1
    r2 = run_fc(storage, cfg, monkeypatch, api, "2026-10-03T02:30")
    assert r2["forecast_source"] == "cache" and api.calls == 1
    r3 = run_fc(storage, cfg, monkeypatch, api, "2026-10-03T03:30")
    assert r3["forecast_source"] == "download" and api.calls == 2
    assert len(archive.list_archives(storage)) == 2

    out = storage.read_csv(r1["output"])
    assert len(out) == 24
    assert out["period_start_local"].iloc[0] == "2026-10-04 00:00"
    assert out["period_start_local"].iloc[-1] == "2026-10-04 23:00"
    # No correction table yet -> raw forecast is published unchanged
    assert r1["correction"] == "none"
    assert (out["ghi_corrected_wm2"] == out["ghi_raw_wm2"]).all()


def test_three_hourly_schedule_downloads_every_run(storage, cfg, monkeypatch):
    # Scheduled every 3 h: a run a few seconds "early" must still download, not reuse the cache
    api = FakeAPI()
    run_fc(storage, cfg, monkeypatch, api, "2026-10-03T00:05:20")
    run_fc(storage, cfg, monkeypatch, api, "2026-10-03T03:05:00")
    run_fc(storage, cfg, monkeypatch, api, "2026-10-03T06:05:10")
    assert api.calls == 3


def test_forecast_falls_back_to_stale_file(storage, cfg, monkeypatch, caplog):
    run_fc(storage, cfg, monkeypatch, FakeAPI(), "2026-10-03T00:00")
    r = run_fc(storage, cfg, monkeypatch, FakeAPI(fail=True), "2026-10-03T06:00")
    assert r["forecast_source"] == "stale_cache"
    # the admin is alerted (ERROR severity, tagged for the Cloud Monitoring policy)
    alerts = [rec for rec in caplog.records if ALERT_TAG in rec.getMessage()]
    assert alerts and alerts[0].levelno == logging.ERROR


def test_forecast_without_anything_raises(storage, cfg, monkeypatch):
    with pytest.raises(RuntimeError):
        run_fc(storage, cfg, monkeypatch, FakeAPI(fail=True), "2026-10-03T00:00")


# ------------------------------------------------------------------ training (end to end)

def simulate(storage, cfg, monkeypatch, days, ground_days=None, forecast_days=None):
    """Run the forecast job every 3 hours and upload ground files, like production would."""
    monkeypatch.setattr(openmeteo, "fetch_historical_forecast",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    api = FakeAPI()
    for day in days:
        if forecast_days is None or day in forecast_days:
            for h in range(0, 24, 3):
                run_fc(storage, cfg, monkeypatch, api, day - pd.Timedelta(hours=8) + pd.Timedelta(hours=h))
        if ground_days is None or day in ground_days:
            write_ground_day(storage, day)


def test_training_learns_bias_and_improves_forecast(storage, cfg, monkeypatch):
    days = list(pd.date_range("2026-06-01", "2026-06-05"))
    simulate(storage, cfg, monkeypatch, days)
    res = jobs.run_training(storage, cfg, "2026-06-06T00:00")  # 08:00 SGT on 6 June
    assert res["status"] == "trained" and res["method"] != "none"
    assert res["days"] == 5

    ev = storage.read_csv([p for p in storage.list("metrics") if "evaluation" in p][0]).set_index("method")
    assert ev.loc[res["method"], "rmse"] < 0.5 * ev.loc["none", "rmse"]

    # The next forecast run applies the correction and lands closer to the truth
    r = run_fc(storage, cfg, monkeypatch, FakeAPI(), "2026-06-06T01:00")
    assert r["correction"] == res["method"]
    out = storage.read_csv(r["output"])
    truth = true_hourly(pd.Timestamp("2026-06-07")).values
    raw_err = np.abs(out["ghi_raw_wm2"] - truth).mean()
    cor_err = np.abs(out["ghi_corrected_wm2"] - truth).mean()
    assert cor_err < 0.5 * raw_err
    assert (out["ghi_corrected_wm2"] >= 0).all()


def test_training_with_gaps_uses_what_is_available(storage, cfg, monkeypatch):
    days = list(pd.date_range("2026-06-01", "2026-06-05"))
    simulate(storage, cfg, monkeypatch, days,
             ground_days=[days[0], days[2], days[4]], forecast_days=[days[0], days[1], days[2], days[4]])
    res = jobs.run_training(storage, cfg, "2026-06-06T00:00")
    assert res["status"] == "trained" and res["days"] == 3


def test_training_single_day_uses_default_method(storage, cfg, monkeypatch):
    days = list(pd.date_range("2026-06-01", "2026-06-05"))
    simulate(storage, cfg, monkeypatch, days, ground_days=[days[3]])
    res = jobs.run_training(storage, cfg, "2026-06-06T00:00")
    assert res["method"] == cfg["training"]["default_method"] and res["days"] == 1


def test_training_without_data_is_skipped(storage, cfg, monkeypatch, caplog):
    monkeypatch.setattr(openmeteo, "fetch_historical_forecast",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    assert jobs.run_training(storage, cfg, "2026-06-06T00:00")["status"] == "skipped"
    assert any(ALERT_TAG in rec.getMessage() for rec in caplog.records)


# ------------------------------------------------------------------ logging and alerts

def test_cloud_run_logs_are_json_with_severity():
    rec = logging.LogRecord("solarcast", logging.ERROR, __file__, 1, "x %s", ("y",), None)
    line = json.loads(JsonFormatter().format(rec))
    assert line == {"severity": "ERROR", "message": "x y", "logger": "solarcast"}


def test_cli_failure_exits_non_zero_and_alerts(tmp_path, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("bucket unreachable")
    monkeypatch.setattr(jobs, "run_forecast", boom)
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)  # keep pytest's log capture
    assert cli.main(["forecast", "--storage-root", str(tmp_path)]) == 1
    assert any(ALERT_TAG in rec.getMessage() for rec in caplog.records)


def test_hourly_bias_values():
    idx = pd.DatetimeIndex(["2026-06-01 10:00", "2026-06-02 10:00", "2026-06-01 11:00"])
    df = pd.DataFrame({"ghi_fc": [500, 600, 700], "ghi_obs": [450, 530, 690]}, index=idx)
    t = correction.fit_hourly_bias(df, min_samples=2).set_index("hour")
    assert t.loc[10, "offset"] == pytest.approx(-60)
    assert t.loc[11, "offset"] == 0  # only one sample -> no correction


# ------------------------------------------------------------------ accuracy check

def test_evaluate_scores_last_forecast_against_ground(storage, cfg, monkeypatch, tmp_path):
    days = list(pd.date_range("2026-06-01", "2026-06-05"))
    simulate(storage, cfg, monkeypatch, days)
    jobs.run_training(storage, cfg, "2026-06-06T00:00")
    run_fc(storage, cfg, monkeypatch, FakeAPI(), "2026-06-06T01:00")   # corrected forecast for 7 June
    run_fc(storage, cfg, monkeypatch, FakeAPI(), "2026-06-06T04:00")   # later run for 7 June wins
    write_ground_day(storage, pd.Timestamp("2026-06-07"))
    write_ground_day(storage, pd.Timestamp("2026-06-08"))              # actuals but no forecast

    res = evaluate.run_evaluation(storage, cfg)
    assert res["status"] == "scored" and res["day"] == "2026-06-07"
    assert "run20260606T0400Z" in res["forecast"]
    assert res["correction"] != "none" and res["hours"] >= 10
    assert res["rmse_corrected"] < 0.5 * res["rmse_raw"] and res["skill_vs_raw_pct"] > 50

    summary = storage.read_csv(res["output"]).set_index("forecast")
    hourly = storage.read_csv(res["output"].replace(".csv", "_hourly.csv"))
    assert summary.loc["raw", "mbe"] > 0          # fake forecast is biased high
    err = hourly["ghi_raw_wm2"] - hourly["ghi_actual_wm2"]
    assert summary.loc["raw", "rmse"] == pytest.approx(np.sqrt((err ** 2).mean()), abs=0.1)

    # A downloaded copy of the forecast can be scored too, and a day without actuals is skipped
    local = tmp_path / "copy.csv"
    local.write_bytes(storage.read_bytes(res["forecast"]))
    assert evaluate.run_evaluation(storage, cfg, file=str(local))["rmse_raw"] == res["rmse_raw"]
    assert evaluate.run_evaluation(storage, cfg, day="2026-06-09")["status"] == "skipped"
