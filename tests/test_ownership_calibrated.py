"""Calibrated ownership model tests."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from ceminidfs.models.ownership_calibrated import (
    MODEL_TYPE,
    POSITION_SLOT_MASS,
    apply_calibrated_ownership,
    assert_ownership_correlation,
    fit_calibrated_ownership,
    load_calibrated_ownership,
    ownership_metrics,
    predict_calibrated_ownership,
    save_calibrated_ownership,
)


def _rows(n_per_position: int = 30) -> list[dict[str, object]]:
    rng = np.random.default_rng(7)
    positions = ["QB", "RB", "WR", "TE", "DST"]
    rows: list[dict[str, object]] = []
    idx = 0
    for position in positions:
        for j in range(n_per_position):
            team = ["KC", "BUF", "SF", "DAL", "CIN"][j % 5]
            salary = int(rng.integers(4000, 9200))
            projection = float(max(1.0, rng.normal(12.0, 4.0)))
            value = projection / (salary / 1000.0)
            ownership = float(max(0.01, value * 4.0 + rng.normal(0.0, 0.8)))
            rows.append(
                {
                    "player_id": f"{position}-{j}",
                    "name": f"{position} Player {j}",
                    "team": team,
                    "fd_position": position,
                    "fd_salary": salary,
                    "fd_projection": projection,
                    "team_itt": 22.0 + (j % 4),
                    "ownership": ownership,
                    "week": 15,
                }
            )
            idx += 1
    return rows


def test_fit_predict_sums_to_position_slot_mass_and_roundtrips(tmp_path):
    rows = _rows()
    model = fit_calibrated_ownership(rows, ownership_column="ownership")
    assert model["model_type"] == MODEL_TYPE
    assert model["sample_size"] == len(rows)
    assert model["fit_correlation"] > 0.5

    predicted = predict_calibrated_ownership(model, rows)
    frame = pd.DataFrame(rows)
    frame["pred"] = predicted
    sums = frame.groupby("fd_position")["pred"].sum().to_dict()
    for position, mass in POSITION_SLOT_MASS.items():
        assert sums[position] == pytest.approx(mass, abs=0.2)

    output = save_calibrated_ownership(model, tmp_path / "cal.json")
    loaded = load_calibrated_ownership(output)
    again = predict_calibrated_ownership(loaded, rows)
    np.testing.assert_allclose(predicted, again, atol=1e-9)


def test_apply_calibrated_ownership_sets_projected_ownership_column():
    rows = _rows(n_per_position=10)
    model = fit_calibrated_ownership(rows, ownership_column="ownership")
    plain = [{key: value for key, value in row.items() if key != "ownership"} for row in rows]
    result = apply_calibrated_ownership(plain, model)
    assert result is plain
    assert all("Projected Ownership" in row for row in plain)
    assert all(0.0 <= float(row["Projected Ownership"]) <= 100.0 for row in plain)


def test_ownership_metrics_and_correlation_floor():
    predicted = [1.0, 2.0, 3.0, 4.0]
    actual = [1.2, 1.9, 3.3, 3.7]
    metrics = ownership_metrics(predicted, actual)
    assert metrics["pearson"] > 0.95
    assert metrics["mae"] == pytest.approx(0.225)
    assert_ownership_correlation(predicted, actual, minimum=0.90)
    with pytest.raises(ValueError):
        assert_ownership_correlation([1, 2, 3, 4], [4, 3, 2, 1], minimum=0.0)
    with pytest.raises(ValueError):
        assert_ownership_correlation([1, 2, 3, 4], [4, 3, 2, 1], minimum=0.5)
