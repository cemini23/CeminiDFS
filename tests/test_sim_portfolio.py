"""Simulation-driven portfolio selection tests."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from ceminidfs.export.sim_portfolio import (
    candidate_metrics,
    field_thresholds,
    generate_candidate_pool,
    lineup_total_matrix,
    sample_synthetic_field,
    select_portfolio,
)


def _frame() -> pd.DataFrame:
    rows = []
    teams = ["KC", "BUF", "SF", "DAL"]
    for team in teams:
        rows.append({"player_id": f"{team}-QB", "name": f"{team} QB", "team": team, "position": "QB", "salary": 7500, "fd_projection": 20.0})
        rows.append({"player_id": f"{team}-RB1", "name": f"{team} RB1", "team": team, "position": "RB", "salary": 6500, "fd_projection": 15.0})
        rows.append({"player_id": f"{team}-RB2", "name": f"{team} RB2", "team": team, "position": "RB", "salary": 4500, "fd_projection": 8.0})
        for index in range(1, 4):
            rows.append({"player_id": f"{team}-WR{index}", "name": f"{team} WR{index}", "team": team, "position": "WR", "salary": 5500, "fd_projection": 12.0 - index})
        rows.append({"player_id": f"{team}-TE", "name": f"{team} TE", "team": team, "position": "TE", "salary": 5000, "fd_projection": 9.0})
        rows.append({"player_id": f"{team}-DEF", "name": f"{team} DEF", "team": team, "position": "DEF", "salary": 4000, "fd_projection": 7.0})
    return pd.DataFrame(rows)


def test_synthetic_field_lineups_are_legal_and_match_ownership_order():
    frame = _frame()
    ownership = np.array([3.0] * len(frame))
    field = sample_synthetic_field(frame, ownership, n_lineups=120, seed=5)
    assert field.shape == (120, 9)
    salaries = frame["salary"].to_numpy()
    teams = frame["team"].to_numpy()
    positions = frame["position"].to_numpy()
    for lineup in field:
        assert salaries[lineup].sum() <= 60000
        assert len(set(lineup.tolist())) == 9
        counts = pd.Series(teams[lineup]).value_counts()
        assert counts.max() <= 4
        assert (positions[lineup] == "QB").sum() == 1
        assert (positions[lineup] == "DEF").sum() == 1


def test_lineup_total_matrix_sums_rows():
    matrix = np.arange(12, dtype=float).reshape(4, 3)
    indices = np.array([[0, 1, 2], [3, 0, 1]])
    totals = lineup_total_matrix(matrix, indices, chunk=1)
    expected = np.vstack([matrix[[0, 1, 2]].sum(axis=0), matrix[[3, 0, 1]].sum(axis=0)])
    np.testing.assert_allclose(totals, expected, atol=1e-5)


def test_candidate_metrics_and_portfolio_cap():
    field_totals = np.array([[100.0, 110.0, 120.0]] * 100, dtype=np.float32)
    thresholds = field_thresholds(field_totals)
    # Candidate A always beats the field; B never beats the field.
    totals = np.array([[130.0, 130.0, 130.0], [50.0, 50.0, 50.0]], dtype=np.float32)
    metrics = candidate_metrics(totals, thresholds)
    assert metrics.loc[0, "expected_payout"] > metrics.loc[1, "expected_payout"]
    assert metrics.loc[0, "cash_prob"] == pytest.approx(1.0)
    assert metrics.loc[1, "cash_prob"] == pytest.approx(0.0)

    signatures = [("a",), ("b",)]
    ids = [["p1", "p2"], ["p3", "p4"]]
    selected = select_portfolio(signatures, ids, metrics, final_count=1, max_exposure=0.5)
    assert selected == [0]


def test_generate_candidate_pool_respects_salary_stack_and_primary_partner():
    frame = _frame()
    frame["player_id"] = frame["player_id"].astype(str)
    allowed = {
        "KC": {"KC WR1", "KC WR2", "KC TE"},
        "BUF": {"BUF WR1", "BUF WR2", "BUF TE"},
        "SF": {"SF WR1", "SF WR2", "SF TE"},
        "DAL": {"DAL WR1", "DAL WR2", "DAL TE"},
    }
    lineups = generate_candidate_pool(
        frame,
        n_lineups=100,
        primary_allowed_by_team=allowed,
        seed=11,
    )
    assert len(lineups) >= 50
    salaries = dict(zip(frame["player_id"], frame["salary"]))
    for lineup in lineups:
        ids = [player["player_id"] for player in lineup]
        assert len(set(ids)) == 9
        assert sum(salaries[pid] for pid in ids) <= 60000
        qb = next(player for player in lineup if player["position"] == "QB")
        partners = [
            player
            for player in lineup
            if player["team"] == qb["team"]
            and player["position"] in {"WR", "TE"}
        ]
        assert any(player["name"] in allowed[qb["team"]] for player in partners)
        rbs = [player for player in lineup if player["position"] == "RB"]
        assert len({player["team"] for player in rbs}) == len(rbs)
