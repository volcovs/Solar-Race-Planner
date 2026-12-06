from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from solar_race_planner.evaluate.baselines import array_power_w
from solar_race_planner.evaluate.tree_shading import (
    ShadingConfig,
    evaluate_shading_effect,
    forecast_array_power_pair,
    main,
    segment_tree_frac,
    shaded_array_power_w,
    shaded_irradiance_w_m2,
    shading_backtest_table,
    should_keep_shading,
)
from solar_race_planner.model.car import CarConfig

CAR_FILE = Path(__file__).parents[2] / "configs" / "car.reference.yaml"
CAR = CarConfig.from_yaml(CAR_FILE)


def ts(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC")


def test_shading_config_defaults_off_and_loads_from_yaml(tmp_path):
    default = ShadingConfig()
    assert default.enabled is False
    assert default.max_elevation_deg == 20.0

    cfg_path = tmp_path / "shading.yaml"
    cfg_path.write_text("tree_shading:\n  enabled: true\n  beam_k: 0.7\n  diffuse_k: 0.1\n")
    loaded = ShadingConfig.from_yaml(cfg_path)
    assert loaded.enabled is True
    assert loaded.beam_k == 0.7
    assert loaded.diffuse_k == 0.1


def test_shaded_irradiance_low_vs_high_sun_and_diffuse():
    # GHI = 500 = 400 BHI + 100 DHI; sun at 10 deg (< 20 deg)
    assert shaded_irradiance_w_m2(
        500.0, tree_frac=0.5, sun_elevation_deg=10.0, dhi_w_m2=100.0, beam_shading_k=0.8
    ) == pytest.approx(340.0)
    # Sun at 35 deg (>= 20 deg): no beam shading
    assert shaded_irradiance_w_m2(
        900.0, tree_frac=1.0, sun_elevation_deg=35.0, dhi_w_m2=150.0, beam_shading_k=0.8
    ) == pytest.approx(900.0)
    # Optional diffuse shading applies whenever sun > 0
    assert shaded_irradiance_w_m2(
        900.0,
        tree_frac=0.5,
        sun_elevation_deg=35.0,
        dhi_w_m2=200.0,
        beam_shading_k=0.8,
        diffuse_shading_k=0.2,
    ) == pytest.approx(880.0)


def test_shaded_irradiance_handles_dni_ghi_only_series_and_validation():
    eff_dni = shaded_irradiance_w_m2(
        400.0,
        tree_frac=0.5,
        sun_elevation_deg=15.0,
        dni_w_m2=400.0 / np.sin(np.radians(15.0)) * 0.75,
        beam_shading_k=0.8,
    )
    eff_ghi_only = shaded_irradiance_w_m2(
        400.0, tree_frac=0.5, sun_elevation_deg=15.0, beam_shading_k=0.8, default_beam_fraction=0.75
    )
    assert eff_dni == pytest.approx(eff_ghi_only)

    ghi_s = pd.Series([500.0, 500.0], index=[10, 20])
    out_s = shaded_irradiance_w_m2(
        ghi_s,
        tree_frac=np.array([0.0, 0.5]),
        sun_elevation_deg=np.array([10.0, 10.0]),
        dhi_w_m2=np.array([100.0, 100.0]),
    )
    assert isinstance(out_s, pd.Series)
    assert out_s.to_list() == pytest.approx([500.0, 340.0])

    with pytest.raises(ValueError, match="tree_frac"):
        shaded_irradiance_w_m2(400.0, tree_frac=1.2, sun_elevation_deg=10.0)


def test_shaded_array_power_w_respects_enabled_flag():
    p_off = shaded_array_power_w(
        CAR,
        500.0,
        tree_frac=0.5,
        sun_elevation_deg=10.0,
        dhi_w_m2=100.0,
        shading=ShadingConfig(enabled=False),
    )
    assert p_off == pytest.approx(array_power_w(CAR, 500.0))

    p_on = shaded_array_power_w(
        CAR,
        500.0,
        tree_frac=0.5,
        sun_elevation_deg=10.0,
        dhi_w_m2=100.0,
        shading=ShadingConfig(enabled=True, beam_k=0.8),
    )
    assert p_on == pytest.approx(array_power_w(CAR, 340.0))


def test_segment_tree_frac_defaults_to_zero_and_interpolates_when_present():
    no_trees = pd.DataFrame({"km_start": [0.0, 100.0], "km_end": [100.0, 200.0]})
    assert segment_tree_frac([10.0, 150.0], no_trees).tolist() == [0.0, 0.0]

    with_trees = no_trees.assign(tree_frac=[0.2, 0.8])
    assert segment_tree_frac([50.0, 100.0, 150.0], with_trees).tolist() == pytest.approx([0.2, 0.5, 0.8])


def test_forecast_array_power_pair_applies_low_sun_shading():
    fc = pd.DataFrame(
        {
            "point_id": ["a", "a"],
            "km": [0.0, 0.0],
            "time_utc": [ts("2025-08-24 00:00"), ts("2025-08-24 01:00")],
            "step_minutes": [60, 60],
            "shortwave_radiation": [500.0, 500.0],
            "diffuse_radiation": [100.0, 100.0],
            "temperature_2m": [25.0, 25.0],
            "issue_time_utc": [ts("2025-08-23 12:00"), ts("2025-08-23 12:00")],
        }
    )
    valid = [ts("2025-08-24 00:00")] * 2
    issued = [ts("2025-08-23 18:00")] * 2

    unshaded, shaded = forecast_array_power_pair(
        fc,
        CAR,
        issued,
        valid,
        km=[0.0, 0.0],
        tree_frac=[0.5, 0.5],
        sun_elevation_deg=[10.0, 35.0],
        shading=ShadingConfig(enabled=True, beam_k=0.8),
    )
    assert unshaded == pytest.approx([array_power_w(CAR, 500.0), array_power_w(CAR, 500.0)])
    assert shaded[0] == pytest.approx(array_power_w(CAR, 340.0))
    assert shaded[1] == pytest.approx(array_power_w(CAR, 500.0))


def test_evaluate_shading_effect_measures_keep_vs_drop():
    improved_table = pd.DataFrame(
        {
            "elevation_deg": [10.0, 15.0, 45.0, 55.0],
            "tree_frac": [0.6, 0.4, 0.6, 0.0],
            "observed_w": [220.0, 290.0, 800.0, 850.0],
            "clear_sky_unshaded_w": [340.0, 380.0, 800.0, 850.0],
            "clear_sky_shaded_w": [225.0, 295.0, 800.0, 850.0],
        }
    )
    summary_keep = evaluate_shading_effect(improved_table)
    assert set(summary_keep["subset"]) == {"all_daylight", "low_sun", "shaded_low_sun"}
    assert should_keep_shading(summary_keep, model="clear_sky", subset="all_daylight") is True
    assert should_keep_shading(summary_keep, model="clear_sky", subset="shaded_low_sun") is True

    unshaded_table = improved_table.assign(observed_w=[340.0, 380.0, 800.0, 850.0])
    summary_drop = evaluate_shading_effect(unshaded_table)
    assert should_keep_shading(summary_drop, model="clear_sky", subset="all_daylight") is False
    assert should_keep_shading(summary_drop, model="clear_sky", subset="shaded_low_sun") is False


def test_shading_backtest_table_skips_out_of_range_valid_times_without_nan_error(monkeypatch):
    segments = pd.DataFrame(
        {
            "km_start": [0.0, 100.0],
            "km_end": [100.0, 200.0],
            "lat": [-20.0, -21.0],
            "lon": [134.0, 134.0],
            "tree_frac": [0.5, 0.5],
        }
    )
    times = pd.date_range("2025-08-24 00:00", periods=4, freq="30min", tz="UTC")
    sky_df = pd.DataFrame(
        {
            "ghi_w_m2": [500.0, 500.0, 800.0, 800.0],
            "dhi_w_m2": [100.0, 100.0, 150.0, 150.0],
            "dni_w_m2": [400.0, 400.0, 700.0, 700.0],
            "elevation_deg": [10.0, 15.0, 35.0, 45.0],
        },
        index=times,
    )
    monkeypatch.setattr(
        "solar_race_planner.evaluate.tree_shading.clear_sky_components",
        lambda t, lat, lon, decimals=1: sky_df.reindex(t),
    )
    telemetry = pd.DataFrame(
        {
            "time_utc": times,
            "km": [10.0, 50.0, 90.0, 130.0],
            "speed_kmh": [80.0] * 4,
            "array_w": [
                array_power_w(CAR, 340.0),
                array_power_w(CAR, 340.0),
                array_power_w(CAR, 800.0),
                array_power_w(CAR, 800.0),
            ],
        }
    )
    # 01:00 + 60min and 01:30 + 60min are beyond telemetry end -> reindex produces NaNs that must be skipped
    table = shading_backtest_table(telemetry, segments, CAR, leads=(30, 60))
    assert len(table) == 5
    assert table["clear_sky_shaded_w"].notna().all()
    assert table["clear_sky_unshaded_w"].notna().all()


def test_shading_backtest_command_evaluates_exploring_days_and_respects_locked(tmp_path, capsys):
    pytest.importorskip("pvlib")
    from solar_race_planner.evaluate.baselines import route_position
    from solar_race_planner.evaluate.tree_shading import clear_sky_components

    segments = pd.DataFrame(
        {
            "km_start": [0.0, 100.0],
            "km_end": [100.0, 200.0],
            "lat": [-20.0, -21.0],
            "lon": [134.0, 134.0],
            "tree_frac": [0.6, 0.6],
        }
    )
    times = pd.DatetimeIndex(
        np.concatenate(
            [
                pd.date_range("2025-08-23 22:00", "2025-08-24 08:30", freq="30min", tz="UTC"),
                pd.date_range("2025-08-25 22:00", "2025-08-26 08:30", freq="30min", tz="UTC"),
            ]
        )
    )
    km = (np.arange(len(times)) * 10.0) % 200.0
    sky = clear_sky_components(times, *route_position(km, segments))
    shaded_ghi = shaded_irradiance_w_m2(
        sky.ghi_w_m2,
        tree_frac=np.full(len(times), 0.6),
        sun_elevation_deg=sky.elevation_deg,
        dhi_w_m2=sky.dhi_w_m2,
        beam_shading_k=0.8,
    )
    telemetry = pd.DataFrame(
        {
            "time_utc": times,
            "km": km,
            "speed_kmh": 80.0,
            "array_w": array_power_w(CAR, shaded_ghi).to_numpy(),
        }
    )

    table = shading_backtest_table(telemetry, segments, CAR, leads=(30,))
    assert {"clear_sky_unshaded_w", "clear_sky_shaded_w", "elevation_deg", "tree_frac"} <= set(table.columns)

    tel_path = tmp_path / "telemetry.parquet"
    seg_path = tmp_path / "segments.parquet"
    cfg_path = tmp_path / "race.yaml"
    eval_dir = tmp_path / "eval"
    telemetry.to_parquet(tel_path, index=False)
    segments.to_parquet(seg_path, index=False)
    cfg_path.write_text(
        "reference_race:\n  locked_days: ['2025-08-26']\n  timezone: Australia/Darwin\n",
        encoding="utf-8",
    )

    main(
        [
            "--config",
            str(cfg_path),
            "--telemetry",
            str(tel_path),
            "--segments",
            str(seg_path),
            "--car",
            str(CAR_FILE),
            "--eval-dir",
            str(eval_dir),
        ]
    )
    out = capsys.readouterr().out
    assert "Keep tree shading" in out
    assert "LOCKED" not in out
    saved = pd.read_parquet(eval_dir / "tree_shading.parquet")
    assert set(saved.split) == {"explore"}
    assert (eval_dir / "tree_shading_summary.csv").exists()
