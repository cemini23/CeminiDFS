"""Phase 3 exposure-cap precedence and unproven-QB cap tests."""

from __future__ import annotations

import pytest

from ceminidfs.config import load_config
from ceminidfs.export.exposure_tiers import (
    exposure_cap_map,
    fragility_caps_for_players,
)
from ceminidfs.export.optimize import merged_exposure_overrides


def test_value_tier_cap_skips_confirmed_primary_starter():
    players = [
        {"name": "Sean Tucker", "position": "RB", "salary": "4700", "team": "TB"},
        {"name": "Backup Runner", "position": "RB", "salary": "4000", "team": "TB"},
    ]
    config = load_config(profile="gpp")["exposure_tiers"]

    caps, reasons = exposure_cap_map(
        players,
        config=config,
        spreads={},
        role_flags={},
    )

    assert "sean tucker" not in caps
    assert caps["backup runner"] == pytest.approx(0.12)


def test_non_starting_value_punt_keeps_the_value_cap():
    players = [
        {"name": "Stud Back", "position": "RB", "salary": "7800", "team": "TB"},
        {"name": "Punt Receiver", "position": "WR", "salary": "4800", "team": "TB"},
        {"name": "WR1", "position": "WR", "salary": "7500", "team": "TB"},
    ]
    caps, reasons = exposure_cap_map(
        players,
        config=load_config(profile="gpp")["exposure_tiers"],
    )
    assert caps["punt receiver"] == pytest.approx(0.12)
    assert reasons["punt receiver"] == "tier:value"


def test_low_ownership_beats_stud_tier_but_explicit_override_wins():
    players = [
        {
            "name": "Chalk Stud",
            "position": "WR",
            "salary": "7800",
            "team": "BAL",
            "Projected Ownership": "3.6",
        }
    ]
    config = dict(load_config(profile="gpp")["exposure_tiers"])
    config["player_overrides"] = {}

    overrides, reasons = merged_exposure_overrides(
        players,
        gates=None,
        max_exposure=0.20,
        exposure_config=config,
    )
    assert overrides["chalk stud"] == pytest.approx(0.10)
    assert reasons["chalk stud"] == "low_own"

    config["player_overrides"] = {"Chalk Stud": 0.35}
    overrides, reasons = merged_exposure_overrides(
        players,
        gates=None,
        max_exposure=0.20,
        exposure_config=config,
    )
    assert overrides["chalk stud"] == pytest.approx(0.35)
    assert reasons["chalk stud"] == "override"


def test_unproven_qb_team_caps_the_quarterback_tightly():
    players = [
        {
            "name": "Kedon Slovis",
            "position": "QB",
            "salary": "6700",
            "team": "ARI",
            "Projected Ownership": "7.5",
        },
        {
            "name": "Primary Receiver",
            "position": "WR",
            "salary": "7000",
            "team": "ARI",
            "Projected Ownership": "12.0",
        },
        {
            "name": "Other Team QB",
            "position": "QB",
            "salary": "7000",
            "team": "CIN",
            "Projected Ownership": "10.0",
        },
    ]
    config = {
        "exposure_tiers": {
            "enabled": True,
            "fragility": {
                "backup_qb_cap": 0.10,
                "unproven_qb_cap": 0.03,
                "unproven_qb_teams": ["ARI"],
            },
        }
    }
    caps = fragility_caps_for_players(players, config)
    assert caps["kedon slovis"] == pytest.approx(0.03)
    assert caps["primary receiver"] == pytest.approx(0.10)
    assert "other team qb" not in caps
