"""Copula simulation parity with the Rust scoring kernel."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ceminidfs.export._sim_kernel import (  # noqa: E402
    leverage_scores,
    lineup_totals,
    quantile_linear,
    use_sim_kernel,
)
from ceminidfs.models.simulate import simulate_fd_points_copula  # noqa: E402


def _slate() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"player_id": "qb", "fd_projection": 21.0, "team": "KC", "position": "QB", "opp": "LV", "game": "KC@LV"},
            {"player_id": "wr1", "fd_projection": 16.0, "team": "KC", "position": "WR", "opp": "LV", "game": "KC@LV"},
            {"player_id": "te1", "fd_projection": 11.0, "team": "KC", "position": "TE", "opp": "LV", "game": "KC@LV"},
            {"player_id": "rb1", "fd_projection": 15.0, "team": "KC", "position": "RB", "opp": "LV", "game": "KC@LV"},
            {"player_id": "lv_qb", "fd_projection": 18.0, "team": "LV", "position": "QB", "opp": "KC", "game": "KC@LV"},
            {"player_id": "lv_wr1", "fd_projection": 14.0, "team": "LV", "position": "WR", "opp": "KC", "game": "KC@LV"},
            {"player_id": "lv_te1", "fd_projection": 10.0, "team": "LV", "position": "TE", "opp": "KC", "game": "KC@LV"},
            {"player_id": "buf_qb", "fd_projection": 22.0, "team": "BUF", "position": "QB", "opp": "MIA", "game": "BUF@MIA"},
            {"player_id": "buf_wr1", "fd_projection": 17.0, "team": "BUF", "position": "WR", "opp": "MIA", "game": "BUF@MIA"},
            {"player_id": "buf_te1", "fd_projection": 12.0, "team": "BUF", "position": "TE", "opp": "MIA", "game": "BUF@MIA"},
        ]
    )


def _require_extension() -> None:
    try:
        import ceminidfs._sim_kernel_rust  # noqa: F401
    except ImportError as exc:
        raise AssertionError(
            "ceminidfs._sim_kernel_rust is missing. Run scripts/build_sim_kernel.sh"
        ) from exc


def test_copula_kernel_lineup_totals_match_numpy():
    _require_extension()
    frame = _slate()
    matrix = simulate_fd_points_copula(frame, n_iterations=500, seed=20261220)
    groups = [[0, 1, 2], [4, 5, 6], [0, 1, 3, 8]]
    flat, lengths = lineup_totals(matrix, groups)
    stacked = np.asarray(flat, dtype=float).reshape(len(groups), -1)
    for index, group in enumerate(groups):
        np.testing.assert_allclose(stacked[index], matrix[group].sum(axis=0), atol=1e-9)
    assert lengths == [500, 500, 500]


def test_copula_kernel_quantiles_match_numpy():
    _require_extension()
    frame = _slate()
    matrix = simulate_fd_points_copula(frame, n_iterations=400, seed=20261221)
    totals = matrix[[0, 1, 2]].sum(axis=0)
    for q in (0.5, 0.85, 0.99):
        assert quantile_linear(totals, q) == pytest.approx(float(np.quantile(totals, q)), abs=1e-9)
    flat, _ = lineup_totals(matrix, [[0, 1, 3, 8]])
    assert quantile_linear(flat, 0.9) == pytest.approx(
        float(np.quantile(matrix[[0, 1, 3, 8]].sum(axis=0), 0.9)), abs=1e-9
    )


def test_copula_kernel_leverage_matches_python_reference():
    _require_extension()
    frame = _slate()
    matrix = simulate_fd_points_copula(frame, n_iterations=300, seed=20261222)
    groups = [[0, 1, 2], [4, 5, 6], [7, 8, 9]]
    ownership = [0.20, 0.15, 0.12]
    if os.environ.get("FAST_ANYTHING_DISABLE") == "1":
        assert use_sim_kernel() is False
    scores, threshold = leverage_scores(matrix, groups, ownership, 0.10, 0.5)
    totals = [matrix[group].sum(axis=0) for group in groups]
    pooled = np.concatenate(totals)
    expected_threshold = float(np.quantile(pooled, 0.90))
    expected_scores = [
        float((vector >= expected_threshold).mean()) / (own ** 0.5)
        for vector, own in zip(totals, ownership, strict=True)
    ]
    np.testing.assert_allclose(scores, expected_scores, atol=1e-9)
    assert threshold == pytest.approx(expected_threshold, abs=1e-9)
