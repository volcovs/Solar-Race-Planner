"""Error metrics, skill score and per-lead scoring"""

import numpy as np
import pandas as pd
import pytest

from solar_race_planner.evaluate.metrics import bias, mae, rmse, score_by_lead, skill_score

PREDICTED = [110.0, 90.0, 130.0, 70.0]
OBSERVED = [100.0, 100.0, 100.0, 100.0]


def test_mae_rmse_bias_by_hand():
    assert mae(PREDICTED, OBSERVED) == pytest.approx(20.0)  # (10 + 10 + 30 + 30) / 4
    assert rmse(PREDICTED, OBSERVED) == pytest.approx(np.sqrt(500))  # (100 + 100 + 900 + 900) / 4
    assert bias(PREDICTED, OBSERVED) == pytest.approx(0.0)
    assert bias([120.0, 140.0], [100.0, 100.0]) == pytest.approx(30.0)  # too high is positive


@pytest.mark.parametrize(
    ("predicted", "observed"),
    [([1.0, 2.0], [1.0]), ([], []), ([1.0, np.nan], [1.0, 2.0])],
    ids=["unaligned", "empty", "nan"],
)
def test_metrics_refuse_unaligned_empty_or_missing_values(predicted, observed):
    with pytest.raises(ValueError):
        mae(predicted, observed)


def test_skill_score():
    assert skill_score(2.0, 4.0) == pytest.approx(0.5)
    assert skill_score(4.0, 4.0) == 0.0
    assert skill_score(6.0, 4.0) == pytest.approx(-0.5)
    with pytest.raises(ValueError):
        skill_score(1.0, 0.0)


def test_score_by_lead_groups_by_lead_and_compares_on_shared_steps():
    table = pd.DataFrame(
        {
            "lead_minutes": [30, 30, 30, 60, 60],
            "observed_w": [100.0, 100.0, 100.0, 100.0, 100.0],
            "persistence_w": [140.0, 60.0, 0.0, 120.0, 80.0],
            # Missing on the third 30-min row: that row is dropped for persistence too.
            "model_w": [110.0, 90.0, np.nan, 100.0, 100.0],
        }
    )

    scores = score_by_lead(table, ["model_w"], baseline="persistence_w").set_index(["lead_minutes", "model"])

    assert scores.n.tolist() == [2, 2, 2, 2]
    assert scores.loc[(30, "persistence_w"), "rmse"] == pytest.approx(40.0)  # not 0 W off by 100
    assert scores.loc[(30, "model_w"), "rmse"] == pytest.approx(10.0)
    assert scores.loc[(30, "model_w"), "skill"] == pytest.approx(0.75)
    assert scores.loc[(30, "persistence_w"), "skill"] == 0.0
    assert scores.loc[(60, "model_w"), "skill"] == pytest.approx(1.0)
    assert scores.loc[(60, "persistence_w"), "bias"] == pytest.approx(0.0)


def test_score_by_lead_skill_on_mae():
    table = pd.DataFrame(
        {"lead_minutes": 30, "observed_w": [0.0, 0.0], "persistence_w": [4.0, -4.0], "model_w": [1.0, -3.0]}
    )

    scores = score_by_lead(table, ["model_w"], baseline="persistence_w", error="mae").set_index("model")

    assert scores.loc["model_w", "skill"] == pytest.approx(0.5)  # MAE 2 vs 4
    with pytest.raises(ValueError, match="error must be"):
        score_by_lead(table, ["model_w"], baseline="persistence_w", error="mape")
