"""Vegas prop-anchored projection engine tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ceminidfs.models.dst import project_dst_fantasy_points
from ceminidfs.projections.vegas_anchor import (
    anchor_projections,
    devig_two_way,
    load_odds_api_props,
    load_team_environment,
    normal_mean_from_prob,
    poisson_mean_from_prob,
)


def _odds_payload() -> dict:
    return {
        "odds": [
            {
                "away_team": "Cincinnati Bengals",
                "home_team": "Carolina Panthers",
                "bookmakers": [
                    {
                        "key": "hardrockbet_fl",
                        "markets": [
                            {
                                "key": "player_pass_yds",
                                "outcomes": [
                                    {"description": "Bryce Young", "name": "Over", "point": 258.5, "price": -115},
                                    {"description": "Bryce Young", "name": "Under", "point": 258.5, "price": -115},
                                ],
                            },
                            {
                                "key": "player_pass_tds",
                                "outcomes": [
                                    {"description": "Bryce Young", "name": "Over", "point": 1.5, "price": -165},
                                    {"description": "Bryce Young", "name": "Under", "point": 1.5, "price": 125},
                                ],
                            },
                            {
                                "key": "player_pass_interceptions",
                                "outcomes": [
                                    {"description": "Bryce Young", "name": "Over", "point": 0.5, "price": -105},
                                    {"description": "Bryce Young", "name": "Under", "point": 0.5, "price": -125},
                                ],
                            },
                            {
                                "key": "player_receptions",
                                "outcomes": [
                                    {"description": "Tetairoa McMillan", "name": "Over", "point": 4.5, "price": -160},
                                    {"description": "Tetairoa McMillan", "name": "Under", "point": 4.5, "price": 120},
                                ],
                            },
                            {
                                "key": "player_reception_yds",
                                "outcomes": [
                                    {"description": "Tetairoa McMillan", "name": "Over", "point": 65.5, "price": -120},
                                    {"description": "Tetairoa McMillan", "name": "Under", "point": 65.5, "price": -110},
                                ],
                            },
                            {
                                "key": "player_anytime_td",
                                "outcomes": [
                                    {"description": "Tetairoa McMillan", "name": "Yes", "price": 130},
                                ],
                            },
                        ],
                    }
                ],
            }
        ]
    }


def _write_odds(tmp_path: Path) -> Path:
    path = tmp_path / "odds.json"
    path.write_text(json.dumps(_odds_payload()), encoding="utf-8")
    return path


def _write_env(tmp_path: Path) -> Path:
    path = tmp_path / "env.csv"
    path.write_text(
        "team,opp,spread,implied_total,over_under\n"
        "CIN,CAR,-3.0,29.5,55.5\n"
        "CAR,CIN,3.0,26.0,55.5\n"
        "MIA,GB,13.5,15.5,44.5\n"
        "GB,MIA,-13.5,29.0,44.5\n",
        encoding="utf-8",
    )
    return path


def test_devig_two_way_symmetric_prices_is_half():
    assert devig_two_way(-115, -115) == pytest.approx(0.5)


def test_normal_and_poisson_mean_mappings():
    assert normal_mean_from_prob(258.5, 0.5, 62.0) == pytest.approx(258.5)
    assert normal_mean_from_prob(0.5, 0.2, 22.0) == 0.0
    high = poisson_mean_from_prob(1.5, 0.60)
    low = poisson_mean_from_prob(1.5, 0.35)
    assert 1.0 < high < 3.5
    assert 0.2 < low < high


def test_load_odds_api_props_converts_markets(tmp_path: Path):
    props = load_odds_api_props(_write_odds(tmp_path))
    young = props[props["player_key"] == "bryce young"].set_index("stat_type")
    assert young.loc["pass_yds", "mean"] == pytest.approx(258.5)
    assert 0.5 < young.loc["pass_tds", "mean"] < 3.5
    assert 0.1 < young.loc["pass_int", "mean"] < 1.5
    mcmillan = props[props["player_key"] == "tetairoa mcmillan"].set_index("stat_type")
    assert mcmillan.loc["receptions", "mean"] > 4.5
    assert 0.0 < mcmillan.loc["anytime_td", "p_over"] < 0.5


def test_load_team_environment_handles_team_and_schedule_layouts(tmp_path: Path):
    env = load_team_environment(_write_env(tmp_path))
    by_team = env.set_index("team")
    assert by_team.loc["MIA", "spread"] == pytest.approx(13.5)
    assert by_team.loc["GB", "spread"] == pytest.approx(-13.5)
    assert by_team.loc["GB", "implied_total"] == pytest.approx(29.0)

    schedule = tmp_path / "schedule.csv"
    schedule.write_text(
        "away_team,home_team,spread,total\n"
        "DAL,LA,-3.5,51.5\n",
        encoding="utf-8",
    )
    sched_env = load_team_environment(schedule).set_index("team")
    assert sched_env.loc["LAR", "implied_total"] == pytest.approx(27.5)
    assert sched_env.loc["DAL", "spread"] == pytest.approx(3.5)


def test_anchor_blend_clamps_broken_diy_and_depth_ceiling(tmp_path: Path):
    props = _write_odds(tmp_path)
    env = _write_env(tmp_path)
    rows = [
        {
            "player_id": "1",
            "name": "Bryce Young",
            "team": "CAR",
            "pos": "QB",
            "salary": 7400,
            "fd_projection": 0.01,
            "injury_status": "",
        },
        {
            "player_id": "2",
            "name": "Backup Quarterback",
            "team": "CAR",
            "pos": "QB",
            "salary": 6000,
            "fd_projection": 25.0,
            "injury_status": "",
        },
    ]
    out = anchor_projections(rows, props=props, environment=env, config={"vegas_anchor": {}})
    young = out[out["name"] == "Bryce Young"].iloc[0]
    vegas = young["proj_vegas"]
    assert vegas > 10.0
    assert young["proj_final"] == pytest.approx(0.85 * vegas, rel=1e-6)
    backup = out[out["name"] == "Backup Quarterback"].iloc[0]
    assert backup["anchor_source"] == "depth_ceiling"
    assert backup["proj_final"] < 25.0
    assert backup["proj_final"] <= 0.5 * vegas + 1e-9


def test_redistribution_rule_lifts_replacement_after_out(tmp_path: Path):
    props = _write_odds(tmp_path)
    env = _write_env(tmp_path)
    rows = [
        {
            "player_id": "1",
            "name": "Bryce Young",
            "team": "CAR",
            "pos": "QB",
            "salary": 7400,
            "fd_projection": 18.0,
        },
        {
            "player_id": "2",
            "name": "Relief Runner",
            "team": "CAR",
            "pos": "RB",
            "salary": 4700,
            "fd_projection": 15.0,
        },
        {
            "player_id": "3",
            "name": "Lead Runner",
            "team": "CAR",
            "pos": "RB",
            "salary": 7800,
            "fd_projection": 15.0,
            "injury_status": "O",
        },
    ]
    config = {
        "vegas_anchor": {
            "late_scratch_redistribution": [
                {
                    "player": "Relief Runner",
                    "team": "CAR",
                    "position": "RB",
                    "triggered_by_out": ["Lead Runner"],
                    "share": 0.75,
                    "max_multiplier": 1.0,
                }
            ]
        }
    }
    out = anchor_projections(rows, props=props, environment=env, config=config)
    relief = out[out["name"] == "Relief Runner"].iloc[0]
    assert relief["anchor_source"] == "redistribution"
    assert relief["proj_final"] > 5.0


def test_dst_large_underdog_gets_sharp_penalty(tmp_path: Path):
    neutral, _ = project_dst_fantasy_points(
        team="GB", opponent="MIA", opponent_implied_total=15.5, team_spread=-13.5
    )
    dog, _ = project_dst_fantasy_points(
        team="MIA", opponent="GB", opponent_implied_total=29.0, team_spread=13.5
    )
    assert dog < 2.0
    assert dog < neutral

    rows = [
        {
            "player_id": "d1",
            "name": "Miami Dolphins",
            "team": "MIA",
            "pos": "DST",
            "salary": 3000,
            "fd_projection": 5.5,
        }
    ]
    out = anchor_projections(rows, props=_write_odds(tmp_path), environment=_write_env(tmp_path))
    row = out.iloc[0]
    assert row["anchor_source"] == "dst_model"
    assert row["proj_final"] < 2.0
